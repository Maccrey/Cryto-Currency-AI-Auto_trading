'use strict';
const $ = (id) => document.getElementById(id);
let currentMarket = new URLSearchParams(location.search).get('market'),
  symbol;
const coin = document.querySelector('.coin');
const xrpIcon = coin.querySelector('svg');
function pairTabs(d) {
  currentMarket = d.market;
  symbol = currentMarket.slice(4);
  set('symbol', symbol);
  set('volumeUnit', symbol);
  document.title = symbol + ' / KRW · Orbit AI';
  document.querySelector('.settings-link').href = '/settings?market=' + currentMarket;
  if (symbol === 'XRP') {
    coin.replaceChildren(xrpIcon);
    delete coin.dataset.coin;
  } else {
    coin.textContent = { BTC: '₿', ETH: 'Ξ', SOL: '◎' }[symbol] || symbol[0];
    coin.dataset.coin = symbol;
  }
  $('pairTabs').replaceChildren(
    ...d.markets.map((market) => {
      const tab = document.createElement('a');
      tab.href = '/dashboard?market=' + market;
      tab.dataset.market = market;
      tab.textContent = market.slice(4) + ' / KRW';
      if (market === currentMarket) tab.setAttribute('aria-current', 'page');
      return tab;
    }),
  );
  const selected = $('pairTabs').querySelector('[aria-current]');
  if (selected) $('pairTabs').scrollLeft = selected.offsetLeft - $('pairTabs').offsetLeft;
}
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
  series = $('series').querySelector('[aria-pressed="true"]').dataset.value,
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
    Math.max(2, Math.floor(w / 60)),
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
    el.textContent = bar ? number(bar[i + 1], i === 4 && bar[5] < 100 ? 3 : 0) : '—';
    if (i !== 4) color(el, bar ? bar[4] - bar[1] : 0);
  });
}
const priceColors = { pending: '#ffda54', hit: '#38df93', miss: '#ff4f63' };
const priceNames = { pending: '결과 대기', hit: '적중', miss: '빗나감' };
const barSeconds = { '15m': 900, '30m': 1800, '1h': 3600, '4h': 14400, '1d': 86400 };
let priceSource = 'live',
  forecasts = null,
  forecastRequest = 0;

const priceValue = (point) => (point.rule == null ? (point.raw ?? point.estimate) : point.estimate);
const priceLabel = (point) => number(priceValue(point), point.rule == null && point.raw < 100000 ? 2 : 0);
const priceChange = (p) => (p.rule == null ? p.change : p.estimate / p.base - 1);
const rate = (hits, total) => (total ? number((100 * hits) / total, 2) + '%' : '—');
function priceStatus(point) {
  if (point.status !== 'pending' || !point.window) return priceNames[point.status];
  const elapsed = (Date.now() + offset) / 1000 - point.due;
  return elapsed < 0 ? '결과 대기' : elapsed < 300 ? '집계 중' : '체결 확인 중';
}
function targetPeriod(point) {
  return stamp(point.due) + (point.window ? '–' + stamp(point.due + 300) : '');
}

function showBenchmarks(result, live) {
  const all = result?.benchmark,
    previous = result?.previous;
  $('priceBenchmarks').hidden = !all?.count && !result?.windowed;
  const comparison = (s) =>
    `${number(s.count)}건 · AI ${s.hits}건 (${rate(s.hits, s.count)}) · 현재가 유지 ${s.flat_hits}건 (${rate(s.flat_hits, s.count)})`;
  set('sameTimeScore', all?.count ? '같은 시점 ' + comparison(all) : '5분 구간 첫 채점 대기');
  set(
    'newPriceScore',
    live && previous?.count
      ? `이전 15초 기준 · ${number(previous.hits)} / ${number(previous.count)}건 (${rate(previous.hits, previous.count)}) · 새 적중률에서 제외`
      : '',
  );
  const rule = live ? '예상가에 한 번이라도 체결되면 적중' : '저장 시세에 예상가가 한 번이라도 있으면 적중';
  set(
    'priceDeviation',
    (result?.windowed ? '1시간 뒤부터 5분간 ' + rule + ' · 오차는 구간 평균가 기준' : '이전 15초 기준') +
      (all?.count ? ` · 평균 절대백분율 오차 ${number(100 * all.relative, 3)}%` : ''),
  );
}

function showPriceMethod(point, live) {
  const rule = point?.rule;
  const method =
    point?.touch != null
      ? '학습한 체결 확률로 선택 · 추정 ' + rate(point.touch, 1)
      : rule === 0
        ? '직전 종가에 AI 변동분을 반영'
        : rule === 1
          ? '가장 가까운 호가'
          : `${rule}호가 간격으로 조정`;
  set(
    'priceMethod',
    rule == null
      ? ''
      : `AI 계산값 ${number(point.raw, 2)}원 · 학습한 추가 변동 ${percent(point.learned, 4)} · ${method} · 호가 단위 ${number(point.unit)}원` +
          (point.estimate === point.base ? ' · 발행가는 당시 현재가와 같습니다.' : ''),
  );
  const v = data?.report?.price?.levels;
  set(
    'priceValidation',
    !live || !v?.samples
      ? ''
      : `최근 모델의 시간순 모의 검증 ${number(v.samples)}건 · 적용 방식 ${rate(v.selected.hits, v.samples)} · 기본 호가 ${rate(v.nearest.hits, v.samples)} · 현재가 유지 ${rate(v.flat.hits, v.samples)}`,
  );
}

