'use strict';
const $ = (id) => document.getElementById(id);
const number = (x, d = 0) =>
  Number.isFinite(x)
    ? x.toLocaleString('ko-KR', { minimumFractionDigits: d, maximumFractionDigits: d })
    : '—';
const percent = (x, d = 2) => (Number.isFinite(x) ? (x > 0 ? '+' : '') + number(x * 100, d) + '%' : '—');
const color = (el, value) => {
  el.classList.toggle('up', value > 0);
  el.classList.toggle('down', value < 0);
};
const set = (id, txt) => {
  if ($(id).textContent !== txt) $(id).textContent = txt;
};
function stamp(ts, format = 'time') {
  if (!ts) return '—';
  const date = new Date((ts + 32400) * 1000).toISOString();
  const day = date.slice(5, 10).replace('-', '/'),
    time = date.slice(11, 16);
  return format === 'day'
    ? day
    : format === 'full'
      ? day + ' ' + time
      : format === 'clock'
        ? date.slice(11, 19) + ' KST'
        : time;
}
let data,
  interval = '15m',
  series = 'validation',
  bars = [],
  lastChart = 0,
  requestId = 0,
  offset = 0;
const plots = {};
function line(x1, y1, x2, y2, stroke = '#232d41', dash = '', width = 1) {
  return (
    '<line x1="' +
    x1 +
    '" y1="' +
    y1 +
    '" x2="' +
    x2 +
    '" y2="' +
    y2 +
    '" stroke="' +
    stroke +
    '" stroke-width="' +
    width +
    '" stroke-dasharray="' +
    dash +
    '"/>'
  );
}
function label(x, y, text, anchor = 'start', bright = false) {
  return (
    '<text x="' +
    x +
    '" y="' +
    y +
    '" text-anchor="' +
    anchor +
    '" class="' +
    (bright ? 'bright' : '') +
    '">' +
    text +
    '</text>'
  );
}
function rect(x, y, w, h, fill, r = 0, opacity = 1) {
  return (
    '<rect x="' +
    x +
    '" y="' +
    y +
    '" width="' +
    w +
    '" height="' +
    h +
    '" fill="' +
    fill +
    '" rx="' +
    r +
    '" opacity="' +
    opacity +
    '"/>'
  );
}
function empty(id, message) {
  const box = $(id);
  box.querySelector('svg').replaceChildren();
  box.querySelector('.tip').hidden = true;
  box.querySelector('.empty').hidden = false;
  box.querySelector('.empty').textContent = message;
  delete plots[id];
}
function paint(id, svg, config) {
  const box = $(id);
  box.querySelector('.empty').hidden = true;
  box.querySelector('svg').innerHTML = svg + '<g class="cursor"></g>';
  plots[id] = config;
}
function axisX(rows, x, w, h, format) {
  const days = (rows.at(-1)[0] - rows[0][0]) / 86400;
  const ticks = Math.min(
    w < 480 ? 4 : w < 750 ? 5 : 7,
    format === 'day'
      ? Math.max(2, Math.floor(days) + 1)
      : format === 'full'
        ? Math.max(2, Math.floor(w / 94))
        : 7,
  );
  let s = '';
  for (let i = 0; i < ticks; i++) {
    const target = rows[0][0] + (days * 86400 * i) / (ticks - 1);
    const index = i === ticks - 1 ? rows.length - 1 : rows.findIndex((r) => r[0] >= target);
    if (i !== 0 && i !== ticks - 1) s += line(x(index), 6, x(index), h - 23, '#20283b', '3 4');
    s += label(
      x(index),
      h - 5,
      stamp(rows[index][0], format),
      i === 0 ? 'start' : i === ticks - 1 ? 'end' : 'middle',
    );
  }
  return s;
}
function ohlc(bar) {
  document.querySelectorAll('#ohlc b').forEach((el, i) => {
    el.textContent = bar ? number(bar[i + 1]) : '—';
    if (i !== 4) color(el, bar ? bar[4] - bar[1] : 0);
  });
}
function market() {
  if (!bars.length) return;
  const box = $('marketChart'),
    w = box.clientWidth - 54,
    h = box.clientHeight;
  const rows = bars.slice(-Math.max(20, Math.floor(w / 7.4))),
    n = rows.length;
  const width = w / n,
    x = (i) => (i + 0.5) * width;
  const hi = Math.max(...rows.map((b) => b[2])),
    lo = Math.min(...rows.map((b) => b[3]));
  const span = Math.max(hi - lo, 4),
    top = 15,
    base = h - 27,
    bottom = base - Math.round(h * 0.24);
  const y = (p) => top + ((hi - p) / span) * (bottom - top);
  const volume = Math.max(1, ...rows.map((b) => b[5])),
    volHeight = base - bottom - 20;
  let svg = axisX(
    rows,
    x,
    w,
    h,
    interval === '1d' ? 'day' : interval === '4h' || interval === '1h' ? 'full' : 'time',
  );
  const tick = Math.max(1, Math.ceil(span / 5));
  const current = rows.at(-1),
    endY = y(current[4]);
  for (let p = Math.ceil(lo / tick) * tick; p <= hi; p += tick) {
    svg += line(0, y(p), w, y(p));
    if (Math.abs(y(p) - endY) > 18) svg += label(w + 10, y(p) + 4, number(p));
  }
  svg += line(0, bottom + 12, w, bottom + 12);
  const scale = volume > 1e6 ? 1e6 : volume > 1e3 ? 1e3 : 1;
  svg += label(
    w + 10,
    base - volHeight + 4,
    number(volume / scale, 1) + (scale === 1e6 ? 'M' : scale === 1e3 ? 'K' : ''),
  );
  svg += label(w + 10, base, '0');
  const body = Math.max(2, width * 0.68);
  rows.forEach((b, i) => {
    const [, o, high, low, c, v] = b,
      col = c > o ? '#ff687e' : c < o ? '#559bff' : '#8797b8';
    svg += line(x(i), y(high), x(i), y(low), col, '', 1.15);
    svg += rect(x(i) - body / 2, Math.min(y(o), y(c)), body, Math.max(1.35, Math.abs(y(o) - y(c))), col, 0.6);
    svg += rect(
      x(i) - body / 2,
      base - (v / volume) * volHeight,
      body,
      (v / volume) * volHeight,
      col,
      0.7,
      0.58,
    );
  });
  const tag = current[4] > current[1] ? '#dd4965' : current[4] < current[1] ? '#357fea' : '#5a6c8b';
  svg +=
    line(0, endY, w + 3, endY, tag, '4 4') +
    rect(w + 3, endY - 10, 50, 20, tag, 4) +
    label(w + 28, endY + 4, number(current[4]), 'middle', true);
  paint('marketChart', svg, { w, h, rows, x, find: (px) => Math.floor(px / width) });
  ohlc(current);
}
function returns() {
  const v = series === 'demo' ? data?.demo : data?.report?.validation;
  const demo = series === 'demo';
  $('compare').hidden = demo;
  set('net', percent(v?.net, 4));
  color($('net'), v?.net);
  set('closed', v ? number(v.closed) + '건' : '—');
  set('win', v?.closed ? number((v.wins / v.closed) * 100, 1) + '%' : '—');
  set('dd', v ? number(v.drawdown * 100, 4) + '%' : '—');
  set(
    'explain',
    demo ? '데모 계좌 · 평가손익과 거래 비용 반영' : '시간순 재학습 · 과거 모의 체결 · 거래 비용 반영',
  );
  const rows = v?.curve || [],
    n = rows.length;
  set('range', n ? stamp(rows[0][0], 'full') + ' – ' + stamp(rows.at(-1)[0], 'full') + ' KST' : '');
  if (n < 2 || (demo && !v.fills.length))
    return empty(
      'returnChart',
      demo ? '첫 데모 체결을 기다리고 있습니다.' : '검증할 시세를 수집하고 있습니다.',
    );
  const box = $('returnChart'),
    w = box.clientWidth - 72,
    h = box.clientHeight;
  const compare = !demo && $('benchmark').checked;
  const all = rows.flatMap((r) => (compare ? [r[1], r[2]] : [r[1]]));
  const hi = Math.max(0, ...all),
    lo = Math.min(0, ...all),
    span = Math.max(0.00001, hi - lo);
  const x = (i) => 2 + ((w - 6) * (rows[i][0] - rows[0][0])) / Math.max(1, rows[n - 1][0] - rows[0][0]);
  const y = (v) => 12 + ((hi - v) / span) * (h - 48);
  const path = (k) =>
    rows.map((r, i) => (i ? 'L' : 'M') + x(i).toFixed(1) + ' ' + y(r[k]).toFixed(2)).join('');
  let svg =
    '<defs><linearGradient id="area" x2="0" y2="1"><stop stop-color="#8d80ff" stop-opacity=".32"/><stop offset="1" stop-color="#7467ff" stop-opacity="0"/></linearGradient></defs>';
  svg += axisX(rows, x, w, h, rows[n - 1][0] - rows[0][0] > 86400 ? 'day' : 'time');
  const decimals = span > 0.001 ? 2 : 4;
  for (let i = 0; i <= 3; i++) {
    const val = hi - (span * i) / 3;
    svg += line(0, y(val), w, y(val)) + label(w + 8, y(val) + 4, number(val * 100, decimals) + '%');
  }
  if (compare)
    svg +=
      '<path d="' + path(2) + '" stroke="#92a5bf" stroke-width="1.6" fill="none" stroke-dasharray="5 4"/>';
  svg +=
    '<path d="' + path(1) + ' L' + x(n - 1) + ' ' + (h - 22) + ' L2 ' + (h - 22) + 'Z" fill="url(#area)"/>';
  svg +=
    '<path d="' + path(1) + '" fill="none" stroke="#9b86ff" stroke-width="2.4" stroke-linejoin="round"/>';
  const marks = new Map();
  for (const [ts, side, price, pnl] of v.fills) {
    if (ts < rows[0][0] || ts > rows.at(-1)[0]) continue;
    const idx = rows.findIndex((r) => r[0] >= ts);
    const title =
      (side === 'buy' ? '매수' : '매도') +
      ' ' +
      number(price, 2) +
      '원' +
      (pnl != null ? '  ' + number(pnl) + '원' : '');
    marks.set(idx, [...(marks.get(idx) || []), title]);
    svg +=
      '<circle cx="' +
      x(idx) +
      '" cy="' +
      y(rows[idx][1]) +
      '" r="4" fill="' +
      (side === 'buy' ? '#ff788a' : '#6caaff') +
      '" stroke="#111827" stroke-width="1.5"/>';
  }
  svg += '<circle cx="' + x(n - 1) + '" cy="' + y(rows[n - 1][1]) + '" r="4" fill="#bcacff"/>';
  paint('returnChart', svg, {
    w,
    h,
    rows,
    x,
    compare,
    marks,
    find: (px) => {
      const i = rows.findIndex((r, k) => x(k) >= px);
      if (i < 0) return n - 1;
      return i && px - x(i - 1) < x(i) - px ? i - 1 : i;
    },
  });
}
for (const id of ['marketChart', 'returnChart']) {
  const box = $(id),
    tip = box.querySelector('.tip');
  function hover(event) {
    const p = plots[id];
    if (!p) return;
    const bounds = box.getBoundingClientRect(),
      px = event.clientX - bounds.left,
      py = event.clientY - bounds.top;
    const i = Math.max(0, Math.min(p.rows.length - 1, p.find(px))),
      x = p.x(i),
      r = p.rows[i];
    box.querySelector('.cursor').innerHTML =
      line(x, 0, x, p.h - 20, '#9caaca', '4 4') + line(0, py, p.w, py, '#8090ac', '4 4');
    let text = stamp(r[0], 'full');
    if (id === 'marketChart') ohlc(r);
    else
      text +=
        '\nAI  ' +
        percent(r[1], 4) +
        (p.compare ? '\nXRP 10%  ' + percent(r[2], 4) : '') +
        (p.marks.has(i) ? '\n' + p.marks.get(i).join('\n') : '');
    tip.textContent = text;
    tip.hidden = false;
    tip.style.left =
      Math.max(
        0,
        Math.min(box.clientWidth - tip.offsetWidth, x > p.w / 2 ? x - tip.offsetWidth - 12 : x + 12),
      ) + 'px';
    tip.style.top = Math.max(0, Math.min(p.h - tip.offsetHeight, py - 24)) + 'px';
  }
  box.addEventListener('pointermove', hover);
  box.addEventListener('pointerdown', hover);
  box.addEventListener('pointerleave', () => {
    tip.hidden = true;
    box.querySelector('.cursor')?.replaceChildren();
    if (id === 'marketChart') ohlc(bars.at(-1));
  });
  new ResizeObserver(() => {
    tip.hidden = true;
    id === 'marketChart' ? market() : returns();
  }).observe(box);
}
const messages = {
  edge: '예상 순수익률이 매수 기준을 넘지 않았습니다.',
  risk: '주문 금액이 손실 한도 또는 최소 주문 조건에 맞지 않습니다.',
  wait: '다음 5분봉 마감 시점을 기다립니다.',
  cooldown: '청산 직후 재진입을 기다립니다.',
  history: '연속된 시세와 학습 표본을 수집하고 있습니다.',
  stale: '새 모델을 기다립니다.',
  position: '보유 수량을 유지합니다.',
  paused: '신규 주문이 중지되어 있습니다.',
  shock: '급격한 시세 변화로 진입을 보류합니다.',
  minimum: '최소 매도 금액 미만입니다.',
  time: '보유 시간 1시간이 지나 전량 청산했습니다.',
  stop: '손절 기준에 도달해 전량 청산했습니다.',
};
function update(d) {
  const old = data;
  data = d;
  offset = d.now * 1000 - Date.now();
  set('clock', stamp(d.now, 'clock'));
  $('connect').classList.toggle('ok', d.online);
  set('mode', !d.online ? '시세 지연' : d.enabled ? '데모 운영 중' : '데모 관찰 중');
  set('price', number(d.price));
  set('change', percent(d.change));
  color($('change'), d.change);
  const report = d.report,
    action = d.decision,
    fit = d.progress;
  const training = fit
    ? fit[1]
      ? '검증 중 ' + Math.floor((fit[0] / fit[1]) * 100) + '%'
      : '학습 준비 중'
    : d.ready_at
      ? '학습 완료 · ' + stamp(d.ready_at) + ' 적용'
      : null;
  set(
    'phase',
    training ||
      (d.training_error === 'error'
        ? '재학습 오류'
        : d.cleanup_error
          ? '정리 오류'
          : d.training_error
            ? '표본 수집 중'
            : !d.online
              ? '시세 대기'
              : d.signals.length
                ? '시세 분석 중'
                : '데이터 수집 중'),
  );
  $('progress').hidden = !fit;
  if (fit) {
    $('progress').max = fit[1] || 1;
    $('progress').value = fit[0];
  }
  const holding = action.side === 'hold';
  set(
    'decision',
    holding ? '홀드' : (action.side === 'buy' ? '매수 ' : '매도 ') + number(action.percent, 2) + '%',
  );
  $('decision').title = '최근 판단 ' + stamp(action.ts, 'full') + ' KST';
  color($('decision'), holding ? 0 : action.side === 'buy' ? 1 : -1);
  set('forecast', percent(action.prediction, 3));
  color($('forecast'), action.prediction);
  const reason =
    action.reason === 'model'
      ? action.side === 'buy'
        ? '가용 현금 기준 데모 매수'
        : '보유 XRP 수량 기준 데모 매도'
      : action.reason === 'edge'
        ? '예상 순수익률이 매수 기준 ' + percent(d.edge) + ' 이하입니다.'
        : messages[action.reason];
  set('reason', d.online ? reason : '시세 지연 · 마지막 판단 ' + stamp(action.ts, 'full') + ' KST');
  set('trained', stamp(d.created, 'full'));
  set('next', stamp(d.next_fit));
  set('ticks', number(report?.ticks));
  set('samples', number(report?.samples));
  set('feedback', number(report?.feedback));
  $('samples').title = report
    ? '시간순 검증 ' + report.folds + '회 · 평균 절대 오차 ' + number(report.mae * 100, 3) + '%p'
    : '';
  window.updateNetwork(d);
  if (!old || old.cutoff !== d.cutoff || (series === 'demo' && old.at !== d.at)) returns();
}
async function fetchJson(url) {
  const res = await fetch(url, { cache: 'no-store', signal: AbortSignal.timeout(8500) });
  if (!res.ok) throw Error('HTTP ' + res.status);
  return res.json();
}
let getting = false;
async function loadState() {
  if (getting) return;
  getting = true;
  try {
    update(await fetchJson('/api/state'));
  } catch {
    $('connect').classList.remove('ok');
    set('mode', '서버 연결 지연');
    set('phase', '연결 대기');
    set('reason', '서버 연결 지연 · 마지막 수신 값입니다.');
    window.updateNetwork({ online: false });
  } finally {
    getting = false;
  }
}
async function loadBars(force = false) {
  const id = ++requestId;
  if (force) {
    bars = [];
    ohlc();
    empty('marketChart', '시세 불러오는 중');
    set('chartStatus', '');
  }
  try {
    const result = await fetchJson('/api/candles?interval=' + interval);
    if (id !== requestId || interval !== result.interval) return;
    if (!result.bars.length) throw Error('No candle');
    bars = result.bars;
    lastChart = result.at;
    market();
    set('chartStatus', result.stale ? '저장 시세 ' + stamp(lastChart, 'full') : '');
  } catch {
    if (id !== requestId) return;
    if (bars.length) set('chartStatus', '저장 시세 ' + stamp(lastChart, 'full'));
    else empty('marketChart', '시세를 불러오지 못했습니다. 잠시 후 다시 시도합니다.');
  }
}
function tabs(id, select) {
  const group = $(id);
  for (const b of group.querySelectorAll('button')) {
    b.onclick = () => {
      if (b.getAttribute('aria-pressed') === 'true') return;
      for (const other of group.children) other.setAttribute('aria-pressed', String(b === other));
      select(b.dataset.value);
    };
  }
}
tabs('period', (v) => {
  interval = v;
  loadBars(true);
});
tabs('series', (v) => {
  series = v;
  $('returnChart').querySelector('.tip').hidden = true;
  returns();
});
$('benchmark').onchange = returns;
$('refresh').onclick = async () => {
  const b = $('refresh');
  b.disabled = true;
  b.classList.add('busy');
  await Promise.all([loadState(), loadBars(), new Promise((resolve) => setTimeout(resolve, 520))]);
  b.disabled = false;
  b.classList.remove('busy');
};
document.addEventListener('visibilitychange', () => {
  if (!document.hidden) {
    loadState();
    loadBars();
  }
});
setInterval(() => {
  if (!document.hidden) {
    set('clock', stamp((Date.now() + offset) / 1000, 'clock'));
    if (data?.progress) loadState();
  }
}, 1000);
setInterval(() => {
  if (!document.hidden) loadState();
}, 3000);
setInterval(() => {
  if (!document.hidden) loadBars();
}, 20000);
loadState();
loadBars(true);
