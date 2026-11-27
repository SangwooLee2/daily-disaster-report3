"""기상청 API허브에서 기상특보와 국내 지진정보를 공식 사건으로 가져온다.

- 기상특보: 예특보 > 기상특보의 특보 자료 (wrn_met_data.php) — 구역별 특보 목록.
  1.3 기상정보(wrn_inf_rpt.php)는 예보관 해설문이라 쓰지 않는다 (11-15 실제 호출로 확인).
- 지진정보: 지진/화산 > 4.1.2 국내·외 지진정보 기간별 조건별 조회 (urlNewNotiEqk.do)
  기간은 날짜 8자리(YYYYMMDD)만 동작한다. 시각까지 넣으면 0건이 온다 (11-15 확인). 시각은 받은 뒤 거른다.

인증키(KMA_API_KEY)는 .env 또는 환경 변수에서만 읽는다.
요청 주소에 키가 들어가므로, 오류 메시지와 저장 데이터에는 키를 남기지 않는다.
"""
import os
import re
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime

from .config import KST, REGIONS, report_window

API_BASE = "https://apihub.kma.go.kr/api"
WARNING_URL = f"{API_BASE}/typ01/url/wrn_met_data.php"
ZONE_URL = f"{API_BASE}/typ01/url/wrn_reg.php"  # 특보구역 코드 → 이름 (없으면 구역 수만 표시)
QUAKE_URL = f"{API_BASE}/typ09/url/eqk/urlNewNotiEqk.do"

# 사건마다 붙이는 출처 링크: 시민이 열어 볼 수 있는 기상청 날씨누리 공개 페이지 (API 주소는 키가 들어가므로 쓰지 않는다)
WARNING_PAGE = "https://www.weather.go.kr/w/weather/warning/status.do"
QUAKE_PAGE = "https://www.weather.go.kr/w/eqk-vol/search/korea.do"

WRN_NAMES = {
    "W": "강풍", "R": "호우", "C": "한파", "D": "건조", "O": "폭풍해일", "N": "지진해일",
    "V": "풍랑", "T": "태풍", "S": "대설", "Y": "황사", "H": "폭염", "F": "안개",
}
LOW_IMPACT = {"D", "Y", "F"}  # 건조·황사·안개는 한 단계 낮춰 게시한다
LVL_NAMES = {"1": "예비특보", "2": "주의보", "3": "경보", "4": "중대경보"}  # 중대경보는 폭염만
CMD_NAMES = {"1": "발표", "2": "대치", "3": "해제", "4": "대치해제", "5": "연장", "6": "변경", "7": "변경해제"}
CMD_RESOLVED = {"3", "4", "7"}

# 문서에 적힌 출력 순서. 응답 머리말에서 열 이름을 찾지 못할 때만 쓴다.
WARNING_COLUMNS = [
    "REG_ID", "TM_ST", "TM_ED", "REG_SP", "REG_UP", "REG_KO", "REG_NAME", "TM_FC", "TM_EF", "TM_IN",
    "STN", "WRN", "LVL", "CMD", "GRD", "CNT", "RPT", "STN_ID", "TM_SEQ", "MAN_FC", "MAN_IN",
]

SIDO_ALIASES = {
    "서울": ["서울"], "부산": ["부산"], "대구": ["대구"], "인천": ["인천", "서해5도", "강화"],
    "광주": ["광주"], "대전": ["대전"], "울산": ["울산"], "세종": ["세종"],
    "경기": ["경기"], "강원": ["강원"], "충북": ["충북", "충청북"], "충남": ["충남", "충청남"],
    "전북": ["전북", "전라북"], "전남": ["전남", "전라남", "흑산도", "홍도", "거문도", "초도"],
    "경북": ["경북", "경상북", "울릉도", "독도"], "경남": ["경남", "경상남"], "제주": ["제주"],
}


class KmaError(Exception):
    pass


