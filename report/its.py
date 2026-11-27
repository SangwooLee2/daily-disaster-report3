"""국가교통정보센터(ITS) 오픈API에서 도로 돌발·통제 정보를 공식 사건으로 가져온다.

- 돌발상황정보 (eventInfo): 호출 시점에 진행 중인 사고·통제·공사 목록. 이력은 없으므로
  07:00 실행 시점에 남아 있는 것 중 보고 기간에 시작된 건만 싣는다.
- 재난상황정보 (disasterInfo): 산불(D07)·침수·하천범람·땅꺼짐과 통제 유형, 기간 조회 가능. 시험 입력('테스트')은 거른다.
- 위험물질 운송차량 사고정보 (dangerousCarInfo): 사고 시각·좌표·종료 여부만 제공된다.
  재난상황정보·위험물질은 ITS 사이트에서 각각 활용신청이 필요하다 (승인 전에는 401).

인증키(ITS_API_KEY)는 .env 또는 환경 변수에서만 읽고, 오류 메시지와 저장 데이터에는 남기지 않는다.
"""
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime

from .config import KST, report_window
from .kma import _to_sido

API_BASE = "https://openapi.its.go.kr:9443"
# ITS 저작권정책: 메인 화면 링크는 자유, 세부 화면 링크는 사전 통지 필요 → 메인 화면으로 연결. 출처는 국토교통부로 표시
SOURCE = {"name": "국토교통부 국가교통정보센터", "type": "official", "url": "https://www.its.go.kr/"}
KOREA_BOX = {"minX": 124, "maxX": 132, "minY": 33, "maxY": 39}

# 돌발상황정보에서 '교통 두절'로 볼 유형. 공사·기상 주의 안내·홍보는 일상 정보라 뺀다.
EVENT_TYPES = {"교통사고", "재난", "기타돌발"}
CONTROL_WORDS = re.compile(r"전면\s*통제|전면\s*차단|통행\s*(금지|제한|통제)|양방향\s*통제")
# 재난상황정보 유형 코드와 차단 통제 유형 코드 (ITS 명세)
DISASTER_TYPES = {"D03": "침수", "D04": "하천범람", "D06": "땅꺼짐", "D07": "화재"}
BLOCK_TYPES = {"2": "부분통제", "3": "차로부분통제", "4": "전면통제", "5": "우회통행", "6": "양방향교차통행"}


class ItsError(Exception):
    pass


def _mask(text: str) -> str:
    key = os.environ.get("ITS_API_KEY") or ""
    for form in {key, urllib.parse.quote_plus(key), urllib.parse.quote(key)} - {""}:
        text = text.replace(form, "***")
    return text


