"""
myAISky - AI Weather & Agent Monitoring Dashboard (FastAPI 백엔드)

실행 (프로젝트 루트에서):
    run.bat                      # Windows
    py -m uvicorn backend.main:app --reload --host 127.0.0.1 --port 8000

구조:
    backend/main.py       FastAPI 앱 · API 엔드포인트
    backend/database.py   SQLite 적재 허브 (backend/weather_logs.db 자동 생성)
    frontend/             대시보드 HTML · CSS · JS · 이미지

기상 데이터 소스 (우선순위):
    1) 기상청 초단기실황 API (공공데이터포털)  - 환경변수 KMA_SERVICE_KEY 설정 시
    2) Open-Meteo 공개 API (키 불필요)
    3) 둘 다 실패하면 샘플(mock) 데이터
"""

from __future__ import annotations

import os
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

# 기본 위치: 서울 (위경도 + 기상청 격자 좌표)
LOCATION_NAME = os.getenv("MYAISKY_LOCATION", "Seoul")
LAT, LON = 37.5665, 126.9780
KMA_NX, KMA_NY = 60, 127

KMA_SERVICE_KEY = os.getenv("KMA_SERVICE_KEY", "")
KMA_NCST_URL = "https://apis.data.go.kr/1360000/VilageFcstInfoService_2.0/getUltraSrtNcst"
OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
HTTP_TIMEOUT = 5


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init_db()  # 서버 시작 시 weather_logs.db / 테이블 자동 생성
    yield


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
KMA_PTY = {"0": "맑음/강수없음", "1": "비", "2": "비/눈", "3": "눈", "5": "빗방울", "6": "빗방울눈날림", "7": "눈날림"}

WMO_CODES = {
    0: "맑음", 1: "대체로 맑음", 2: "구름 조금", 3: "흐림",
    45: "안개", 48: "안개", 51: "이슬비", 53: "이슬비", 55: "이슬비",
    61: "비", 63: "비", 65: "강한 비", 71: "눈", 73: "눈", 75: "강한 눈",
    80: "소나기", 81: "소나기", 82: "강한 소나기", 95: "뇌우", 96: "뇌우", 99: "뇌우",
}


def fetch_kma_weather() -> Optional[WeatherResponse]:
    """기상청 초단기실황(getUltraSrtNcst) 조회 초안.

    매시 정각 데이터는 약 40분 뒤 제공되므로, 40분 이전이면 한 시간 전 base_time 사용.
    """
    if not KMA_SERVICE_KEY:
        return None

    now = datetime.now(KST)
    base = now if now.minute >= 40 else now - timedelta(hours=1)
    params = {
        "serviceKey": KMA_SERVICE_KEY,
        "pageNo": 1,
        "numOfRows": 20,
        "dataType": "JSON",
        "base_date": base.strftime("%Y%m%d"),
        "base_time": base.strftime("%H00"),
        "nx": KMA_NX,
        "ny": KMA_NY,
    }
    try:
        res = requests.get(KMA_NCST_URL, params=params, timeout=HTTP_TIMEOUT)
        res.raise_for_status()
        items = res.json()["response"]["body"]["items"]["item"]
    except (requests.RequestException, KeyError, ValueError):
        return None

    values = {it["category"]: it["obsrValue"] for it in items}
    return WeatherResponse(
        location=LOCATION_NAME,
        source="KMA (기상청 초단기실황)",
        observed_at=base.strftime("%Y-%m-%d %H:00"),
        temperature=float(values["T1H"]) if "T1H" in values else None,
        humidity=float(values["REH"]) if "REH" in values else None,
        wind_speed=float(values["WSD"]) if "WSD" in values else None,
        condition=KMA_PTY.get(str(values.get("PTY", "0")), "알 수 없음"),
    )


def fetch_open_meteo_weather() -> Optional[WeatherResponse]:
    """Open-Meteo 공개 API (키 불필요) - 현재값 + 오늘 시간별 기온 트렌드."""
    params = {
        "latitude": LAT,
        "longitude": LON,
        "current": "temperature_2m,relative_humidity_2m,weather_code,wind_speed_10m",
        "hourly": "temperature_2m",
        "wind_speed_unit": "ms",
        "timezone": "Asia/Seoul",
        "forecast_days": 1,
    }
    try:
        res = requests.get(OPEN_METEO_URL, params=params, timeout=HTTP_TIMEOUT)
        res.raise_for_status()
        data = res.json()
        cur = data["current"]
        hourly = data["hourly"]
    except (requests.RequestException, KeyError, ValueError):
        return None

    trend = [
        HourlyPoint(time=t[-5:], temperature=temp)
        for t, temp in zip(hourly["time"], hourly["temperature_2m"])
        if temp is not None
    ]
    return WeatherResponse(
        location=LOCATION_NAME,
        source="Open-Meteo",
        observed_at=cur["time"].replace("T", " "),
        temperature=cur.get("temperature_2m"),
        humidity=cur.get("relative_humidity_2m"),
        wind_speed=cur.get("wind_speed_10m"),
        condition=WMO_CODES.get(cur.get("weather_code"), "알 수 없음"),
        trend=trend,
    )


def mock_weather() -> WeatherResponse:
    now = datetime.now(KST)
    temps = [4.1, 3.6, 3.2, 2.9, 2.7, 2.6, 3.0, 4.2, 5.8, 7.3, 8.6, 9.5,
             10.2, 10.6, 10.4, 9.8, 8.7, 7.5, 6.6, 5.9, 5.3, 4.9, 4.5, 4.2]
    return WeatherResponse(
        location=LOCATION_NAME,
        source="Mock (오프라인 샘플)",
        observed_at=now.strftime("%Y-%m-%d %H:%M"),
        temperature=temps[now.hour],
        humidity=55,
        wind_speed=2.4,
        condition="구름 조금",
        trend=[HourlyPoint(time=f"{h:02d}:00", temperature=t) for h, t in enumerate(temps)],
    )


def get_current_weather() -> WeatherResponse:
    """기상청 → Open-Meteo → mock 순으로 시도. 기상청 결과엔 트렌드를 Open-Meteo로 보강."""
    kma = fetch_kma_weather()
    om = fetch_open_meteo_weather()
    if kma:
        if om:
            kma.trend = om.trend
        return kma
    return om or mock_weather()


# ---------------------------------------------------------------------------
# API 엔드포인트
# ---------------------------------------------------------------------------
@app.get("/api/weather", response_model=WeatherResponse)
def api_weather() -> WeatherResponse:
    return get_current_weather()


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
