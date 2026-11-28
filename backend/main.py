"""
myAISky - AI Weather & Agent Monitoring Dashboard (FastAPI 백엔드)

실행 (프로젝트 루트에서):
    run.bat                      # Windows
    py -m uvicorn backend.main:app --reload --host 127.0.0.1 --port 8000

구조:
    backend/main.py       FastAPI 앱 · API 엔드포인트
    backend/database.py   SQLite 적재 허브 (backend/weather_logs.db 자동 생성)
    frontend/             대시보드 HTML · CSS · JS · 이미지

기상 데이터 소스: Korea Meteorological Administration (KMA, 기상청)
    - 초단기실황(getUltraSrtNcst): 현재 기온·습도·풍속·강수형태 + 오늘 시간별 관측 트렌드
    - 초단기예보(getUltraSrtFcst): 하늘상태(SKY) 보강
    - API 장애 시 마지막 정상 KMA 데이터(캐시, stale=true)로 폴백, 캐시도 없으면 샘플(mock) 표시
      (캐시 폴백·mock 은 DB 적재 안 함)
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List, Optional
from urllib.parse import quote, quote_plus

import requests
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from backend import database as db
from backend import fx

BACKEND_DIR = Path(__file__).resolve().parent
FRONTEND_DIR = BACKEND_DIR.parent / "frontend"
IMAGES_DIR = FRONTEND_DIR / "images"
KST = timezone(timedelta(hours=9))
logger = logging.getLogger("myaisky")


def load_dotenv(path: Path) -> None:
    """프로젝트 루트 .env 의 KEY=VALUE 를 환경변수로 로드 (이미 설정된 값은 덮어쓰지 않음)."""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


load_dotenv(BACKEND_DIR.parent / ".env")

# 기본 위치: 서울 (위경도 + 기상청 격자 좌표)
LOCATION_NAME = os.getenv("MYAISKY_LOCATION", "Seoul")
KMA_NX = int(os.getenv("KMA_NX", "55"))
KMA_NY = int(os.getenv("KMA_NY", "127"))

# 기상청 단기예보 조회서비스 2.0
KMA_SERVICE_KEY = os.getenv("KMA_SERVICE_KEY", "")
KMA_BASE_URL = "https://apis.data.go.kr/1360000/VilageFcstInfoService_2.0"
KMA_NCST_URL = f"{KMA_BASE_URL}/getUltraSrtNcst"   # 초단기실황: 기온·습도·풍속·강수
KMA_FCST_URL = f"{KMA_BASE_URL}/getUltraSrtFcst"   # 초단기예보: 하늘상태(SKY)
KMA_SOURCE = "Korea Meteorological Administration (KMA)"
MOCK_SOURCE = "Mock (오프라인 샘플)"
HTTP_TIMEOUT = 8
AUTO_COLLECT_SECONDS = int(os.getenv("AUTO_COLLECT_SECONDS", "600"))  # 자동 수집 주기 (10분)
# KMA 장애 시 마지막 정상 KMA 응답을 재사용할 최대 관측 경과 시간 (기본 3시간)
KMA_CACHE_MAX_AGE_SECONDS = int(os.getenv("KMA_CACHE_MAX_AGE_SECONDS", "10800"))
# 인증키 오류·호출 한도 초과처럼 재시도해도 소용없는 오류 후 KMA 호출을 쉬는 시간 (기본 5분)
KMA_CIRCUIT_SECONDS = int(os.getenv("KMA_CIRCUIT_SECONDS", "300"))


def store_weather(w: "WeatherResponse") -> Optional[int]:
    """기상청 실측 데이터를 weather_logs 에 INSERT. 같은 관측 시각은 한 번만 저장.

    mock 데이터와 캐시 폴백(stale) 데이터는 적재하지 않는다.
    """
    if w.source != KMA_SOURCE or w.stale or w.temperature is None:
        return None
    ts = datetime.strptime(w.observed_at, "%Y-%m-%d %H:%M").replace(tzinfo=KST).isoformat(timespec="seconds")
    return db.insert_log_if_new(w.temperature, w.condition, ts)


async def auto_collect_loop() -> None:
    """서버가 떠 있는 동안 주기적으로 기상청 데이터를 받아 DB에 적재."""
    while True:
        try:
            w = await asyncio.to_thread(get_current_weather)
            log_id = await asyncio.to_thread(store_weather, w)
            logger.info("auto-collect: %s %s°C %s (log_id=%s, stale=%s, reason=%s)",
                        w.source, w.temperature, w.condition, log_id, w.stale, w.fallback_reason)
        except Exception:  # 수집 실패가 서버를 멈추지 않도록
            logger.exception("auto-collect failed")
        await asyncio.sleep(AUTO_COLLECT_SECONDS)


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init_db()  # 서버 시작 시 weather_logs.db / 테이블 자동 생성
    if not KMA_SERVICE_KEY:
        logger.warning("KMA_SERVICE_KEY 가 없습니다. 샘플 데이터로 동작합니다 (DB 적재 안 함).")
    task = asyncio.create_task(auto_collect_loop())
    fx.init_fx_db()  # exchange_rates 테이블 자동 생성
    fx_task = asyncio.create_task(fx.fx_collect_loop())  # 환율 1시간 주기 수집
    yield
    task.cancel()
    fx_task.cancel()


app = FastAPI(title="myAISky", version="0.2.0", lifespan=lifespan)

# 프론트엔드 정적 파일 (실행 위치와 무관하게 절대경로로 마운트)
#   /static/css/style.css, /static/js/app.js, /static/images/sky.jpg
#   /images/sky.jpg 는 기존 경로 호환용
app.mount("/static", StaticFiles(directory=FRONTEND_DIR), name="static")
app.mount("/images", StaticFiles(directory=IMAGES_DIR), name="images")
app.include_router(fx.router)  # /api/rates/today, /api/rates/history, /api/rates/collect


# ---------------------------------------------------------------------------
# 데이터 모델
# ---------------------------------------------------------------------------
class HourlyPoint(BaseModel):
    time: str
    temperature: float


class WeatherResponse(BaseModel):
    location: str
    source: str
    observed_at: str
    temperature: Optional[float]
    humidity: Optional[float]
    wind_speed: Optional[float]
    condition: str
    sky: Optional[str] = None            # 하늘상태 (맑음/구름많음/흐림)
    precipitation_type: Optional[str] = None  # 강수형태 (없음/비/눈 …)
    rain_1h: Optional[float] = None      # 1시간 강수량 (mm)
    grid: Optional[str] = None           # 기상청 격자 좌표 "nx,ny"
    stored_log_id: Optional[int] = None  # 이번 조회로 DB에 새로 적재된 id
    trend: List[HourlyPoint] = []
    # 폴백 정보 (선택 필드 - source 값은 바꾸지 않고 별도로 표시)
    stale: bool = False                    # True: KMA 장애로 마지막 정상 KMA 데이터(캐시)를 반환
    fallback_reason: Optional[str] = None  # KMA 실패 사유 (캐시 폴백·mock 일 때)
    cached_at: Optional[str] = None        # 캐시 데이터를 KMA 에서 받은 시각 (ISO, KST)


class WeatherLog(BaseModel):
    id: int
    temperature: Optional[float]
    condition: str
    timestamp: str


class WeatherLogCreate(BaseModel):
    """수동 적재용 입력. 값 범위·길이를 검증해 잘못된 데이터 유입을 막는다."""
    temperature: Optional[float] = Field(None, ge=-90, le=60)
    condition: str = Field(..., min_length=1, max_length=50)


class WeatherLogList(BaseModel):
    total: int
    items: List[WeatherLog]


# ---------------------------------------------------------------------------
# 기상 데이터 수집 함수
# ---------------------------------------------------------------------------
KMA_PTY = {"0": "없음", "1": "비", "2": "비/눈", "3": "눈", "4": "소나기", "5": "빗방울", "6": "빗방울눈날림", "7": "눈날림"}
KMA_SKY = {"1": "맑음", "3": "구름많음", "4": "흐림"}


def _to_float(value) -> Optional[float]:
    """숫자 변환. "강수없음" 같은 문자열, NaN/inf, 기상청 결측값(-999 등 |v|>=900)은 None."""
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f) or abs(f) >= 900:
        return None
    return f


class KmaError(Exception):
    """기상청 호출 실패 (사유 분류 포함). 메시지에는 인증키가 들어가지 않도록 _mask() 를 거친다."""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind  # auth / quota / no_data / param / api / http / bad_response / network / no_key / circuit
        self.message = message

    def __str__(self) -> str:
        return self.message


# 재시도해도 소용없는 오류 → 서킷을 열어 일정 시간 호출 생략 (일일 호출 한도 보호)
KMA_FATAL_KINDS = {"auth", "quota"}
# 이 오류들은 한 시간 전 관측으로 재시도해도 의미가 없음
KMA_NO_RETRY_KINDS = KMA_FATAL_KINDS | {"circuit", "no_key"}

# 공공데이터포털 공통 에러코드 (XML 본문 returnReasonCode / JSON resultCode)
KMA_ERROR_CODES = {
    "01": ("api", "APPLICATION_ERROR"),
    "02": ("api", "DB_ERROR"),
    "03": ("no_data", "NO_DATA"),
    "04": ("http", "HTTP_ERROR"),
    "05": ("network", "SERVICETIME_OUT"),
    "10": ("param", "INVALID_REQUEST_PARAMETER_ERROR"),
    "11": ("param", "NO_MANDATORY_REQUEST_PARAMETERS_ERROR"),
    "12": ("api", "NO_OPENAPI_SERVICE_ERROR"),
    "20": ("auth", "SERVICE_ACCESS_DENIED_ERROR"),
    "21": ("auth", "TEMPORARILY_DISABLE_THE_SERVICEKEY_ERROR"),
    "22": ("quota", "LIMITED_NUMBER_OF_SERVICE_REQUESTS_EXCEEDS_ERROR"),
    "30": ("auth", "SERVICE_KEY_IS_NOT_REGISTERED_ERROR"),
    "31": ("auth", "DEADLINE_HAS_EXPIRED_ERROR"),
    "32": ("auth", "UNREGISTERED_IP_ERROR"),
    "33": ("auth", "UNSIGNED_CALL_ERROR"),
}
# 코드 없이 메시지만 오는 XML 에러 대비
KMA_ERROR_NAMES = {name: code for code, (_, name) in KMA_ERROR_CODES.items()}
KMA_KIND_LABEL = {
    "auth": "인증키 오류",
    "quota": "호출 한도 초과",
    "no_data": "자료 없음",
    "param": "요청 파라미터 오류",
    "api": "기상청 서비스 오류",
    "http": "HTTP 오류",
    "bad_response": "응답 형식 오류",
    "network": "네트워크 오류",
    "no_key": "인증키 미설정",
    "circuit": "호출 일시 중단",
}

_circuit_lock = threading.Lock()
_circuit_until = 0.0  # time.monotonic() 기준, 이 시각 전까지 KMA 호출 생략
_circuit_reason: Optional[str] = None


def _mask(text) -> str:
    """로그·예외 메시지에서 인증키(원문/URL 인코딩)와 serviceKey 쿼리 값을 가린다."""
    s = str(text)
    if KMA_SERVICE_KEY:
        for variant in {KMA_SERVICE_KEY, quote(KMA_SERVICE_KEY, safe=""), quote_plus(KMA_SERVICE_KEY)}:
            s = s.replace(variant, "***")
    return re.sub(r"(?i)(serviceKey=)[^&\s'\")]+", r"\1***", s)


def _open_circuit(err: "KmaError") -> None:
    global _circuit_until, _circuit_reason
    with _circuit_lock:
        _circuit_until = time.monotonic() + KMA_CIRCUIT_SECONDS
        _circuit_reason = err.message
    logger.error("KMA circuit open for %ss: [%s] %s", KMA_CIRCUIT_SECONDS, err.kind, err.message)


def _check_circuit() -> None:
    with _circuit_lock:
        remaining = _circuit_until - time.monotonic()
        reason = _circuit_reason
    if remaining > 0:
        raise KmaError("circuit", f"{reason} - {int(remaining)}초 동안 기상청 호출 중단")


def reset_kma_state() -> None:
    """캐시·서킷 상태 초기화 (테스트용)."""
    global _circuit_until, _circuit_reason, _last_good, _last_good_at
    with _circuit_lock:
        _circuit_until, _circuit_reason = 0.0, None
    with _ncst_lock:
        _ncst_cache.clear()
    with _last_good_lock:
        _last_good, _last_good_at = None, None


def _code_error(code: str, msg: str) -> KmaError:
    msg = (msg or "").strip()
    if code not in KMA_ERROR_CODES:
        code = KMA_ERROR_NAMES.get(msg, code)
    kind, name = KMA_ERROR_CODES.get(code, ("api", "UNKNOWN_ERROR"))
    detail = " ".join(x for x in (code, name) if x)
    if msg and msg != name:
        detail += f": {msg[:120]}"
    return KmaError(kind, f"{KMA_KIND_LABEL[kind]} ({detail})")


def _xml_tag(text: str, *tags: str) -> Optional[str]:
    for tag in tags:
        m = re.search(rf"<{tag}>\s*([^<]*?)\s*</{tag}>", text)
        if m:
            return m.group(1)
    return None


def _parse_xml_error(text: str) -> Optional[KmaError]:
    """200/4xx 로 오는 XML 에러 본문(<OpenAPI_ServiceResponse> 또는 <response><header>) 해석."""
    code = _xml_tag(text, "returnReasonCode", "resultCode")
    msg = _xml_tag(text, "returnAuthMsg", "resultMsg", "errMsg")
    if code is None and msg is None:
        return None
    return _code_error(code or "", _mask(msg or ""))


def _kma_request(url: str, base: datetime, base_time: str, rows: int) -> list:
    """기상청 API 공통 호출. 성공 시 item 리스트, 실패 시 사유가 분류된 KmaError.

    - 인증키 미설정 / 서킷 열림이면 호출하지 않음
    - 인증키 오류·호출 한도 초과는 서킷을 열어 KMA_CIRCUIT_SECONDS 동안 호출 생략
    - 로그·예외 메시지의 인증키는 마스킹 (requests 예외 문자열에는 serviceKey 가 든 URL 이 포함될 수 있음)
    """
    if not KMA_SERVICE_KEY:
        raise KmaError("no_key", KMA_KIND_LABEL["no_key"])
    _check_circuit()
    op = url.rsplit("/", 1)[-1]
    params = {
        "serviceKey": KMA_SERVICE_KEY,
        "pageNo": 1,
        "numOfRows": rows,
        "dataType": "JSON",
        "base_date": base.strftime("%Y%m%d"),
        "base_time": base_time,
        "nx": KMA_NX,
        "ny": KMA_NY,
    }
    try:
        try:
            res = requests.get(url, params=params, timeout=HTTP_TIMEOUT)
        except requests.Timeout:
            raise KmaError("network", f"{KMA_KIND_LABEL['network']} (timeout {HTTP_TIMEOUT}s)") from None
        except requests.RequestException as e:
            raise KmaError("network", f"{KMA_KIND_LABEL['network']} ({type(e).__name__})") from None

        text = res.text or ""
        if res.status_code != 200:
            err = _parse_xml_error(text)
            if err is None or err.kind in ("api", "http"):
                kind = "auth" if res.status_code in (401, 403) else "http"
                detail = f" - {err.message}" if err else ""
                err = KmaError(kind, f"{KMA_KIND_LABEL[kind]} (HTTP {res.status_code}{detail})")
            raise err

        try:
            data = res.json()
        except ValueError:
            err = _parse_xml_error(text)
            if err is None:
                snippet = _mask(" ".join(text[:120].split()))
                err = KmaError("bad_response", f"{KMA_KIND_LABEL['bad_response']} (JSON 아님: {snippet!r})")
            raise err from None

        body = data.get("response") if isinstance(data, dict) else None
        header = body.get("header") if isinstance(body, dict) else None
        if not isinstance(header, dict):
            raise KmaError("bad_response", f"{KMA_KIND_LABEL['bad_response']} (response.header 없음)")
        code = str(header.get("resultCode", ""))
        if code != "00":
            raise _code_error(code, _mask(header.get("resultMsg", "")))

        payload = body.get("body")
        items = payload.get("items") if isinstance(payload, dict) else None
        item = items.get("item") if isinstance(items, dict) else None
        if isinstance(item, dict):  # 결과가 1건이면 dict 로 오는 경우 방어
            item = [item]
        if not isinstance(item, list):
            raise KmaError("no_data", f"{KMA_KIND_LABEL['no_data']} (items 비어 있음)")
        item = [it for it in item if isinstance(it, dict) and "category" in it]
        if not item:
            raise KmaError("no_data", f"{KMA_KIND_LABEL['no_data']} (유효 item 없음)")
        return item
    except KmaError as err:
        err.message = _mask(err.message)
        err.args = (err.message,)
        if err.kind in KMA_FATAL_KINDS:
            _open_circuit(err)
        else:
            logger.warning("KMA %s %s %s: [%s] %s", op, params["base_date"], base_time, err.kind, err.message)
        raise


def latest_ncst_base(now: datetime) -> datetime:
    """초단기실황은 매시 정각 관측, 약 40분 뒤 제공 → 40분 전이면 한 시간 전 자료."""
    base = now if now.minute >= 40 else now - timedelta(hours=1)
    return base.replace(minute=0, second=0, microsecond=0)


# 지난 시각의 실황 관측값은 바뀌지 않으므로 시각별로 캐시 (트렌드 재조회 시 API 호출 절약)
_ncst_cache: dict[str, dict] = {}
_ncst_lock = threading.Lock()


def fetch_kma_ncst_at(base: datetime) -> dict:
    """초단기실황(getUltraSrtNcst) 특정 정시 관측값 {category: value}. 실패 시 KmaError.

    기온(T1H)이 숫자로 온 경우만 정상으로 보고 캐시한다.
    """
    key = base.strftime("%Y%m%d%H")
    with _ncst_lock:
        if key in _ncst_cache:
            return _ncst_cache[key]
    items = _kma_request(KMA_NCST_URL, base, base.strftime("%H00"), 20)
    values = {it["category"]: it.get("obsrValue") for it in items}
    if _to_float(values.get("T1H")) is None:
        raise KmaError("bad_response", f"{KMA_KIND_LABEL['bad_response']} (T1H 값 없음/비숫자: {values.get('T1H')!r})")
    with _ncst_lock:
        today = base.strftime("%Y%m%d")
        for k in [k for k in _ncst_cache if not k.startswith(today)]:
            del _ncst_cache[k]  # 지난 날짜 캐시 정리
        _ncst_cache[key] = values
    return values


def _safe_ncst_at(base: datetime) -> Optional[dict]:
    """트렌드용: 한 시각 실패는 건너뛴다 (부분 결과 허용)."""
    try:
        return fetch_kma_ncst_at(base)
    except KmaError:
        return None
    except Exception as e:
        logger.warning("KMA trend %s unexpected error: %s", base.strftime("%H:00"), type(e).__name__)
        return None


def fetch_kma_today_trend(latest: datetime) -> List[HourlyPoint]:
    """오늘 00시부터 최신 관측 시각까지 시간별 실황 기온(T1H). 일부 시각 실패는 제외하고 반환."""
    start = latest.replace(hour=0)
    hours = [start + timedelta(hours=h) for h in range(latest.hour + 1)]
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(_safe_ncst_at, hours))
    trend = []
    for h, values in zip(hours, results):
        temp = _to_float(values.get("T1H")) if values else None
        if temp is not None:
            trend.append(HourlyPoint(time=h.strftime("%H:00"), temperature=temp))
    return trend


def fetch_kma_sky(now: datetime) -> Optional[str]:
    """초단기예보(getUltraSrtFcst)에서 가장 가까운 시각의 하늘상태(SKY) 코드. 매시 30분 발표, 약 45분 뒤 제공.

    실패해도 치명적이지 않음 → None (실황만으로 condition 결정).
    """
    base = now if now.minute >= 45 else now - timedelta(hours=1)
    try:
        items = _kma_request(KMA_FCST_URL, base, base.strftime("%H30"), 60)
    except KmaError:
        return None
    sky = sorted(
        (it for it in items if it.get("category") == "SKY" and it.get("fcstValue") is not None),
        key=lambda it: str(it.get("fcstDate", "")) + str(it.get("fcstTime", "")),
    )
    return str(sky[0]["fcstValue"]) if sky else None


def fetch_kma_weather() -> WeatherResponse:
    """기상청 실시간 날씨: 초단기실황(기온·습도·풍속·강수) + 초단기예보(하늘상태). 실패 시 KmaError."""
    if not KMA_SERVICE_KEY:
        raise KmaError("no_key", KMA_KIND_LABEL["no_key"])

    now = datetime.now(KST)
    base = latest_ncst_base(now)
    try:
        values = fetch_kma_ncst_at(base)
    except KmaError as err:
        if err.kind in KMA_NO_RETRY_KINDS:
            raise
        # 발표 직후 아직 자료가 없거나 일시 오류면 한 시간 전 관측 사용
        base -= timedelta(hours=1)
        values = fetch_kma_ncst_at(base)

    pty_code = str(values.get("PTY", "0"))
    pty = KMA_PTY.get(pty_code, "알 수 없음")
    sky_code = fetch_kma_sky(now)
    sky = KMA_SKY.get(sky_code) if sky_code else None
    # 비·눈이 오면 강수형태를, 아니면 하늘상태를 대표 날씨로 사용
    condition = pty if pty_code != "0" else (sky or "강수없음")

    return WeatherResponse(
        location=LOCATION_NAME,
        source=KMA_SOURCE,
        observed_at=base.strftime("%Y-%m-%d %H:%M"),
        temperature=_to_float(values.get("T1H")),
        humidity=_to_float(values.get("REH")),
        wind_speed=_to_float(values.get("WSD")),
        condition=condition,
        sky=sky,
        precipitation_type=pty,
        rain_1h=_to_float(values.get("RN1")),
        grid=f"{KMA_NX},{KMA_NY}",
        trend=fetch_kma_today_trend(base),
    )


def mock_weather() -> WeatherResponse:
    now = datetime.now(KST)
    temps = [4.1, 3.6, 3.2, 2.9, 2.7, 2.6, 3.0, 4.2, 5.8, 7.3, 8.6, 9.5,
             10.2, 10.6, 10.4, 9.8, 8.7, 7.5, 6.6, 5.9, 5.3, 4.9, 4.5, 4.2]
    return WeatherResponse(
        location=LOCATION_NAME,
        source=MOCK_SOURCE,
        observed_at=now.strftime("%Y-%m-%d %H:%M"),
        temperature=temps[now.hour],
        humidity=55,
        wind_speed=2.4,
        condition="구름 조금",
        trend=[HourlyPoint(time=f"{h:02d}:00", temperature=t) for h, t in enumerate(temps)],
    )


# ---------------------------------------------------------------------------
# 마지막 정상 KMA 응답 캐시 (장애 시 폴백)
# ---------------------------------------------------------------------------
_last_good: Optional[WeatherResponse] = None
_last_good_at: Optional[datetime] = None  # KMA 에서 받은(또는 DB 에서 복원한) 시각
_last_good_lock = threading.Lock()


def _remember(w: WeatherResponse) -> None:
    global _last_good, _last_good_at
    with _last_good_lock:
        _last_good = w.model_copy(deep=True, update={"stored_log_id": None})
        _last_good_at = datetime.now(KST)


def _restore_from_db() -> Optional[WeatherResponse]:
    """재시작 직후 메모리 캐시가 비어 있으면 DB 의 최신 KMA 정시 관측 행으로 최소 정보 복원 (읽기 전용)."""
    try:
        rows = db.recent_hourly_logs(24)
    except Exception as e:
        logger.warning("cache restore from DB failed: %s", type(e).__name__)
        return None
    if not rows:
        return None
    try:
        latest = datetime.fromisoformat(rows[0]["timestamp"]).astimezone(KST)
        day = rows[0]["timestamp"][:10]
        same_day = sorted((r for r in rows if r["timestamp"][:10] == day), key=lambda r: r["timestamp"])
        return WeatherResponse(
            location=LOCATION_NAME,
            source=KMA_SOURCE,
            observed_at=latest.strftime("%Y-%m-%d %H:%M"),
            temperature=rows[0]["temperature"],
            humidity=None,
            wind_speed=None,
            condition=rows[0]["condition"],
            grid=f"{KMA_NX},{KMA_NY}",
            trend=[HourlyPoint(time=r["timestamp"][11:16], temperature=r["temperature"]) for r in same_day],
        )
    except (ValueError, TypeError) as e:
        logger.warning("cache restore from DB failed: %s", type(e).__name__)
        return None


def _cached_fallback(reason: str) -> Optional[WeatherResponse]:
    """유효 기간(관측 시각 기준 KMA_CACHE_MAX_AGE_SECONDS) 안의 마지막 정상 KMA 데이터를 stale 표시로 반환."""
    with _last_good_lock:
        cached, cached_at = _last_good, _last_good_at
    if cached is None:
        cached = _restore_from_db()
        if cached is None:
            return None
        cached_at = None  # DB 복원본은 받은 시각을 알 수 없음
    observed = datetime.strptime(cached.observed_at, "%Y-%m-%d %H:%M").replace(tzinfo=KST)
    age = (datetime.now(KST) - observed).total_seconds()
    if age > KMA_CACHE_MAX_AGE_SECONDS:
        logger.warning("KMA cache expired (observed %s, %.0f min ago)", cached.observed_at, age / 60)
        return None
    return cached.model_copy(deep=True, update={
        "stale": True,
        "fallback_reason": reason,
        "cached_at": cached_at.isoformat(timespec="seconds") if cached_at else None,
        "stored_log_id": None,
    })


def get_current_weather() -> WeatherResponse:
    """기상청(KMA) 실황 우선 → 실패 시 마지막 정상 KMA 캐시(stale) → 그것도 없으면 mock.

    캐시 폴백·mock 은 DB 에 적재되지 않는다 (store_weather 참고).
    """
    try:
        w = fetch_kma_weather()
        _remember(w)
        return w
    except KmaError as err:
        reason = err.message
    except Exception as e:  # 예상 못한 파싱 오류 등도 500 이 되지 않게
        reason = f"내부 처리 오류 ({type(e).__name__})"
        logger.error("KMA unexpected error: %s", _mask(e))
    cached = _cached_fallback(reason)
    if cached is not None:
        logger.warning("KMA fallback: cached observation %s (%s)", cached.observed_at, reason)
        return cached
    logger.warning("KMA fallback: mock data (%s)", reason)
    return mock_weather().model_copy(update={"fallback_reason": reason})


# ---------------------------------------------------------------------------
# API 엔드포인트
# ---------------------------------------------------------------------------
@app.get("/api/weather", response_model=WeatherResponse)
def api_weather() -> WeatherResponse:
    """기상청 실시간 데이터 반환 + 새 관측 시각이면 weather_logs 에 자동 적재."""
    w = get_current_weather()
    w.stored_log_id = store_weather(w)
    return w


@app.get("/api/health")
def api_health() -> dict:
    return {"status": "ok", "sandbox": "24/7 Sandbox Active", "time": datetime.now(KST).isoformat()}


@app.post("/api/report")
def api_report() -> dict:
    """수동 제어 패널의 '리포트 생성' 초안 - 현재 날씨로 간단한 텍스트 리포트 생성."""
    w = get_current_weather()
    temps = [p.temperature for p in w.trend]
    summary = (
        f"[{w.observed_at}] {w.location} 현재 {w.temperature}°C, {w.condition}, "
        f"습도 {w.humidity}%, 풍속 {w.wind_speed}m/s."
    )
    if temps:
        summary += f" 오늘 최저 {min(temps)}°C / 최고 {max(temps)}°C."
    return {"generated_at": datetime.now(KST).isoformat(), "source": w.source, "report": summary}


# ---------------------------------------------------------------------------
# SQLite 적재 허브 API
# ---------------------------------------------------------------------------
@app.post("/api/logs", response_model=WeatherLog, status_code=201)
def api_create_log(payload: Optional[WeatherLogCreate] = None) -> dict:
    """기상 데이터를 weather_logs 테이블에 적재.

    - body 없이 호출: 현재 날씨를 받아와 자동 적재
    - body 포함 호출: {"temperature": 5.2, "condition": "맑음"} 값을 검증 후 적재
    """
    if payload is None:
        w = get_current_weather()
        if w.source != KMA_SOURCE or w.stale:  # mock·캐시 폴백 데이터는 적재 금지
            raise HTTPException(status_code=503, detail=f"기상청 실시간 데이터 없음: {w.fallback_reason}")
        return db.insert_log(w.temperature, w.condition)
    return db.insert_log(payload.temperature, payload.condition)


@app.get("/api/logs", response_model=WeatherLogList)
def api_list_logs(
    limit: int = Query(20, ge=1, le=500),
    offset: int = Query(0, ge=0),
) -> dict:
    """적재된 기상 로그를 최신순으로 조회."""
    return {"total": db.count_logs(), "items": db.list_logs(limit, offset)}


@app.get("/api/logs/{log_id}", response_model=WeatherLog)
def api_get_log(log_id: int) -> dict:
    row = db.get_log(log_id)
    if row is None:
        raise HTTPException(status_code=404, detail="log not found")
    return row


# ---------------------------------------------------------------------------
# 대시보드 (frontend/index.html 렌더링)
# ---------------------------------------------------------------------------
@app.get("/", include_in_schema=False)
def dashboard() -> FileResponse:
    return FileResponse(FRONTEND_DIR / "index.html")


if __name__ == "__main__":
    import uvicorn

    print("myAISky 서버 실행: http://127.0.0.1:8000  (API: /api/weather, /api/logs, 문서: /docs)")
    uvicorn.run("backend.main:app", host="127.0.0.1", port=8000, reload=True)