def _get(path: str, params: dict) -> list[dict]:
    key = os.environ.get("ITS_API_KEY")
    if not key:
        raise ItsError("ITS_API_KEY가 설정되지 않았습니다 (.env 또는 환경 변수)")
    query = urllib.parse.urlencode({"apiKey": key, **params, "getType": "json"})
    try:
        with urllib.request.urlopen(f"{API_BASE}/{path}?{query}", timeout=30) as res:
            data = json.loads(res.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as e:
        hint = " — ITS 사이트에서 이 API의 활용신청이 필요합니다" if e.code in (401, 403) else ""
        raise ItsError(f"HTTP {e.code}{hint}") from None
    except Exception as e:
        raise ItsError(_mask(f"{type(e).__name__}: {e}")[:200]) from None
    header = data.get("header") or {}
    if str(header.get("resultCode")) not in ("0", ""):
        raise ItsError(_mask(f"ITS 오류 {header.get('resultCode')}: {header.get('resultMsg')}"))
    return (data.get("body") or {}).get("items") or []


def _parse_tm(value) -> datetime | None:
    digits = re.sub(r"\D", "", str(value or ""))
    if len(digits) < 12:
        return None
    try:
        return datetime.strptime(digits[:14].ljust(14, "0"), "%Y%m%d%H%M%S").replace(tzinfo=KST)
    except ValueError:
        return None


def _clean(message: str) -> str:
    """'<공사>::도로::시점::종점::방향::[내용]' 같은 원문 기호를 읽기 쉽게 정리한다."""
    text = re.sub(r"^<[^>]*>::", "", message or "")
    text = " · ".join(part.strip() for part in text.split("::") if part.strip())
    return re.sub(r"\s+", " ", re.sub(r"\*+", "", text)).strip()


def fetch_road_events(report_date: date) -> list[dict]:
    """돌발상황정보: 실행 시점에 남아 있는 돌발 중 보고 기간에 시작된 사고·재난·차로 차단."""
    start, end = report_window(report_date)
    events, seen = [], set()
    for item in _get("eventInfo", {"type": "all", "eventType": "all", **KOREA_BOX}):
        kind, detail = item.get("eventType", ""), item.get("eventDetailType", "")
        raw_message = item.get("message") or ""
        message = _clean(raw_message)
        blocked = (item.get("lanesBlocked") or "").strip()
        controlled = bool(CONTROL_WORDS.search(message))
        if kind not in EVENT_TYPES and not controlled:
            continue
        if re.match(r"\s*<사고>::", raw_message) or "국민참여단" in raw_message:  # 시민 제보(포트홀·민원)는 확인된 사건이 아니다
            continue
        if kind == "재난" and "주의" in message and not controlled:  # '"강풍"주의' 같은 안내 문구
            continue
        if kind == "기타돌발" and not blocked and not controlled:  # 갓길 고장차 처리 등 차로 영향 없음
            continue
        started = _parse_tm(item.get("startDate"))
        if not started or not start <= started <= end:
            continue
        road = item.get("roadName") or "도로"
        key = (road, kind, detail, started.strftime("%Y%m%d%H"))
        if key in seen:  # 양방향 등 같은 건이 여러 줄로 오는 경우
            continue
        seen.add(key)

        ended = _parse_tm(item.get("endDate"))
        resolved = bool(ended and ended <= end)
        if resolved or kind == "공사":  # 예고된 공사 통제는 PRD 기준 '정보'
            severity = "info"
        elif controlled and "전면" in message:
            severity = "critical"
        else:
            severity = "warning"
        what = detail or kind
        if controlled and not blocked:
            what += " 통제"
        events.append({
            "category": "traffic",
            "severity": severity,
            "status": "resolved" if resolved else "ongoing",
            "title": f"{road} {what}" + (f" ({blocked})" if blocked else ""),
            "summary": f"{item.get('type') or '도로'} {road}에서 {what} 상황이 발생했습니다." + (f" {message}" if message else ""),
            "region": [],  # 좌표만 있어 시·도는 표시하지 않는다
            "started_at": started.isoformat(),
            "ended_at": ended.isoformat() if resolved else None,
            "sources": [{**SOURCE, "published_at": started.isoformat()}],
        })
    return events


def _josa(word: str, with_final: str, without_final: str) -> str:
    """받침 여부에 맞는 조사를 붙인다 (예: 산불이, 침수가)."""
    last = word[-1] if word else ""
    has_final = "가" <= last <= "힣" and (ord(last) - 0xAC00) % 28 > 0
    return word + (with_final if has_final else without_final)


def _is_test(*texts: str) -> bool:
    """'!!! 테스트 중입니다 !!!', '테0스0트' 같은 시험 입력을 거른다."""
    return "테스트" in re.sub(r"[^가-힣]", "", " ".join(texts))


def fetch_disasters(report_date: date) -> list[dict]:
    """재난상황정보: 보고 기간에 시작된 산불·침수·하천범람·땅꺼짐과 도로 통제. 주소(socName)로 시·도를 찾는다."""
    start, end = report_window(report_date)
    events = []
    for item in _get("disasterInfo", {
        "category": "D", "eventType": "all", "startDate": f"{start:%Y%m%d}", "endDate": f"{end:%Y%m%d}", **KOREA_BOX,
    }):
        place, message = (item.get("socName") or "").strip(), _clean(item.get("message", ""))
        if _is_test(place, message):
            continue
        started = _parse_tm(item.get("startDate"))
        if not started or not start <= started <= end:
            continue
        ended = _parse_tm(item.get("endDate"))
        resolved = bool(ended and ended <= end)
        kind = item.get("eventType", "")
        what = "산불" if kind == "D07" else DISASTER_TYPES.get(kind, "재난")  # D07(화재)은 실제로 산불 정보다
        block = BLOCK_TYPES.get(str(item.get("lanesBlockType", "")), "")
        place = re.sub(r"\s+", " ", place)
        address = re.sub(r"\s+(산\s*)?\d[\d-]*\s*\S*$", "", place)  # 지번·지목('산54임')은 떼고 동·리까지만
        severity = "critical" if block == "전면통제" else "info" if resolved else "warning"
        events.append({
            "category": "disaster" if kind == "D07" else "traffic",
            "severity": severity,
            "status": "resolved" if resolved else "ongoing",
            "title": f"{address or item.get('roadName') or '도로'} {what}" + (f" ({block})" if block else ""),
            "summary": f"{address or '위치 미상'}에서 {_josa(what, '이', '가')} 발생해 인근 도로에 안내가 나갔습니다."
            + (f" {message}" if message else "")
            + (f" (종료 {ended:%m-%d %H:%M})" if resolved else ""),
            "region": _to_sido(place),
            "started_at": started.isoformat(),
            "ended_at": ended.isoformat() if resolved else None,
            "sources": [{**SOURCE, "published_at": started.isoformat()}],
        })
    return events


def fetch_hazmat(report_date: date) -> list[dict]:
    """위험물질 운송차량 사고정보: 보고 기간에 발생한 사고. 응답에 시각·좌표·종료 여부만 있다."""
    start, end = report_window(report_date)
    events = []
    for item in _get("dangerousCarInfo", {"type": "all", "eventType": "all", **KOREA_BOX}):
        occurred = _parse_tm(item.get("acdntOccrrncDt"))
        if not occurred or not start <= occurred <= end:
            continue
        resolved = item.get("acdntEndAt") == "Y"
        lat, lon = item.get("ycrdnt"), item.get("xcrdnt")
        where = f" (위치: 북위 {float(lat):.3f}, 동경 {float(lon):.3f})" if lat and lon else ""
        events.append({
            "category": "traffic",
            "severity": "info" if resolved else "warning",
            "status": "resolved" if resolved else "ongoing",
            "title": f"위험물질 운송차량 사고 ({occurred:%m-%d %H:%M})",
            "summary": f"위험물질을 싣고 가던 차량의 사고가 접수되었습니다{where}. "
            + ("사고 처리가 종료되었습니다." if resolved else "인근 운전자는 주의하세요."),
            "region": [],
            "started_at": occurred.isoformat(),
            "ended_at": None,
            "sources": [{**SOURCE, "published_at": occurred.isoformat()}],
        })
    return events


def collect_its(report_date: date) -> tuple[list[dict], list[dict]]:
    """돌발·재난 정보를 각각 수집한다. 실패해도 나머지 수집은 계속한다 (F8)."""
    events, statuses = [], []
    for name, fetch in (
        ("국가교통정보센터 돌발상황", fetch_road_events),
        ("국가교통정보센터 재난상황", fetch_disasters),
        ("국가교통정보센터 위험물질 운송차량 사고", fetch_hazmat),
    ):
        status = {"name": name, "ok": False, "message": ""}
        statuses.append(status)
        try:
            found = fetch(report_date)
            events += found
            status.update(ok=True, message=f"공식 정보 {len(found)}건")
        except ItsError as e:
            status["message"] = str(e)
        except Exception as e:
            status["message"] = _mask(f"{type(e).__name__}: {e}")[:200]
    return events, statuses
