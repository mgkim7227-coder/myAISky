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

function weatherIcon(w) {
  const c = `${w.condition || ''} ${w.precipitation_type || ''}`;
  const night = (() => { const h = parseInt((w.observed_at || '').slice(11, 13), 10); return h >= 19 || h < 6; })();
  if (/뇌우/.test(c)) return '⛈️';
  if (/눈/.test(c) && /비|빗방울/.test(c)) return '🌨️';
  if (/눈/.test(c)) return '❄️';
  if (/비|빗방울|소나기|이슬비/.test(c)) return '🌧️';
  if (/안개/.test(c)) return '🌫️';
  if (/흐림/.test(c)) return '☁️';
  if (/구름/.test(c)) return night ? '☁️' : '⛅';
  if (/맑음/.test(c)) return night ? '🌙' : '☀️';
  return '🌤️';
}

function setText(id, v) { document.getElementById(id).textContent = v ?? '-'; }

const KMA_SOURCE = 'Korea Meteorological Administration (KMA)';
const isKmaSource = w => w.source === KMA_SOURCE;

function renderWeather(w) {
  const isKma = isKmaSource(w);
  document.getElementById('s-temp').innerHTML = `${fmt(w.temperature)}<small>°C</small>`;
  document.getElementById('s-hum').innerHTML = `${fmt(w.humidity, 0)}<small>%</small>`;
  document.getElementById('s-wind').innerHTML = `${fmt(w.wind_speed)}<small>m/s</small>`;
  document.getElementById('s-sync').innerHTML = `${syncCount}<small>회</small>`;
  setText('a-icon', weatherIcon(w));
  setText('a-temp', `${fmt(w.temperature)}°`);
  setText('a-cond', w.condition);
  setText('a-loc', w.location);
  setText('a-time', w.observed_at);
  setText('a-src', w.source);
  setText('c-sky', w.sky);
  setText('c-pty', w.precipitation_type);
  setText('c-rain', w.rain_1h === null || w.rain_1h === undefined ? '-' : `${w.rain_1h} mm`);
  setText('c-grid', w.grid);
  const src = document.getElementById('c-src');
  src.textContent = !isKma ? '● 샘플 데이터' : (w.stale ? '● KMA 캐시 폴백' : '● KMA 실시간');
  src.className = `chip live-chip ${isKma && !w.stale ? 'kma' : 'fallback'}`;
  drawTrend(w.trend);
}

async function syncWeather() {
  log(`WeatherAgent: ${KMA_SOURCE} 초단기실황 요청 (nx=55, ny=127) → GET /api/weather`);
  try {
    const res = await fetch('/api/weather');
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const w = await res.json();
    syncCount++;
    renderWeather(w);
    log(`WeatherAgent: 수신 완료 · 출처 ${w.source} · ${fmt(w.temperature)}°C · ${w.condition}`, isKmaSource(w) && !w.stale ? 'ok' : 'warn');
    if (isKmaSource(w) && w.stale) {
      log(`WeatherAgent: 캐시 폴백 — ${w.fallback_reason || 'KMA 응답 실패'} · 마지막 정상 관측 ${w.observed_at} 표시 (DB 미적재)`, 'warn');
    } else if (isKmaSource(w)) {
      log(`AnalysisAgent: ${KMA_SOURCE} 오늘 관측 트렌드 ${w.trend.length}개 시각 분석 완료`);
    } else {
      log(`WeatherAgent: ${KMA_SOURCE} 응답 없음${w.fallback_reason ? ` (${w.fallback_reason})` : ''} — 샘플 데이터 표시 (DB 미적재)`, 'warn');
    }
    if (w.stored_log_id) {
      log(`StorageAgent: weather_logs 신규 적재 (id=${w.stored_log_id}, 관측 ${w.observed_at})`, 'ok');
    } else if (isKmaSource(w) && !w.stale) {
      log(`StorageAgent: 관측 시각 ${w.observed_at} 은 이미 적재됨 — 중복 저장 생략`);
    }
    await loadLogs(w.stored_log_id);
  } catch (e) {
    log('WeatherAgent: 동기화 실패 — ' + e, 'warn');
  }
}

async function loadLogs(highlightId) {
  const tbody = document.getElementById('db-rows');
  try {
    const res = await fetch('/api/logs?limit=10');
    const data = await res.json();
    document.getElementById('db-total').textContent = `· 총 ${data.total}건`;
    tbody.innerHTML = '';
    if (!data.items.length) {
      tbody.innerHTML = '<tr><td colspan="4">적재된 기록이 없습니다</td></tr>';
      return;
    }
    for (const r of data.items) {
      const tr = document.createElement('tr');
      if (highlightId && r.id === highlightId) tr.className = 'flash';
      [r.id, `${fmt(r.temperature)}°C`, r.condition, r.timestamp.replace('T', ' ')].forEach(v => {
        const td = document.createElement('td');
        td.textContent = v;
        tr.appendChild(td);
      });
      tbody.appendChild(tr);
    }
  } catch (e) {
    tbody.innerHTML = '<tr><td colspan="4">조회 실패</td></tr>';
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
setInterval(syncWeather, 5 * 60 * 1000);
setInterval(() => log('Heartbeat: 에이전트 상태 정상'), 60 * 1000);
