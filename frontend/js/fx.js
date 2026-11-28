// 환율 섹션: 오늘 환율 카드 + 선택 통화 30일 추이 (app.js 의 log() 사용)
let fxSelected = 'USD';
// Windows 는 국기 이모지를 글자(US, JP)로 표시하므로 통화 기호 사용
const FX_FLAGS = { USD: '$', JPY: '¥', EUR: '€', CNY: '元', GBP: '£' };
const won = v => Number(v).toLocaleString('ko-KR', { minimumFractionDigits: 2, maximumFractionDigits: 2 });

function fxEl(tag, cls, text) {
  const el = document.createElement(tag);
  if (cls) el.className = cls;
  if (text !== undefined) el.textContent = text;
  return el;
}

function renderRateCards(data) {
  const wrap = document.getElementById('fx-cards');
  wrap.innerHTML = '';
  if (!data.items.length) {
    wrap.appendChild(fxEl('div', 'fx-empty', '아직 수집된 환율이 없습니다. "환율 수집"을 눌러 주세요.'));
    return;
  }
  for (const r of data.items) {
    const card = fxEl('button', 'fx-card' + (r.currency === fxSelected ? ' active' : ''));
    card.type = 'button';
    card.onclick = () => { fxSelected = r.currency; renderRateCards(data); loadRateHistory(); };
    const top = fxEl('div', 'fx-cur');
    top.append(fxEl('span', 'fx-flag', FX_FLAGS[r.currency] || '💱'),
               fxEl('b', null, r.unit === 1 ? r.currency : `${r.currency} ${r.unit}`),
               fxEl('span', 'fx-name', r.name));
    const rate = fxEl('div', 'fx-rate', won(r.base_rate));
    rate.appendChild(fxEl('small', null, '원'));
    let cls = 'flat', txt = '전일 데이터 없음';
    if (r.change !== null) {
      cls = r.change > 0 ? 'up' : r.change < 0 ? 'down' : 'flat';
      const arrow = r.change > 0 ? '▲' : r.change < 0 ? '▼' : '–';
      txt = `${arrow} ${won(Math.abs(r.change))} (${r.change_pct > 0 ? '+' : ''}${r.change_pct}%)`;
    }
    const chg = fxEl('div', `fx-chg ${cls}`, txt);
    card.append(top, rate, chg);
    if (r.ttb && r.tts) card.appendChild(fxEl('div', 'fx-tt', `받을 때 ${won(r.ttb)} · 보낼 때 ${won(r.tts)}`));
    wrap.appendChild(card);
  }
}

function drawRateChart(h) {
  const svg = document.getElementById('fx-svg');
  const pts = h.points;
  document.getElementById('fx-chart-title').textContent =
    `${FX_FLAGS[h.currency] || ''} ${h.currency}${h.unit > 1 ? ' ' + h.unit : ''} 최근 ${pts.length}영업일 추이`;
  if (pts.length < 2) {
    svg.innerHTML = '<text x="300" y="80" text-anchor="middle" fill="#8A8172">추이 데이터가 부족합니다</text>';
    document.getElementById('fx-range').textContent = '';
    return;
  }
  const W = 600, H = 160, P = 18;
  const vals = pts.map(p => p.base_rate);
  const lo = Math.min(...vals), hi = Math.max(...vals), pad = (hi - lo) * 0.15 || 1;
  const min = lo - pad, max = hi + pad;
  const x = i => P + i * (W - 2 * P) / (pts.length - 1);
  const y = v => H - P - (v - min) / (max - min) * (H - 2 * P);
  const line = pts.map((p, i) => `${i ? 'L' : 'M'}${x(i).toFixed(1)},${y(p.base_rate).toFixed(1)}`).join(' ');
  const area = `${line} L${x(pts.length - 1)},${H - P} L${x(0)},${H - P} Z`;
  const last = pts[pts.length - 1];
  const up = last.base_rate >= pts[0].base_rate;
  const color = up ? '#C4553F' : '#3F72B5';
  svg.innerHTML = `
    <defs><linearGradient id="fxg" x1="0" x2="0" y1="0" y2="1">
      <stop offset="0%" stop-color="${color}" stop-opacity="0.25"/><stop offset="100%" stop-color="${color}" stop-opacity="0"/>
    </linearGradient></defs>
    <path d="${area}" fill="url(#fxg)"/>
    <path d="${line}" fill="none" stroke="${color}" stroke-width="2.2" stroke-linejoin="round"/>
    <circle cx="${x(pts.length - 1)}" cy="${y(last.base_rate)}" r="4.5" fill="${color}" stroke="#fff" stroke-width="2"/>
    <text x="${P}" y="${H - 3}" font-size="10" fill="#8A8172">${pts[0].date.slice(5)}</text>
    <text x="${W - P}" y="${H - 3}" font-size="10" fill="#8A8172" text-anchor="end">${last.date.slice(5)}</text>`;
  document.getElementById('fx-range').textContent = `최저 ${won(lo)} · 최고 ${won(hi)}원`;
}

async function loadRateHistory() {
  try {
    const h = await (await fetch(`/api/rates/history?currency=${fxSelected}&days=30`)).json();
    drawRateChart(h);
  } catch (e) {
    log('FXAgent: 추이 조회 실패 — ' + e, 'warn');
  }
}

async function loadRates() {
  try {
    const data = await (await fetch('/api/rates/today')).json();
    document.getElementById('fx-meta').textContent = data.date
      ? `· ${data.date} 고시 · 출처 ${data.source_label}`
      : '· 수집 대기 중';
    renderRateCards(data);
    await loadRateHistory();
    const usd = data.items.find(r => r.currency === 'USD');
    if (usd) log(`FXAgent: ${data.date} USD ${won(usd.base_rate)}원 (${data.source_label})`, 'ok');
  } catch (e) {
    log('FXAgent: 환율 조회 실패 — ' + e, 'warn');
  }
}

async function collectRates() {
  log('FXAgent: 환율 수집 요청 → POST /api/rates/collect');
  try {
    const res = await fetch('/api/rates/collect', { method: 'POST' });
    const r = await res.json();
    if (!res.ok) throw new Error(r.detail || `HTTP ${res.status}`);
    const extra = r.backfilled ? `, 과거 ${r.backfilled}건 채움` : '';
    log(`FXAgent: ${r.date} 고시 ${r.fetched}개 통화 수신 · 신규 저장 ${r.saved}건${extra}`, 'ok');
    await loadRates();
  } catch (e) {
    log('FXAgent: 환율 수집 실패 — ' + e, 'warn');
  }
}

loadRates();
setInterval(loadRates, 30 * 60 * 1000);