def _api_key() -> str:
    key = os.environ.get("KMA_API_KEY")
    if not key:
        raise KmaError("KMA_API_KEY가 설정되지 않았습니다 (.env 또는 환경 변수)")
    return key


def _mask(text: str) -> str:
    """오류 메시지·응답 일부를 기록하기 전에 인증키를 가린다."""
    key = os.environ.get("KMA_API_KEY") or ""
    for form in {key, urllib.parse.quote_plus(key), urllib.parse.quote(key)} - {""}:
        text = text.replace(form, "***")
    return text


def _get(url: str, params: dict) -> bytes:
    query = urllib.parse.urlencode({**params, "authKey": _api_key()})
    try:
        with urllib.request.urlopen(f"{url}?{query}", timeout=30) as res:
            return res.read()
    except urllib.error.HTTPError as e:
        hint = " — API허브에서 이 API의 활용신청이 필요합니다" if e.code == 403 else ""
        raise KmaError(f"HTTP {e.code}{hint}") from None
    except Exception as e:
        raise KmaError(_mask(f"{type(e).__name__}: {e}")[:200]) from None


def _decode(body: bytes) -> str:
    for encoding in ("utf-8", "cp949"):
        try:
            return body.decode(encoding)
        except UnicodeDecodeError:
            continue
    return body.decode("utf-8", errors="replace")


def _parse_tm(value) -> datetime | None:
    """'202611140530', '20261114053000', '2026-11-14 05:30:00' 같은 KST 시각을 읽는다."""
    digits = re.sub(r"\D", "", str(value or ""))
    for fmt, n in (("%Y%m%d%H%M%S", 14), ("%Y%m%d%H%M", 12)):
        if len(digits) >= n:
            try:
                return datetime.strptime(digits[:n], fmt).replace(tzinfo=KST)
            except ValueError:
                return None
    return None


def _to_sido(text: str) -> list[str]:
    # '강원북부산지'의 '부산'처럼 구역 이름 속 글자가 시·도로 잘못 잡히지 않게 산지 표현은 먼저 지운다
    text = re.sub(r"[북남중동서]부산지", "", text)
    # '전남광주'(2026-07-01 통합 행정구역 표기)는 우선 전남으로 본다. 17개 시·도 구분을 바꿀지는 PRD 미결 사항
    text = text.replace("전남광주", "전남")
    return [sido for sido in REGIONS if any(alias in text for alias in SIDO_ALIASES[sido])]


# ---------- 기상특보 ----------

def _parse_warning_rows(text: str) -> list[dict]:
    columns, rows = None, []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("#"):
            names = re.findall(r"[A-Z][A-Z_]+", line)
            if "REG_ID" in names and "WRN" in names:
                columns = names
            continue
        values = [v.strip() for v in line.rstrip("=").rstrip(",").split(",")]
        if len(values) < 5:
            continue
        rows.append(dict(zip(columns or WARNING_COLUMNS, values)))
    return rows


def fetch_zones() -> dict[str, dict]:
    """특보구역 코드표 {코드: {"name", "up"}}. 활용신청이 안 됐거나 형식이 다르면 빈 표를 돌려준다."""
    try:
        text = _decode(_get(ZONE_URL, {"tmfc": 0, "disp": 1, "help": 1}))
    except KmaError:
        return {}
    now = f"{datetime.now(KST):%Y%m%d%H%M}"
    columns, zones = None, {}
    for line in text.splitlines():
        if line.startswith("#"):
            found = re.findall(r"[A-Z][A-Z_]+", line)
            if "REG_ID" in found and "REG_NAME" in found:
                columns = found
            continue
        if not columns:
            continue
        row = dict(zip(columns, (v.strip() for v in line.rstrip("=").rstrip(",").split(","))))
        if not row.get("REG_ID") or row.get("TM_ED", "9") < now:  # 폐지된 옛 구역은 건너뛴다
            continue
        zones[row["REG_ID"]] = {"name": row.get("REG_NAME") or row.get("REG_KO") or "", "up": row.get("REG_UP", "")}
    return zones


