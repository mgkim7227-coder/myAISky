"""
myAISky - AI Weather & Agent Monitoring Dashboard (1교시: FastAPI 미니 백엔드)

실행:
    py -m pip install -r requirements.txt
    py -m uvicorn app:app --reload --host 127.0.0.1 --port 8000

기상 데이터 소스 (우선순위):
    1) 기상청 초단기실황 API (공공데이터포털)  - 환경변수 KMA_SERVICE_KEY 설정 시
    2) Open-Meteo 공개 API (키 불필요)
    3) 둘 다 실패하면 샘플(mock) 데이터
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List, Optional

import requests
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

BASE_DIR = Path(__file__).resolve().parent
IMAGES_DIR = BASE_DIR / "images"
KST = timezone(timedelta(hours=9))

# 기본 위치: 서울 (위경도 + 기상청 격자 좌표)
LOCATION_NAME = os.getenv("MYAISKY_LOCATION", "Seoul")
LAT, LON = 37.5665, 126.9780
KMA_NX, KMA_NY = 60, 127

KMA_SERVICE_KEY = os.getenv("KMA_SERVICE_KEY", "")
KMA_NCST_URL = "https://apis.data.go.kr/1360000/VilageFcstInfoService_2.0/getUltraSrtNcst"
OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
HTTP_TIMEOUT = 5

app = FastAPI(title="myAISky", version="0.1.0")

# /images/sky.jpg 로 배경 이미지를 서빙 (실행 위치와 무관하게 절대경로로 마운트)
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


@app.get("/", response_class=HTMLResponse)
def dashboard() -> str:
    return DASHBOARD_HTML


# ---------------------------------------------------------------------------
# 대시보드 HTML
# ---------------------------------------------------------------------------
DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>myAISky · AI Weather & Agent Monitoring Dashboard</title>
<style>
  :root {
    --cream: #F8F5EE;
    --ink: #2E2A24;
    --muted: #8A8172;
    --line: #E6DFD0;
    --accent: #C9824A;
    --sky: #5B8DB8;
    --charcoal: #1F2125;
    --ok: #4CAF7A;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    min-height: 100vh;
    font-family: "Pretendard", "Apple SD Gothic Neo", "Malgun Gothic", "Segoe UI", sans-serif;
    color: var(--ink);
    background-image: url('/images/sky.jpg');
    background-size: cover;
    background-position: center;
    background-attachment: fixed;
    background-color: #9db8d0;
    padding: 40px 20px;
  }
  .container {
    max-width: 1200px;
    margin: 0 auto;
    background: rgba(248, 245, 238, 0.94);
    border-radius: 24px;
    box-shadow: 0 20px 60px rgba(30, 40, 60, 0.25), 0 2px 8px rgba(30, 40, 60, 0.08);
    padding: 32px 36px;
    backdrop-filter: blur(6px);
  }
  header { display: flex; justify-content: space-between; align-items: flex-start; gap: 16px; margin-bottom: 28px; }
  h1 { font-size: 34px; letter-spacing: -0.5px; font-weight: 800; }
  h1 span { color: var(--sky); }
  .subtitle { color: var(--muted); font-size: 14px; margin-top: 4px; letter-spacing: 0.3px; }
  .badge {
    display: inline-flex; align-items: center; gap: 8px; white-space: nowrap;
    background: #fff; border: 1px solid var(--line); border-radius: 999px;
    padding: 8px 14px; font-size: 13px; font-weight: 600;
    box-shadow: 0 2px 6px rgba(0,0,0,0.05);
  }
  .dot { width: 8px; height: 8px; border-radius: 50%; background: var(--ok); box-shadow: 0 0 0 0 rgba(76,175,122,.6); animation: pulse 2s infinite; }
  @keyframes pulse { 70% { box-shadow: 0 0 0 8px rgba(76,175,122,0); } 100% { box-shadow: 0 0 0 0 rgba(76,175,122,0); } }

  .card { background: #fff; border: 1px solid var(--line); border-radius: 16px; padding: 20px; box-shadow: 0 4px 14px rgba(60,50,30,0.06); }
  .card h2 { font-size: 14px; font-weight: 700; color: var(--muted); text-transform: uppercase; letter-spacing: 1px; margin-bottom: 14px; }

  .stats { display: grid; grid-template-columns: repeat(4, 1fr); gap: 16px; margin-bottom: 20px; }
  .stat .label { font-size: 12px; color: var(--muted); }
  .stat .value { font-size: 28px; font-weight: 800; margin-top: 6px; }
  .stat .value small { font-size: 14px; font-weight: 600; color: var(--muted); margin-left: 2px; }

  .main { display: grid; grid-template-columns: 1.4fr 1fr; gap: 20px; margin-bottom: 20px; }
  .left { display: flex; flex-direction: column; gap: 20px; }
  .analysis { display: flex; justify-content: space-between; align-items: center; gap: 16px; }
  .big-temp { font-size: 64px; font-weight: 800; line-height: 1; }
  .meta { color: var(--muted); font-size: 13px; line-height: 1.8; text-align: right; }
  .meta b { color: var(--ink); }
  #trend svg { width: 100%; height: 200px; display: block; }

  .log-panel {
    background: var(--charcoal); color: #D7DAE0; border-radius: 16px; padding: 20px;
    box-shadow: 0 8px 24px rgba(0,0,0,0.25); display: flex; flex-direction: column; min-height: 420px;
  }
  .log-panel h2 { color: #9AA1AD; font-size: 14px; letter-spacing: 1px; text-transform: uppercase; margin-bottom: 14px; display: flex; justify-content: space-between; }
  .log-panel h2 .live { color: var(--ok); font-size: 12px; }
  #logs { font-family: "JetBrains Mono", Consolas, monospace; font-size: 12.5px; line-height: 1.7; overflow-y: auto; flex: 1; max-height: 440px; }
  #logs .t { color: #6B7280; margin-right: 8px; }
  #logs .info { color: #7FB3E0; }
  #logs .ok { color: #7BD8A3; }
  #logs .warn { color: #E8C07A; }

  .control { display: flex; justify-content: space-between; align-items: center; gap: 16px; flex-wrap: wrap; }
  .buttons { display: flex; gap: 10px; }
  button {
    border: none; border-radius: 10px; padding: 11px 18px; font-size: 14px; font-weight: 700; cursor: pointer;
    transition: transform .1s, box-shadow .2s;
  }
  button:hover { transform: translateY(-1px); box-shadow: 0 4px 12px rgba(0,0,0,0.12); }
  .btn-primary { background: var(--sky); color: #fff; }
  .btn-secondary { background: var(--cream); color: var(--ink); border: 1px solid var(--line); }
  #report { margin-top: 14px; font-size: 14px; color: var(--ink); background: var(--cream); border-radius: 10px; padding: 12px 14px; display: none; }

  @media (max-width: 900px) {
    .stats { grid-template-columns: repeat(2, 1fr); }
    .main { grid-template-columns: 1fr; }
    header { flex-direction: column; }
  }
</style>
</head>
<body>
<div class="container">
  <header>
    <div>
      <h1>my<span>AI</span>Sky</h1>
      <div class="subtitle">AI Weather &amp; Agent Monitoring Dashboard</div>
    </div>
    <div class="badge"><span class="dot"></span>24/7 Sandbox Active</div>
  </header>

  <section class="stats">
    <div class="card stat"><div class="label">현재 기온</div><div class="value" id="s-temp">--<small>°C</small></div></div>
    <div class="card stat"><div class="label">습도</div><div class="value" id="s-hum">--<small>%</small></div></div>
    <div class="card stat"><div class="label">풍속</div><div class="value" id="s-wind">--<small>m/s</small></div></div>
    <div class="card stat"><div class="label">데이터 동기화</div><div class="value" id="s-sync">0<small>회</small></div></div>
  </section>

  <section class="main">
    <div class="left">
      <div class="card">
        <h2>실시간 기상 데이터 분석</h2>
        <div class="analysis">
          <div>
            <div class="big-temp" id="a-temp">--°</div>
            <div style="margin-top:8px;font-weight:700;font-size:18px" id="a-cond">불러오는 중…</div>
          </div>
          <div class="meta">
            위치 <b id="a-loc">-</b><br>
            관측 시각 <b id="a-time">-</b><br>
            데이터 소스 <b id="a-src">-</b>
          </div>
        </div>
      </div>
      <div class="card" id="trend">
        <h2>오늘의 온도 트렌드</h2>
        <svg viewBox="0 0 600 200" preserveAspectRatio="none" id="trend-svg"></svg>
      </div>
    </div>

    <div class="log-panel">
      <h2>AI 에이전트 실시간 로그 <span class="live">● LIVE</span></h2>
      <div id="logs"></div>
    </div>
  </section>

  <section class="card">
    <h2>Manual Control Panel</h2>
    <div class="control">
      <div style="color:var(--muted);font-size:14px">기상 데이터를 수동으로 동기화하거나 현재 상태 리포트를 생성합니다.</div>
      <div class="buttons">
        <button class="btn-primary" onclick="syncWeather()">데이터 동기화</button>
        <button class="btn-secondary" onclick="generateReport()">리포트 생성</button>
      </div>
    </div>
    <div id="report"></div>
  </section>
</div>

<script>
  let syncCount = 0;
  const logsEl = document.getElementById('logs');

  function log(msg, level = 'info') {
    const t = new Date().toLocaleTimeString('ko-KR', { hour12: false });
    const line = document.createElement('div');
    line.innerHTML = `<span class="t">${t}</span><span class="${level}">[${level.toUpperCase()}]</span> ${msg}`;
    logsEl.appendChild(line);
    logsEl.scrollTop = logsEl.scrollHeight;
  }

  const fmt = (v, d = 1) => (v === null || v === undefined) ? '--' : Number(v).toFixed(d);

  function drawTrend(points) {
    const svg = document.getElementById('trend-svg');
    if (!points || !points.length) { svg.innerHTML = '<text x="300" y="100" text-anchor="middle" fill="#8A8172">트렌드 데이터 없음</text>'; return; }
    const W = 600, H = 200, P = 24;
    const temps = points.map(p => p.temperature);
    const min = Math.min(...temps) - 1, max = Math.max(...temps) + 1;
    const x = i => P + i * (W - 2 * P) / Math.max(points.length - 1, 1);
    const y = v => H - P - (v - min) / (max - min) * (H - 2 * P);
    const line = points.map((p, i) => `${i ? 'L' : 'M'}${x(i)},${y(p.temperature)}`).join(' ');
    const area = `${line} L${x(points.length - 1)},${H - P} L${x(0)},${H - P} Z`;
    const nowH = new Date().getHours();
    let labels = '';
    points.forEach((p, i) => {
      if (i % 3 === 0) labels += `<text x="${x(i)}" y="${H - 6}" font-size="10" text-anchor="middle" fill="#8A8172">${p.time}</text>`;
    });
    const ni = points.findIndex(p => parseInt(p.time) === nowH);
    const nowDot = ni >= 0 ? `<circle cx="${x(ni)}" cy="${y(points[ni].temperature)}" r="5" fill="#C9824A" stroke="#fff" stroke-width="2"/>
      <text x="${x(ni)}" y="${y(points[ni].temperature) - 10}" font-size="11" font-weight="700" text-anchor="middle" fill="#2E2A24">${fmt(points[ni].temperature)}°</text>` : '';
    svg.innerHTML = `
      <defs><linearGradient id="g" x1="0" x2="0" y1="0" y2="1">
        <stop offset="0%" stop-color="#5B8DB8" stop-opacity="0.35"/><stop offset="100%" stop-color="#5B8DB8" stop-opacity="0"/>
      </linearGradient></defs>
      <path d="${area}" fill="url(#g)"/>
      <path d="${line}" fill="none" stroke="#5B8DB8" stroke-width="2.5" stroke-linejoin="round"/>
      ${labels}${nowDot}`;
  }

  async function syncWeather() {
    log('WeatherAgent: 기상 데이터 동기화 요청 → /api/weather');
    try {
      const res = await fetch('/api/weather');
      const w = await res.json();
      syncCount++;
      document.getElementById('s-temp').innerHTML = `${fmt(w.temperature)}<small>°C</small>`;
      document.getElementById('s-hum').innerHTML = `${fmt(w.humidity, 0)}<small>%</small>`;
      document.getElementById('s-wind').innerHTML = `${fmt(w.wind_speed)}<small>m/s</small>`;
      document.getElementById('s-sync').innerHTML = `${syncCount}<small>회</small>`;
      document.getElementById('a-temp').textContent = `${fmt(w.temperature)}°`;
      document.getElementById('a-cond').textContent = w.condition;
      document.getElementById('a-loc').textContent = w.location;
      document.getElementById('a-time').textContent = w.observed_at;
      document.getElementById('a-src').textContent = w.source;
      drawTrend(w.trend);
      log(`WeatherAgent: 수신 완료 (${w.source}) ${fmt(w.temperature)}°C · ${w.condition}`, 'ok');
      if (w.source.startsWith('Mock')) log('WeatherAgent: 외부 API 연결 실패 — 샘플 데이터로 대체', 'warn');
      log(`AnalysisAgent: 트렌드 포인트 ${w.trend.length}개 분석 완료`);
    } catch (e) {
      log('WeatherAgent: 동기화 실패 — ' + e, 'warn');
    }
  }

  async function generateReport() {
    log('ReportAgent: 리포트 생성 요청 → /api/report');
    try {
      const res = await fetch('/api/report', { method: 'POST' });
      const r = await res.json();
      const box = document.getElementById('report');
      box.style.display = 'block';
      box.textContent = r.report;
      log('ReportAgent: 리포트 생성 완료', 'ok');
    } catch (e) {
      log('ReportAgent: 리포트 생성 실패 — ' + e, 'warn');
    }
  }

  log('System: myAISky 대시보드 부팅 · Sandbox 24/7 모드', 'ok');
  syncWeather();
  setInterval(syncWeather, 10 * 60 * 1000);
  setInterval(() => log('Heartbeat: 에이전트 상태 정상'), 60 * 1000);
</script>
</body>
</html>
"""


if __name__ == "__main__":
    import uvicorn

    print("myAISky 서버 실행: http://127.0.0.1:8000  (API: /api/weather, 문서: /docs)")
    uvicorn.run("app:app", host="127.0.0.1", port=8000, reload=True)
