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
    - 인증키 미설정·API 장애 시에만 샘플(mock) 데이터로 표시 (DB 적재 안 함)
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List, Optional

import requests
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from backend import database as db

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


def store_weather(w: "WeatherResponse") -> Optional[int]:
    """기상청 실측 데이터를 weather_logs 에 INSERT. 같은 관측 시각은 한 번만 저장."""
    if w.source != KMA_SOURCE or w.temperature is None:
        return None
    ts = datetime.strptime(w.observed_at, "%Y-%m-%d %H:%M").replace(tzinfo=KST).isoformat(timespec="seconds")
    return db.insert_log_if_new(w.temperature, w.condition, ts)


async def auto_collect_loop() -> None:
    """서버가 떠 있는 동안 주기적으로 기상청 데이터를 받아 DB에 적재."""
    while True:
        try:
            w = await asyncio.to_thread(get_current_weather)
            log_id = await asyncio.to_thread(store_weather, w)
            logger.info("auto-collect: %s %s°C %s (log_id=%s)", w.source, w.temperature, w.condition, log_id)
        except Exception:  # 수집 실패가 서버를 멈추지 않도록
            logger.exception("auto-collect failed")
        await asyncio.sleep(AUTO_COLLECT_SECONDS)


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init_db()  # 서버 시작 시 weather_logs.db / 테이블 자동 생성
    if not KMA_SERVICE_KEY:
        logger.warning("KMA_SERVICE_KEY 가 없습니다. 샘플 데이터로 동작합니다 (DB 적재 안 함).")
    task = asyncio.create_task(auto_collect_loop())
    yield
    task.cancel()


app = FastAPI(title="myAISky", version="0.2.0", lifespan=lifespan)

# 프론트엔드 정적 파일 (실행 위치와 무관하게 절대경로로 마운트)
#   /static/css/style.css, /static/js/app.js, /static/images/sky.jpg
#   /images/sky.jpg 는 기존 경로 호환용
app.mount("/static", StaticFiles(directory=FRONTEND_DIR), name="static")
app.mount("/images", StaticFiles(directory=IMAGES_DIR), name="images")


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
    try:
        return float(value)
    except (TypeError, ValueError):
        return None  # "강수없음" 같은 문자열 값


def _kma_request(url: str, base: datetime, base_time: str, rows: int) -> Optional[list]:
    """기상청 API 공통 호출. resultCode 가 00 이 아니면 None."""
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
        res = requests.get(url, params=params, timeout=HTTP_TIMEOUT)
        res.raise_for_status()
        body = res.json()["response"]
        if body["header"]["resultCode"] != "00":
            logger.warning("KMA %s: %s", url.rsplit("/", 1)[-1], body["header"]["resultMsg"])
            return None
        return body["body"]["items"]["item"]
    except (requests.RequestException, KeyError, ValueError) as e:
        logger.warning("KMA request failed: %s", e)
        return None


def latest_ncst_base(now: datetime) -> datetime:
    """초단기실황은 매시 정각 관측, 약 40분 뒤 제공 → 40분 전이면 한 시간 전 자료."""
    base = now if now.minute >= 40 else now - timedelta(hours=1)
    return base.replace(minute=0, second=0, microsecond=0)


# 지난 시각의 실황 관측값은 바뀌지 않으므로 시각별로 캐시 (트렌드 재조회 시 API 호출 절약)
_ncst_cache: dict[str, dict] = {}
_ncst_lock = threading.Lock()


def fetch_kma_ncst_at(base: datetime) -> Optional[dict]:
    """초단기실황(getUltraSrtNcst) 특정 정시 관측값 {category: value}."""
    key = base.strftime("%Y%m%d%H")
    with _ncst_lock:
        if key in _ncst_cache:
            return _ncst_cache[key]
    items = _kma_request(KMA_NCST_URL, base, base.strftime("%H00"), 20)
    if not items:
        return None
    values = {it["category"]: it["obsrValue"] for it in items}
    with _ncst_lock:
        today = base.strftime("%Y%m%d")
        for k in [k for k in _ncst_cache if not k.startswith(today)]:
            del _ncst_cache[k]  # 지난 날짜 캐시 정리
        _ncst_cache[key] = values
    return values


def fetch_kma_today_trend(latest: datetime) -> List[HourlyPoint]:
    """오늘 00시부터 최신 관측 시각까지 시간별 실황 기온(T1H)."""
    start = latest.replace(hour=0)
    hours = [start + timedelta(hours=h) for h in range(latest.hour + 1)]
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(fetch_kma_ncst_at, hours))
    trend = []
    for h, values in zip(hours, results):
        temp = _to_float(values.get("T1H")) if values else None
        if temp is not None:
            trend.append(HourlyPoint(time=h.strftime("%H:00"), temperature=temp))
    return trend


def fetch_kma_sky(now: datetime) -> Optional[str]:
    """초단기예보(getUltraSrtFcst)에서 가장 가까운 시각의 하늘상태(SKY) 코드. 매시 30분 발표, 약 45분 뒤 제공."""
    base = now if now.minute >= 45 else now - timedelta(hours=1)
    items = _kma_request(KMA_FCST_URL, base, base.strftime("%H30"), 60)
    if not items:
        return None
    sky = sorted(
        (it for it in items if it["category"] == "SKY"),
        key=lambda it: it["fcstDate"] + it["fcstTime"],
    )
    return sky[0]["fcstValue"] if sky else None


def fetch_kma_weather() -> Optional[WeatherResponse]:
    """기상청 실시간 날씨: 초단기실황(기온·습도·풍속·강수) + 초단기예보(하늘상태)."""
    if not KMA_SERVICE_KEY:
        return None

    now = datetime.now(KST)
    base = latest_ncst_base(now)
    values = fetch_kma_ncst_at(base)
    if values is None:  # 발표 직후 아직 자료가 없으면 한 시간 전 관측 사용
        base -= timedelta(hours=1)
        values = fetch_kma_ncst_at(base)
    if values is None:
        return None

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


def get_current_weather() -> WeatherResponse:
    """기상청(KMA) 실황 우선, 실패 시에만 mock (mock 은 DB 에 적재되지 않음)."""
    return fetch_kma_weather() or mock_weather()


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