function showPriceBasis(point, comparison, live, intervals) {
  const direct = point?.raw != null;
  $('priceBasis').hidden = !direct && !comparison?.count;
  showPriceMethod(point, live);
  set(
    'priceMove',
    direct
      ? (live ? '예측 당시 ' : '마지막 검증 기준 ') +
          number(point.base) +
          '원 → ' +
          priceLabel(point) +
          '원 (' +
          percent(priceChange(point), 3) +
          ')'
      : '1시간 가격 예측',
  );
  set(
    'priceComparison',
    comparison?.count
      ? '보정 전 평균 절대오차 · AI ' +
          number(comparison.mae, 3) +
          '원 / 현재가 유지 ' +
          number(comparison.baseline_mae, 3) +
          '원'
      : '첫 채점 대기',
  );
  set(
    'priceFeatures',
    direct
      ? '입력값 · 15분 등락 ' +
          percent(point.momentum) +
          ' · 직전 5분 거래량은 1시간 평균의 ' +
          number(point.volume_ratio, 2) +
          '배 · 기준가 대비 직전 5분 거래량 가중평균가 ' +
          percent(point.vwap_gap, 3) +
          (point.volume_share == null
            ? ''
            : ' · 4시간 거래대금 중 ' +
              number(point.volume_share * 100, 1) +
              '%에 거래소 수량 사용, 나머지는 거래대금과 체결가로 추정')
      : '',
  );
  set(
    'priceRange',
    direct && point.error80 != null
      ? (point.base_error80 != null && point.base_error80 !== point.error80
          ? '보조지표로 조정한 예상 범위'
          : '과거 검증 오차 기반 예상 범위') +
          ' (목표 80%) · ' +
          number(point.raw * Math.exp(-point.error80), 2) +
          '원 ~ ' +
          number(point.raw * Math.exp(point.error80), 2) +
          '원. 실제 가격은 이 범위를 벗어날 수 있습니다.'
      : '',
  );
  set(
    'rangeResults',
    live && intervals?.count
      ? '실시간 채점 ' +
          number(intervals.count) +
          '건 중 예상 범위 안 ' +
          number(intervals.inside) +
          '건 · 같은 시점의 기본 범위 안 ' +
          number(intervals.fixed) +
          '건'
      : '',
  );
  set(
    'priceSample',
    comparison?.count
      ? '가격을 직접 예측한 ' +
          number(comparison.count) +
          '건의 반올림 전 오차를 비교합니다. 원 단위로 기준가와 같았던 예측은 ' +
          number(comparison.same) +
          '건입니다.'
      : '첫 채점이 끝나면 예측 당시 현재가를 유지한 경우와 오차를 비교합니다.',
  );
}

function showForecasts(result) {
  forecasts = result;
  const live = priceSource === 'live';
  const latest = result?.points.at(-1);
  $('nextPrice').classList.toggle('history', !live);
  const target = live && latest?.status === 'pending' ? latest : null;
  set(
    'priceTime',
    live
      ? target
        ? (target.raw == null ? '1시간 환산가 · ' : '1시간 예상가 · ') + targetPeriod(target)
        : '1시간 예상가'
      : '과거 검증',
  );
  set(
    'estimated',
    live
      ? target
        ? priceLabel(target) + '원'
        : '—'
      : result
        ? number(result.hits + result.misses) + '건'
        : '—',
  );
  showPriceBasis(live ? target : latest, result?.comparison, live, result?.intervals);
  showBenchmarks(result, live);
  set('hitCount', number(result?.hits));
  set('missCount', number(result?.misses));
  set('waitCount', number(result?.pending));
  set('accuracy', result?.accuracy == null ? '—' : number(result.accuracy * 100, 2) + '%');
  set('priceError', result?.mae == null ? '—' : number(result.mae, 2) + '원');
  const note =
    (live ? '최근 7일' : '시간순 검증') +
    (result?.windowed ? (live ? ' · 5분 체결' : ' · 5분 표본') : ' · 이전 기준');
  set('pricePeriod', note + (result?.missing ? ' · 시세 누락 ' + result.missing + '건 제외' : ''));
  $('pricePeriod').title =
    '차트에서 점이 겹치면 최근 점을 표시합니다. 기록에서 각 예측과 채점 결과를 확인할 수 있습니다.';
  $('openLog').disabled = !result?.points.length;
  if ($('priceLog').open) {
    if (result?.points.length) renderLog(logPage);
    else $('priceLog').close();
  }
  market();
}

// Keep every individual prediction inspectable when multiple dots share pixels.
let logPage = 0;
function renderLog(page) {
  const size = 24,
    rows = forecasts.points;
  const total = Math.ceil(rows.length / size);
  logPage = Math.max(0, Math.min(total - 1, page));
  const end = rows.length - logPage * size;
  const body = $('logRows');
  body.replaceChildren();
  for (const item of rows.slice(Math.max(0, end - size), end).reverse()) {
    const tr = body.insertRow();
    tr.title = '예측 시각 ' + stamp(item.issued, 'full') + ' KST';
    const error = item.actual == null ? null : item.actual - item.estimate;
    const values = [
      item.window
        ? stamp(item.due, 'full') + '–' + stamp(item.due + 300)
        : '이전 · ' + stamp(item.due, 'full'),
      number(item.base),
      priceLabel(item),
      percent(priceChange(item), 3),
      number(item.actual, item.window ? 2 : 0),
      (error > 0 ? '+' : '') + number(error, item.window ? 2 : 0),
      priceStatus(item),
      number(item.window?.trades),
      item.window?.trades ? number(item.window.low) + ' ~ ' + number(item.window.high) : '—',
      stamp(item.window?.first_hit, 'clock'),
    ];
    for (const value of values) tr.insertCell().textContent = value;
    tr.cells[6].style.color = priceColors[item.status];
  }
  set('logHeading', (priceSource === 'live' ? '실시간' : '과거 검증') + ' · 1시간 예상가');
  set('logPage', logPage + 1 + ' / ' + total + ' · ' + number(rows.length) + '건');
  $('logPrev').disabled = logPage === 0;
  $('logNext').disabled = logPage + 1 === total;
  $('logScroll').scrollTop = 0;
}
$('openLog').onclick = () => {
  renderLog(0);
  $('priceLog').showModal();
};
$('closeLog').onclick = () => $('priceLog').close();
$('logPrev').onclick = () => renderLog(logPage - 1);
$('logNext').onclick = () => renderLog(logPage + 1);
async function loadForecasts() {
  const id = ++forecastRequest;
  try {
    const result = await fetchJson('/api/forecasts?source=' + priceSource);
    if (id === forecastRequest && result.source === priceSource) showForecasts(result);
  } catch {
    if (id === forecastRequest) {
      showForecasts(null);
      set('pricePeriod', '예측 기록 연결 대기');
    }
  }
}