def _zone_sido(zone_id: str, zones: dict) -> list[str]:
    """구역 이름에 시·도가 없으면(예: 광명시) 상위 구역(경기도)을 따라 올라가며 찾는다."""
    for _ in range(5):
        zone = zones.get(zone_id)
        if not zone:
            return []
        found = _to_sido(zone["name"])
        if found:
            return found
        zone_id = zone["up"]
    return []


def fetch_warnings(report_date: date) -> list[dict]:
    start, end = report_window(report_date)
    text = _decode(_get(WARNING_URL, {
        "wrn": "A", "reg": 0, "tmfc1": f"{start:%Y%m%d%H%M}", "tmfc2": f"{end:%Y%m%d%H%M}", "disp": 1, "help": 1,
    }))
    rows = _parse_warning_rows(text)
    if not rows and "REG_ID" not in text:  # 특보가 0건이어도 머리말(열 이름)은 온다
        raise KmaError(_mask(f"예상과 다른 응답: {text.strip()[:120]}"))
    zones = fetch_zones() if rows else {}

    # 특보 종류·수준(예: 풍랑주의보)마다 한 건으로 묶는다. 구역별로 가장 마지막 명령을 보고 발효 중인지 판단한다.
    groups: dict[tuple, dict] = {}
    for row in sorted(rows, key=lambda r: r.get("TM_FC", "")):
        wrn, lvl, cmd = row.get("WRN", ""), row.get("LVL", ""), row.get("CMD", "")
        if wrn not in WRN_NAMES or lvl not in ("2", "3", "4"):  # 예비특보는 게시하지 않는다
            continue
        issued = _parse_tm(row.get("TM_FC"))
        if not issued or not start <= issued <= end:
            continue
        zone_id = row.get("REG_ID", "")
        zone = zones.get(zone_id, {}).get("name") or zone_id
        group = groups.setdefault((wrn, lvl), {"last": {}, "issued": set(), "first": issued, "latest": issued})
        group["last"][zone] = cmd
        group.setdefault("sido", {})[zone] = _zone_sido(zone_id, zones) or _to_sido(zone)
        if cmd not in CMD_RESOLVED:
            group["issued"].add(zone)
        group["latest"] = issued

    def describe(zones: list[str]) -> str:
        named = [z for z in zones if not re.fullmatch(r"[A-Z]\d+", z)]  # 이름을 못 찾은 구역은 코드로 남아 있다
        if not named:
            return f"{len(zones)}개 특보구역"
        return ", ".join(named[:6]) + (f" 등 {len(zones)}개 구역" if len(zones) > 6 or len(named) < len(zones) else "")

    events = []
    for (wrn, lvl), group in groups.items():
        name = WRN_NAMES[wrn] + LVL_NAMES[lvl]
        active = [z for z, cmd in group["last"].items() if cmd not in CMD_RESOLVED]
        cleared = [z for z, cmd in group["last"].items() if cmd in CMD_RESOLVED]
        if active:
            severity = "critical" if lvl in ("3", "4") else "warning"
            if wrn in LOW_IMPACT:
                severity = "warning" if lvl in ("3", "4") else "info"
            title = f"{name} 발효 중"
            summary = f"{describe(active)}에 {name}가 발효 중입니다."
            if cleared:
                summary += f" 보고 기간 중 {describe(cleared)}에서는 해제되었습니다."
        else:
            severity = "info"
            title = f"{name} 해제"
            summary = f"보고 기간 중 {describe(cleared)}의 {name}가 해제되었습니다."
        summary += f" (기상청 발표 {group['first']:%m-%d %H:%M}"
        summary += f" ~ {group['latest']:%m-%d %H:%M})" if group["latest"] != group["first"] else ")"
        events.append({
            "category": "disaster",
            "severity": severity,
            "status": "ongoing" if active else "resolved",
            "title": title,
            "summary": summary,
            "region": sorted({s for z in (active or cleared) for s in group["sido"][z]}, key=REGIONS.index),
            "started_at": group["first"].isoformat(),
            "ended_at": None if active else group["latest"].isoformat(),
            "sources": [{"name": "기상청", "type": "official", "url": WARNING_PAGE,
                         "published_at": group["latest"].isoformat()}],
        })
    return events


