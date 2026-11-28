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
    await saveLog(w);
  } catch (e) {
    log('WeatherAgent: 동기화 실패 — ' + e, 'warn');
  }
}

async function saveLog(w) {
  try {
    const res = await fetch('/api/logs', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ temperature: w.temperature, condition: w.condition }),
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const row = await res.json();
    log(`StorageAgent: SQLite 적재 완료 (id=${row.id})`, 'ok');
  } catch (e) {
    log('StorageAgent: SQLite 적재 실패 — ' + e, 'warn');
  }
  loadLogs();
}

async function loadLogs() {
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
setInterval(syncWeather, 10 * 60 * 1000);
setInterval(() => log('Heartbeat: 에이전트 상태 정상'), 60 * 1000);