// Plot the estimate at its target time, keeping the price coordinate on settlement.
// At wide candle intervals many five-minute observations share the same screen pixels.
function forecastPositions(rows, width, historyWidth, right, now) {
  const pending = [],
    cells = new Map();
  const seconds = barSeconds[interval];
  let i = 0;
  for (const point of forecasts?.points || []) {
    if (point.status === 'pending') {
      const x =
        historyWidth + 8 + Math.max(0, Math.min(1, (point.due - now) / 3600)) * (right - historyWidth - 16);
      pending.push({ ...point, x });
      continue;
    }
    if (point.due < rows[0][0]) continue;
    while (i + 1 < rows.length && rows[i + 1][0] <= point.due) i++;
    const elapsed = point.due - rows[i][0];
    if (elapsed >= seconds) continue;
    const x = Math.max(4, Math.min(historyWidth - 4, (i + elapsed / seconds) * width));
    cells.set(Math.floor(x / 12), { ...point, x });
  }
  return [...cells.values(), ...pending];
}
function forecastLayer(points, historyWidth, right, h, lastX, lastY, base, y) {
  let svg = '';
  if (right > historyWidth) {
    const latest = points.at(-1);
    svg += rect(historyWidth, 3, right - historyWidth, base - 3, '#ffda54', 5, 0.035);
    svg += line(historyWidth, 3, historyWidth, base, '#84784b', '3 4');
    svg += line(lastX, lastY, latest.x, y(priceValue(latest)), '#cdb555', '4 4', 1.15);
    svg +=
      '<text class="price-target" x="' +
      (right - 2) +
      '" y="' +
      (h - 5) +
      '" text-anchor="end">' +
      stamp(latest.due) +
      '</text>';
  }
  for (const mark of points) {
    mark.y = y(priceValue(mark));
    const col = priceColors[mark.status],
      waiting = mark.status === 'pending';
    if (waiting && mark === points.at(-1)) {
      svg += '<circle cx="' + mark.x + '" cy="' + mark.y + '" r="9" fill="' + col + '" opacity=".15"/>';
    }
    svg +=
      '<circle class="prediction ' +
      mark.status +
      '" data-due="' +
      mark.due +
      '" cx="' +
      mark.x +
      '" cy="' +
      mark.y +
      '" r="' +
      (waiting ? 4.8 : 3.8) +
      '" stroke="#101524" stroke-width="1.35" fill="' +
      col +
      '"/>';
  }
  return svg;
}
function markDetails(point) {
  const diff = point.actual - point.estimate;
  return (
    (priceSource === 'live' ? '실시간' : '과거 검증') +
    ' · ' +
    priceStatus(point) +
    '\n' +
    stamp(point.issued, 'full') +
    ' → ' +
    targetPeriod(point) +
    (point.raw == null
      ? '\n환산 예상 '
      : '\n기준 ' + number(point.base) + '원 (' + percent(priceChange(point), 3) + ')\n예상 ') +
    priceLabel(point) +
    '원' +
    (point.actual == null
      ? ''
      : (point.window ? '  ·  5분 평균 ' : '  ·  이전 기준 실제 ') +
        number(point.actual, point.window ? 2 : 0) +
        '원\n오차 ' +
        (diff > 0 ? '+' : '') +
        number(diff, point.window ? 2 : 0) +
        '원')
  );
}