# ---------- 지진 ----------

def _pick(record: dict, *names: str) -> str:
    """필드 값을 이름 순서대로 찾는다 (대소문자·공백 무시, 값이 '-'면 없는 것으로 본다)."""
    lowered = {k.strip().lower(): v for k, v in record.items()}
    for name in names:
        value = lowered.get(name.lower(), "")
        if value and value != "-":
            return value
    return ""


def _records(root: ET.Element) -> list[dict]:
    """자식이 모두 값(leaf)인 요소를 레코드 하나로 본다."""
    records = []
    for el in root.iter():
        children = list(el)
        if children and all(len(c) == 0 for c in children):
            records.append({c.tag: (c.text or "").strip() for c in children})
    return records


def fetch_quakes(report_date: date) -> tuple[list[dict], list[str]]:
    """돌려주는 값: (사건 목록, 응답에서 본 필드 이름 — 형식 점검용)"""
    start, end = report_window(report_date)
    body = _get(QUAKE_URL, {
        "orderTy": "xml", "frDate": f"{start:%Y%m%d}", "laDate": f"{end:%Y%m%d}",
        "msgCode": "102", "cntDiv": "Y", "nkDiv": "N",  # 지진정보, 국내, 북한 제외
    })
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        raise KmaError(_mask(f"XML이 아닌 응답: {_decode(body).strip()[:120]}")) from None

    records = [r for r in _records(root) if _pick(r, "magMl")]
    fields = sorted({k for r in _records(root) for k in r})
    events, seen = [], set()
    for r in records:
        occurred = _parse_tm(_pick(r, "eqDate"))  # 발생시각 (eqDt는 깊이다)
        try:
            magnitude = float(_pick(r, "magMl"))
        except ValueError:
            continue
        place = _pick(r, "eqPt")
        key = (occurred, magnitude, place)
        if key in seen or (occurred and not start <= occurred <= end):
            continue
        seen.add(key)
        severity = "critical" if magnitude >= 4.0 else "warning" if magnitude >= 3.0 else "info"
        depth = _pick(r, "eqDt")
        intensity = _pick(r, "jdLoc")
        detail = ", ".join(x for x in (f"깊이 {depth}km" if depth else "", f"최대 진도 {intensity}" if intensity else "") if x)
        events.append({
            "category": "disaster",
            "severity": severity,
            "status": "resolved",
            "title": f"{place or '국내'} 규모 {magnitude:.1f} 지진",
            "summary": f"기상청 발표: {place or '국내'}에서 규모 {magnitude:.1f} 지진이 발생했습니다."
            + (f" ({detail})" if detail else ""),
            "region": _to_sido(place),
            "started_at": occurred.isoformat() if occurred else None,
            "ended_at": None,
            "sources": [{"name": "기상청", "type": "official", "url": QUAKE_PAGE,
                         "published_at": occurred.isoformat() if occurred else None}],
        })
    return events, fields


def collect_kma(report_date: date) -> tuple[list[dict], list[dict]]:
    """기상특보·지진을 각각 수집한다. 한쪽이 실패해도 다른 쪽과 나머지 수집은 계속한다 (F8)."""
    events, statuses = [], []
    for name, fetch in (("기상청 기상특보", fetch_warnings), ("기상청 지진정보", fetch_quakes)):
        status = {"name": name, "ok": False, "message": ""}
        statuses.append(status)
        try:
            found = fetch(report_date)
            if isinstance(found, tuple):
                found = found[0]
            events += found
            status.update(ok=True, message=f"공식 발표 {len(found)}건")
        except KmaError as e:
            status["message"] = str(e)
        except Exception as e:
            status["message"] = _mask(f"{type(e).__name__}: {e}")[:200]
    return events, statuses