function market() {
  if (!bars.length) return;
  const box = $('marketChart'),
    gutter = Math.max(54, 16 + 7 * number(bars.at(-1)[4]).length),
    right = box.clientWidth - gutter,
    future = forecasts?.pending ? Math.min(140, Math.max(80, right * 0.2)) : 0,
    w = right - future,
    h = box.clientHeight;
  if (w < 40 || h < 60) return;
  box.querySelector('.tip').hidden = true;
  const rows = bars.slice(-Math.max(20, Math.floor(w / 7.4))),
    n = rows.length;
  const width = w / n,
    x = (i) => (i + 0.5) * width;
  const marks = forecastPositions(rows, width, w, right, data?.now || Date.now() / 1000);
  const estimates = marks.map(priceValue);
  const hi = Math.max(...rows.map((b) => b[2]), ...estimates),
    lo = Math.min(...rows.map((b) => b[3]), ...estimates);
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
    svg += line(0, y(p), right, y(p));
    if (Math.abs(y(p) - endY) > 18) svg += label(right + 10, y(p) + 4, number(p));
  }
  svg += line(0, bottom + 12, w, bottom + 12);
  const scale = volume > 1e6 ? 1e6 : volume > 1e3 ? 1e3 : 1;
  svg += label(
    right + 10,
    base - volHeight + 4,
    number(volume / scale, 1) + (scale === 1e6 ? 'M' : scale === 1e3 ? 'K' : ''),
  );
  svg += label(right + 10, base, '0');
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
    line(0, endY, right + 3, endY, tag, '4 4') +
    rect(right + 3, endY - 10, gutter - 4, 20, tag, 4) +
    label(right + gutter / 2 + 1, endY + 4, number(current[4]), 'middle', true);
  svg += forecastLayer(marks, w, right, h, x(n - 1), endY, base, y);
  paint('marketChart', svg, {
    w: right,
    historyWidth: w,
    h,
    rows,
    x,
    priceMarks: marks,
    find: (px) => Math.floor(px / width),
  });
  ohlc(current);
}
function benchmarkLabel() {
  const weight = data?.report?.limits?.max_weight;
  return Number.isFinite(weight) ? symbol + ' ' + +(weight * 100).toFixed(4) + '%' : symbol;
}
function returns() {
  const demo = series === 'demo';
  const v = demo ? data?.demo : data?.report?.validation;
  const amount = demo ? (v?.pnl ?? v?.realized + v?.unrealized) : v?.net * data?.report?.limits?.initial;
  const count = v?.fill_count ?? v?.fills?.length;
  const noTrades = count === 0 && !v?.open && !v?.closed;
  set('returnTitle', demo ? '데모 수익률' : '검증 수익률');
  $('compare').hidden = demo || !v;
  set('benchmarkLabel', benchmarkLabel() + ' 보유 비교');
  set('net', percent(v?.net, v?.net === 0 ? 2 : 4));
  set(
    'netAmount',
    Number.isFinite(amount)
      ? (amount > 0 ? '+' : '') + amount.toLocaleString('ko-KR', { maximumFractionDigits: 2 }) + '원'
      : '—',
  );
  color($('net'), v?.net);
  color($('netAmount'), amount);
  set('fillCount', v ? number(count) + '건' : '—');
  set('closed', v ? number(v.closed) + '회' : '—');
  set('win', v?.closed ? number((v.wins / v.closed) * 100, 1) + '%' : '—');
  set('dd', v ? number(v.drawdown * 100, v.drawdown ? 4 : 2) + '%' : '—');
  set(
    'explain',
    !demo
      ? '과거 시세로 모의 매매한 결과입니다. 데모 계좌에는 반영되지 않습니다.'
      : noTrades
        ? '시작 자금 ' + number(v.initial ?? v.equity) + '원 · 현재 평가액 ' + number(v.equity) + '원'
        : v?.open
          ? '보유 중 · 실현손익과 예상 매도 비용을 반영한 평가손익을 합산합니다.'
          : '데모 계좌 · 시작 자금 대비 누적 실현손익',
  );
  const rows = v?.curve || [],
    n = rows.length;
  set('range', n ? stamp(rows[0][0], 'full') + ' – ' + stamp(rows.at(-1)[0], 'full') + ' KST' : '');
  if (n < 2)
    return empty(
      'returnChart',
      demo
        ? noTrades
          ? '첫 데모 체결을 기다리고 있습니다.'
          : '계좌 평가 기록을 수집하고 있습니다.'
        : data?.imported
          ? '불러온 모델에는 과거 검증 기록이 없습니다.'
          : '검증할 시세를 수집하고 있습니다.',
    );
  const box = $('returnChart'),
    w = box.clientWidth - 72,
    h = box.clientHeight;
  const compare = !demo && $('benchmark').checked;
  const all = rows.flatMap((r) => (compare ? [r[1], r[2]] : [r[1]]));
  const hi = Math.max(0, ...all),
    lo = Math.min(0, ...all),
    span = hi - lo;
  const x = (i) => 2 + ((w - 6) * (rows[i][0] - rows[0][0])) / Math.max(1, rows[n - 1][0] - rows[0][0]);
  const y = (v) => (span ? 12 + ((hi - v) / span) * (h - 48) : (h - 24) / 2);
  const path = (k) =>
    rows.map((r, i) => (i ? 'L' : 'M') + x(i).toFixed(1) + ' ' + y(r[k]).toFixed(2)).join('');
  let svg =
    '<defs><linearGradient id="area" x2="0" y2="1"><stop stop-color="#8d80ff" stop-opacity=".32"/><stop offset="1" stop-color="#7467ff" stop-opacity="0"/></linearGradient></defs>';
  svg += axisX(rows, x, w, h, rows[n - 1][0] - rows[0][0] > 86400 ? 'day' : 'time');
  const decimals = span > 0.001 ? 2 : 4;
  // Use a single zero line for a flat return series.
  if (!span) {
    svg += label(w + 8, y(0) + 4, '0.00%');
    if (noTrades) svg += label(w / 2, y(0) - 15, demo ? '데모 체결 없음' : '모의 체결 없음', 'middle');
  }
  for (let i = 0; span && i <= 3; i++) {
    const val = hi - (span * i) / 3;
    svg += line(0, y(val), w, y(val)) + label(w + 8, y(val) + 4, number(val * 100, decimals) + '%');
  }
  if (compare)
    svg +=
      '<path d="' + path(2) + '" stroke="#92a5bf" stroke-width="1.6" fill="none" stroke-dasharray="5 4"/>';
  if (span)
    svg += '<path d="' + path(1) + ' L' + x(n - 1) + ' ' + y(0) + ' L2 ' + y(0) + 'Z" fill="url(#area)"/>';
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
    let nearest,
      distance = event.pointerType === 'touch' ? 21 : 12;
    for (const mark of p.priceMarks || []) {
      const d = Math.hypot(mark.x - px, mark.y - py);
      if (d <= distance) {
        distance = d;
        nearest = mark;
      }
    }
    if (!nearest && px > p.historyWidth) {
      tip.hidden = true;
      box.querySelector('.cursor').replaceChildren();
      ohlc(bars.at(-1));
      return;
    }
    const i = Math.max(0, Math.min(p.rows.length - 1, p.find(px))),
      x = nearest?.x ?? p.x(i),
      r = p.rows[i];
    box.querySelector('.cursor').innerHTML =
      line(x, 0, x, p.h - 20, '#9caaca', '4 4') + line(0, py, p.w, py, '#8090ac', '4 4');
    let text = stamp(r[0], 'full');
    if (nearest) {
      text = markDetails(nearest);
      ohlc(nearest.actual == null ? bars.at(-1) : r);
    } else if (id === 'marketChart') ohlc(r);
    else
      text +=
        '\nAI  ' +
        percent(r[1], 4) +
        (p.compare ? '\n' + benchmarkLabel() + '  ' + percent(r[2], 4) : '') +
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
  box.addEventListener('pointerleave', (event) => {
    if (event.pointerType === 'touch' && id === 'marketChart') return;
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
  cooldown: '방금 매도를 마쳐 다음 매수까지 기다립니다.',
  history: '예측에 필요한 시세를 모으고 있습니다.',
  stale: '모델을 다시 평가할 때까지 매수를 쉽니다.',
  position: '보유 수량을 유지합니다.',
  paused: '신규 주문이 중지되어 있습니다.',
  shock: '가격이 급하게 변해 이번에는 매수하지 않습니다.',
  minimum: '매도할 금액이 최소 주문액보다 적습니다.',
  time: '보유 시간 1시간이 지나 전량 청산했습니다.',
  stop: '손절 기준에 도달해 전량 청산했습니다.',
};
const holdLabels = {
  edge: '순수익 기준 미달',
  uncertainty: '예측 오차 반영 후 미달',
  risk: '주문·손실 한도',
  wait: '주문 시간 경과',
  cooldown: '재진입 대기',
  history: '시세·학습 대기',
  stale: '모델 재평가 대기',
  position: '보유 유지',
  paused: '관찰 모드',
  shock: '시세 급변',
  minimum: '최소 매도액 미달',
};
function patternReview(trial, effect) {
  $('patternTrial').hidden = !trial;
  if (!trial) return;
  set(
    'patternTarget',
    '연복리 ' +
      number(100 * trial.target) +
      '% 검증 · ' +
      number(trial.tested) +
      '개 조합 중 ' +
      trial.qualified +
      '개 통과',
  );
  set('patternName', trial.label + ' · 최대 ' + trial.hours / 24 + '일 보유');
  set(
    'patternReturns',
    '5년 연복리 ' +
      percent(trial.cagr, 3) +
      ' · 최근 2년 연복리 ' +
      percent(trial.recent, 3) +
      ' (' +
      trial.closed +
      '건 중 ' +
      trial.wins +
      '건 이익) · 최대 이익 1건 제외 ' +
      percent(trial.trimmed, 3),
  );
  set(
    'patternLearning',
    effect?.samples
      ? '1시간 예측 오차 학습 ' + effect.samples + '건 · 평균 절대오차 ' + number(100 * effect.mae, 3) + '%p'
      : '1시간 예측 오차 학습용 표본 대기 중',
  );
  set(
    'patternForward',
    '별도 모의 검증 · ' +
      stamp(trial.started, 'full') +
      '부터 ' +
      trial.matches +
      '회 탐지 · ' +
      (trial.holding ? '가상 보유 중 · ' : '') +
      '청산 ' +
      trial.forward_closed +
      '건 · 누적 ' +
      percent(trial.forward_net, 3) +
      ' · 데모 주문 미반영' +
      (trial.last_match ? ' · 마지막 탐지 시 1시간 보정 예측 ' + percent(trial.last_net, 3) : ''),
  );
}
function indicatorReview(d) {
  const review = d.report?.indicators;
  const available = review && d.indicators?.length === 3 && d.online;
  $('indicatorReview').hidden = !available;
  if (!available) return;
  const [rsi, atr, adx] = d.indicators;
  set('rsiValue', 'RSI ' + number(rsi, 1));
  set('atrValue', 'ATR ' + number(atr * 100, 3) + '%');
  set('adxValue', 'ADX ' + number(adx, 1));
  const base = d.report.entry.buffer;
  const extra = d.entry_buffer - base;
  const status = (r, active) => (r.active ? active : '기본값 유지') + ' · 검증 ' + number(r.samples) + '건';
  set(
    'riskAdjustment',
    '매수 기준 · ' + status(review.entry, extra > 0 ? number(extra * 100, 3) + '%p 추가' : '추가 가산 없음'),
  );
  set('bandAdjustment', '예상 범위 · ' + status(review.band, '변동 폭 조정'));
}
function reflectionReview(d) {
  const skipped = d.decision_review.skipped;
  $('skippedReview').hidden = !skipped?.evaluated;
  if (skipped?.evaluated) {
    set(
      'skippedReview',
      `매수를 보류한 ${skipped.evaluated}회 중 ${skipped.positive}회는 1시간 뒤에 팔았다면 비용을 빼도 이익이었습니다. ` +
        '겹치는 구간이 있으며 손절과 분할 매도는 반영하지 않았습니다.',
    );
  }
  const review = d.loss_review;
  $('reflectionReview').hidden = !review;
  if (!review) return;
  const last = review.last,
    learning = d.report?.reflection;
  set('lossSummary', `최근 7일 데모 복기 · 청산 ${review.closed}건 · 손실 ${review.losses}건`);
  $('lostTrade').hidden = !last;
  if (last) {
    const reason = { stop: '손절', model: '모델 판단', time: '보유 시간 만료' }[last.reason] || '청산';
    const hour = last.pending ? '채점 대기' : last.hour == null ? '시세 누락' : percent(last.hour, 3);
    set(
      'lostTrade',
      `${stamp(last.closed, 'full')} ${reason} · 매수 시 예상 ${percent(last.predicted, 3)} → ` +
        `확정 ${percent(last.net, 3)} (${number(last.pnl)}원, 매도 ${last.parts}회)` +
        (last.costs_only ? ' · 거래 비용으로 손실' : '') +
        ` · 1시간 보유 가정 ${hour}` +
        (last.closed >= (d.report?.reviewed ?? d.cutoff) ? ' · 재학습 대기' : ''),
    );
  }
  const result = learning?.samples
    ? ` · 과거 검증 ${number(learning.samples)}건 · 순수익률 평균 절대오차 ` +
      `${number(100 * learning.before, 4)} → ${number(100 * learning.after, 4)}%p`
    : '';
  set(
    'reflectionPerformance',
    learning
      ? `손실 ${learning.losses}건을 학습했습니다. 시장 상황 4가지 중 ${learning.active.filter(Boolean).length}가지에서 예측을 조정합니다.` +
          result
      : '첫 복기 학습 결과를 기다립니다.',
  );
  const sent = d.telegram?.last_sent,
    failed = d.telegram?.last_failed;
  set(
    'telegramStatus',
    !d.telegram
      ? '텔레그램 미설정'
      : failed > (sent || 0)
        ? '텔레그램 전송 실패 · ' + stamp(failed, 'full')
        : sent
          ? '텔레그램 전송 확인 · ' + stamp(sent, 'full')
          : '텔레그램 알림 대기 중',
  );
}
function decisionReview(d) {
  const r = d.decision_review;
  $('decisionReview').hidden = !r;
  if (!r) return;
  reflectionReview(d);
  indicatorReview(d);
  patternReview(d.pattern_trial, d.report?.pattern_effect);
  const best = r.best,
    learned = d.report?.breakout;
  set('reviewTitle', '최근 ' + r.hours + '시간 · 판단 ' + r.count + '회 · 매수 ' + r.buys + '회');
  set(
    'reviewWindow',
    r.count
      ? stamp(r.first, 'full') + ' – ' + stamp(r.latest, 'full') + ' KST · 5분 간격'
      : '다음 5분봉부터 판단 기록을 모읍니다.',
  );
  set(
    'holdReasons',
    Object.entries(r.holds)
      .map(([key, count]) => (holdLabels[key] || '기타') + ' ' + count + '회')
      .join(' · '),
  );
  set(
    'bestSignal',
    best ? '매수를 보류한 시점 중 가장 높은 예상 수익률 ' + percent(best.net, 3) + ' / 당시 기준 ' + percent(best.edge, 3) : '',
  );
  set(
    'entryRule',
    Number.isFinite(d.entry_buffer)
      ? '설정 기준 ' +
          percent(d.edge, 3) +
          '에 예측 오차 ' +
          number(d.entry_buffer * 100, 3) +
          '%p를 더해 예상 순수익률 ' +
          percent(d.edge + d.entry_buffer, 3) +
          ' 초과 시 매수를 검토합니다.'
      : '',
  );
  set(
    'moveRequired',
    '거래 비용까지 고려하면 가격이 ' + percent(d.required_move, 3) + '보다 더 오를 것으로 예상해야 매수를 검토합니다.',
  );
  const comparison = d.report?.entry_comparison;
  $('entryComparison').hidden = !comparison;
  if (comparison) {
    const outcome = (net, buys) => (buys ? percent(net, 4) + ' (매수 ' + buys + '회)' : '매수 없음');
    set(
      'entryComparison',
      '최근 ' +
        comparison.days +
        '일 과거 모의 검증 · 기존 ' +
        outcome(comparison.previous_net, comparison.previous_buys) +
        ' → 새 기준 ' +
        outcome(comparison.net, comparison.buys) +
        (comparison.zero_margin_buys
          ? ' · 새 기준 중 오차 가산 없이 매수한 ' + comparison.zero_margin_buys + '회 포함'
          : ''),
    );
  }
  set('breakoutCount', r.breakouts + '회');
  set(
    'breakoutLearning',
    learned
      ? '학습용 모의 진입 ' +
          learned.samples +
          '건 중 이익 ' +
          learned.wins +
          '건 · ' +
          (learned.adjustment ? '예측 보정 +' + number(learned.adjustment * 100, 3) + '%p' : '상향 보정 없음')
      : '돌파 사례를 수집하고 있습니다.',
  );
  $('breakoutNote').hidden = !r.recent.length;
  const rows = r.recent.map((event) => {
    const result = event.pending ? '채점 대기' : event.net == null ? '시세 누락' : percent(event.net, 3);
    const label =
      event.side === 'hold' ? holdLabels[event.reason] || '대기' : event.side === 'buy' ? '매수' : '매도';
    return (
      stamp(event.ts) + ' ' + label + ' · 예측 ' + percent(event.prediction, 3) + ' · 매도 가정 ' + result
    );
  });
  set('breakoutRows', rows.join('\n'));
}
function position(d) {
  const a = d.demo,
    open = a.quantity > 0;
  const won = (v, signed = false) => {
    if (!Number.isFinite(v)) return '—';
    const amount = Math.abs(v) < 0.005 ? 0 : v;
    return (signed && amount > 0 ? '+' : '') + number(amount, amount && Math.abs(amount) < 1 ? 2 : 0) + '원';
  };
  $('position').hidden = false;
  $('positionValues').hidden = $('unrealizedLine').hidden = !open;
  set('positionStatus', '데모 계좌 · ' + (open ? '보유 중' : '미보유'));
  set('positionQuantity', a.quantity.toLocaleString('ko-KR', { maximumFractionDigits: 8 }) + ' ' + symbol);
  set('cash', won(a.cash));
  set('realized', won(a.realized, true));
  color($('realized'), Math.round(a.realized * 100));
  if (open) {
    set('averagePrice', number(a.average, 2) + '원');
    set('markPrice', won(d.price));
    set('positionCost', won(a.cost));
    set('marketValue', d.price ? won(a.market_value) : '—');
    set('unrealized', d.price ? won(a.unrealized, true) + ' (' + percent(a.unrealized_rate) + ')' : '—');
    color($('unrealized'), d.price ? a.unrealized : 0);
    $('unrealizedLine').title = '예상 매도 비용을 뺀 금액에서 매수 수수료를 포함한 매입금액을 차감합니다.';
  }
}
function update(d) {
  const old = data;
  if (!old || old.markets.join() !== d.markets.join()) pairTabs(d);
  data = d;
  position(d);
  decisionReview(d);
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
      ? '학습 완료 · ' + stamp(d.ready_at) + ' 평가 반영'
      : null;
  set(
    'phase',
    (d.seeding ? '1분봉 수집 중' : training) ||
      (d.training_error === 'error'
        ? '재학습 오류'
        : d.cleanup_error
          ? '정리 오류'
          : d.training_error
            ? '표본 수집 중'
            : !d.online
              ? '시세 대기'
              : d.imported
                ? '불러온 모델'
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
  const status = !d.online
    ? '시세 대기'
    : d.demo.quantity > 0
      ? '홀드'
      : d.enabled
        ? '매수 시점 판단 중'
        : '관찰 중';
  set(
    'decision',
    holding ? status : (action.side === 'buy' ? '매수 ' : '매도 ') + number(action.percent, 2) + '%',
  );
  $('decision').classList.toggle('waiting', holding && status === '매수 시점 판단 중');
  $('decision').title = '최근 판단 ' + stamp(action.ts, 'full') + ' KST';
  color($('decision'), holding ? 0 : action.side === 'buy' ? 1 : -1);
  set('forecast', percent(action.prediction, 3));
  color($('forecast'), action.prediction);
  const reason =
    action.reason === 'model'
      ? action.side === 'buy'
        ? action.prediction > d.taper_from
          ? '예측값이 커서 주문 비중을 줄여 데모 매수했습니다.'
          : '가용 현금 기준 데모 매수'
        : '보유 ' + symbol + ' 수량 기준 데모 매도'
      : action.reason === 'edge'
        ? '예상 순수익률이 기본 기준 ' + percent(d.edge, 3) + ' 이하입니다.'
        : action.reason === 'uncertainty'
          ? '예측 오차를 반영한 매수 기준 ' + percent(d.edge + d.entry_buffer, 3) + ' 이하입니다.'
          : messages[action.reason];
  set(
    'reason',
    !d.online
      ? '시세 지연 · 마지막 판단 ' + stamp(action.ts, 'full') + ' KST'
      : d.seeding
        ? '첫 학습에 사용할 지난 7일간의 1분봉을 모으고 있습니다.'
        : action.reason === 'stale'
          ? '마지막 평가 후 2시간이 지나 새 평가가 끝날 때까지 매수하지 않습니다.'
          : !d.enabled && !d.demo.open
            ? '매매는 꺼져 있습니다. 학습과 예측은 계속합니다.'
            : reason,
  );
  set('trained', stamp(report?.learned ?? d.created, 'full'));
  set('next', stamp(d.next_fit));
  set('ticks', number(report?.ticks));
  set('samples', number(report?.competition?.samples ?? report?.samples));
  set('feedback', number(report?.feedback));
  const dir = report?.direction;
  set(
    'directionTraining',
    dir
      ? (dir.ready ? '방향 학습 ' : '방향 학습 자료 수집 중 · ') +
          number(dir.samples) +
          '건 · 이 중 실시간 채점 반영 ' +
          number(dir.feedback) +
          '건'
      : '',
  );
  $('samples').title = report?.imported
    ? '외부에서 불러온 모델입니다.'
    : report
      ? '시간순 검증 ' + report.folds + '회 · 평균 절대 오차 ' + number(report.mae * 100, 3) + '%p'
      : '';
  window.updateNetwork(d);
  const modelChanged =
    !old || old.cutoff !== d.cutoff || old.imported !== d.imported || old.created !== d.created;
  if (modelChanged || (priceSource === 'live' && old.forecast_revision !== d.forecast_revision))
    loadForecasts();
  if (modelChanged || old.forecast_revision !== d.forecast_revision) directionView.refresh(modelChanged);
  if (
    modelChanged ||
    old.forecast_revision !== d.forecast_revision ||
    old.report?.reviewed !== report?.reviewed
  )
    qualityView.refresh(d);
  if (modelChanged || (series === 'demo' && old.at !== d.at)) returns();
}
async function fetchJson(url, market = currentMarket) {
  const endpoint = new URL(url, location.origin);
  if (market) endpoint.searchParams.set('market', market);
  const res = await fetch(endpoint, { cache: 'no-store', signal: AbortSignal.timeout(8500) });
  if (res.status === 409 && market && market === currentMarket) location.replace('/dashboard');
  if (!res.ok) throw Error('HTTP ' + res.status);
  return res.json();
}
let getting = false,
  stateRequest = 0;
async function loadState(market = currentMarket, navigation = null) {
  if (getting && !navigation) return;
  const id = ++stateRequest;
  getting = true;
  try {
    const next = await fetchJson('/api/state', market);
    if (id !== stateRequest) return;
    if (market && next.market !== market) throw Error('Unexpected market');
    const changed = data && next.market !== data.market;
    if (changed) {
      // Keep the document in fullscreen and discard replies from the previous tab.
      if (navigation === 'tab') history.pushState(null, '', '/dashboard?market=' + next.market);
      data = null;
      bars = [];
      lastChart = 0;
      ++forecastRequest;
      showForecasts(null);
      directionView.clear();
      qualityView.clear();
    }
    update(next);
    if (changed || !requestId) loadBars(true);
    if (navigation === 'tab') $('pairTabs').querySelector('[aria-current]')?.focus({ preventScroll: true });
  } catch {
    if (id !== stateRequest) return;
    if (navigation === 'tab') return viewNotice('거래쌍을 불러오지 못했습니다. 잠시 후 다시 시도하세요.');
    if (navigation === 'history') return location.reload();
    $('connect').classList.remove('ok');
    set('mode', '서버 연결 지연');
    set('phase', '연결 대기');
    set('reason', '서버 연결 지연 · 마지막 수신 값입니다.');
    window.updateNetwork({ online: false });
  } finally {
    if (id === stateRequest) getting = false;
  }
}
$('pairTabs').addEventListener('click', (event) => {
  const tab = event.target.closest('a[data-market]');
  if (!tab || event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
  event.preventDefault();
  loadState(tab.dataset.market, 'tab');
});
window.addEventListener('popstate', () => {
  loadState(new URLSearchParams(location.search).get('market'), 'history');
});
async function loadBars(force = false) {
  if (!symbol) return;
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
const directionView = createDirectionView({ $, set, number, stamp, rate, tabs, fetchJson });
const qualityView = createQualityView({ $, set, number, stamp, rate, fetchJson });
tabs('period', (v) => {
  interval = v;
  loadBars(true);
});
tabs('priceSource', (v) => {
  priceSource = v;
  showForecasts(null);
  loadForecasts();
});
tabs('series', (v) => {
  series = v;
  $('returnChart').querySelector('.tip').hidden = true;
  returns();
});
$('benchmark').onchange = returns;

// Keep the whole dashboard, including the exit control, in the fullscreen element.
const root = document.documentElement;
const fullscreen = $('fullscreen');
const fullscreenElement = () => document.fullscreenElement || document.webkitFullscreenElement;
let expandedInTab = false,
  noticeTimer;
function viewNotice(message) {
  clearTimeout(noticeTimer);
  set('viewNotice', message);
  noticeTimer = setTimeout(() => set('viewNotice', ''), 4000);
}
function syncFullscreen() {
  const native = fullscreenElement() === root;
  if (native) expandedInTab = false;
  const active = native || expandedInTab;
  root.classList.toggle('expanded', active);
  fullscreen.setAttribute('aria-pressed', String(active));
  fullscreen.title = active ? '전체화면 종료' : '전체화면';
  fullscreen.setAttribute('aria-label', fullscreen.title);
  if (!expandedInTab) set('viewNotice', '');
}
function expandInTab() {
  if (fullscreenElement()) return;
  expandedInTab = true;
  syncFullscreen();
  viewNotice('전체화면을 사용할 수 없어 브라우저 안에서 확대했습니다.');
}
fullscreen.onclick = async () => {
  if (expandedInTab) {
    expandedInTab = false;
    syncFullscreen();
    return;
  }
  if (fullscreenElement()) {
    try {
      if (document.exitFullscreen) await document.exitFullscreen();
      else document.webkitExitFullscreen();
    } catch {
      viewNotice('브라우저의 전체화면 종료 버튼을 사용하세요.');
    }
    return;
  }
  try {
    if (root.requestFullscreen) await root.requestFullscreen();
    else if (root.webkitRequestFullscreen) root.webkitRequestFullscreen();
    else expandInTab();
  } catch {
    expandInTab();
  }
};
document.addEventListener('fullscreenchange', syncFullscreen);
document.addEventListener('webkitfullscreenchange', syncFullscreen);
document.addEventListener('webkitfullscreenerror', expandInTab);
window.addEventListener('pageshow', (event) => {
  syncFullscreen();
  if (event.persisted) directionView.showLatest();
});
document.addEventListener('keydown', (event) => {
  if (event.key === 'Escape' && expandedInTab && !$('priceLog').open) {
    expandedInTab = false;
    syncFullscreen();
  }
});

$('refresh').onclick = async () => {
  const b = $('refresh');
  b.disabled = true;
  b.classList.add('busy');
  directionView.showLatest();
  await Promise.all([
    loadState(),
    loadBars(),
    loadForecasts(),
    directionView.refresh(true),
    qualityView.refresh(data),
    new Promise((resolve) => setTimeout(resolve, 520)),
  ]);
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
  if (!document.hidden) {
    loadBars();
    directionView.retry();
    if (
      !forecasts ||
      (priceSource === 'live' &&
        forecasts.points.some((p) => p.status === 'pending' && p.due <= (Date.now() + offset) / 1000))
    )
      loadForecasts();
  }
}, 20000);
loadState();
