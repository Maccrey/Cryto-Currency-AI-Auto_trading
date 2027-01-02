'use strict';

// The four-hour direction history has its own source, timeline and score.
function createDirectionView({ $, set, number, stamp, rate, tabs, fetchJson }) {
  const chart = $('directionPlot');
  const svg = chart.querySelector('svg');
  const names = { hit: '정답', miss: '오답', pending: '대기', flat: '보합', missing: '시세 누락' };
  const colors = { hit: '#38df93', miss: '#ff4f63', pending: '#ffda54', flat: '#a4b2cf', missing: '#626e84' };
  let source = 'live',
    request = 0,
    result = null,
    selected = -1,
    pinnedIssued = null, // Only an explicit choice of an older prediction pauses live updates.
    dots = [];
  const side = (p) => (p.side === 'up' ? '▲ UP' : '▼ DOWN');
  const range = (p) => stamp(p.due, 'full') + ' – ' + stamp(p.due + 300);
  const stage = (p) =>
    p.status !== 'pending' ? names[p.status] : Date.now() / 1000 + offset / 1000 < p.due ? '대기' : '집계 중';
  const outcome = (p) =>
    p.actual == null
      ? stage(p)
      : '5분 평균 ' +
        number(p.actual, 2) +
        '원 · 실제 ' +
        (p.actual === p.base ? '보합' : p.actual > p.base ? 'UP' : 'DOWN') +
        ' · ' +
        stage(p) +
        ' (' +
        number(p.samples) +
        '개 시세)';
  const describe = (p) =>
    stamp(p.issued, 'full') +
    ' 발행 · ' +
    side(p) +
    ' · 기준 ' +
    number(p.base) +
    '원 → ' +
    range(p) +
    ' · ' +
    outcome(p);
  function render() {
    const rows = result?.points || [];
    const latest = rows.at(-1);
    const live = source === 'live';
    const current = live && latest?.status !== 'pending' ? null : latest;
    set('directionNow', current ? side(current) : '—');
    $('directionNow').className = current?.side || '';
    set(
      'directionTime',
      current
        ? (live ? '기준 ' : '마지막 검증 · 기준 ') + number(current.base) + '원 · ' + range(current) + ' KST'
        : live
          ? '다음 예측 대기'
          : '검증 기록 대기',
    );
    set('directionRateLabel', live ? '실시간 적중률' : '과거 검증 적중률');
    set('directionRate', result?.scored ? rate(result.hit, result.scored) : '—');
    set('directionCount', result ? number(result.hit) + ' / ' + number(result.scored) + '건' : '');
    for (const key of ['Hit', 'Miss', 'Pending', 'Flat'])
      set('dir' + key, number(result?.[key.toLowerCase()]));
    const closed = rows.findLast((p) => p.actual != null);
    set(
      'directionLatest',
      closed
        ? '최근 채점 · ' + describe(closed)
        : latest
          ? '첫 결과는 ' + stamp(rows[0].due + 300, 'full') + ' KST부터 확인할 수 있습니다.'
          : '',
    );
    set(
      'directionNote',
      (live ? '실시간 발행 기록 · 약 3초마다 수집한 시세' : '과거 시세를 사용한 시간순 검증') +
        ' · 예측할 때보다 4시간 뒤 5분간의 평균가가 높으면 상승, 낮으면 하락입니다. 같은 가격이면 어느 쪽도 맞히지 못한 것으로 셉니다. 대기 중이거나 시세가 없으면 제외합니다.' +
        (result?.missing ? ' 시세 누락 ' + number(result.missing) + '건.' : ''),
    );
    $('directionEmpty').hidden = !!rows.length;
    chart.setAttribute('aria-disabled', String(!rows.length));
    if (!rows.length) {
      svg.replaceChildren();
      dots = [];
      set('directionEmpty', result ? '표시할 방향 예측이 없습니다.' : '방향 예측을 불러오는 중');
      set('directionPage', '—');
      set('directionDetail', '');
      $('dirBack').disabled = $('dirNext').disabled = $('dirLatest').disabled = true;
      return;
    }
    const last = rows.length - 1;
    selected = pinnedIssued === null ? last : rows.findIndex((p) => p.issued === pinnedIssued);
    if (selected < 0 || selected === last) {
      pinnedIssued = null;
      selected = last;
    }
    const width = Math.max(200, chart.clientWidth),
      left = 51,
      right = width - 14;
    const size = Math.max(12, Math.min(108, Math.floor((right - left) / 11)));
    const page = Math.floor((last - selected) / size);
    const end = rows.length - page * size,
      start = Math.max(0, end - size);
    const x = (i) => (end - start === 1 ? right : left + ((right - left) * (i - start)) / (end - start - 1));
    const y = (p) => (p.side === 'up' ? 25 : 72);
    let content = '';
    for (const [name, lane] of [
      ['UP', 25],
      ['DOWN', 72],
    ]) {
      content +=
        '<text x="1" y="' +
        (lane + 4) +
        '" fill="#bbc9e0">' +
        name +
        '</text><path d="M' +
        left +
        ' ' +
        lane +
        ' H' +
        right +
        '" stroke="#32415d" stroke-dasharray="3 4"/>';
    }
    dots = rows.slice(start, end).map((p, i) => ({ p, i: start + i, x: x(start + i), y: y(p) }));
    content +=
      '<polyline fill="none" stroke="#52678a" stroke-width="1.4" points="' +
      dots.map((m) => m.x + ',' + m.y).join(' ') +
      '"/>';
    for (const m of dots) {
      const c = colors[m.p.status];
      if (m.i === selected)
        content +=
          '<path d="M' +
          m.x +
          ' 9V86" stroke="' +
          c +
          '" opacity=".75"/><circle cx="' +
          m.x +
          '" cy="' +
          m.y +
          '" r="7.5" fill="#101623" stroke="' +
          c +
          '"/>';
      content +=
        '<circle class="direction-dot ' +
        m.p.status +
        '" cx="' +
        m.x +
        '" cy="' +
        m.y +
        '" r="4" fill="' +
        c +
        '" stroke="#101623"/>';
    }
    if (end - start > 1 && width > 245)
      content +=
        '<text x="' + left + '" y="104" fill="#95a6bf">' + stamp(rows[start].issued, 'full') + '</text>';
    content +=
      '<text text-anchor="end" x="' +
      right +
      '" y="104" fill="#95a6bf">' +
      stamp(rows[end - 1].issued, 'full') +
      '</text>';
    svg.setAttribute('viewBox', '0 0 ' + width + ' 112');
    svg.innerHTML = content;
    const label = describe(rows[selected]);
    chart.setAttribute('aria-valuemax', String(rows.length));
    chart.setAttribute('aria-valuenow', String(selected + 1));
    chart.setAttribute('aria-valuetext', label);
    set('directionDetail', label);
    set('directionPage', '발행 순 ' + number(start + 1) + '–' + number(end) + ' / ' + number(rows.length));
    $('dirBack').disabled = start === 0;
    $('dirNext').disabled = end === rows.length;
    $('dirLatest').disabled = pinnedIssued === null;
    $('dirBack').onclick = () => select(start - 1);
    // Land on the right edge of each page, even when the oldest page is only partly filled.
    $('dirNext').onclick = () => select(end + size - 1);
  }
  function select(i) {
    if (!result?.points.length) return;
    const rows = result.points;
    pinnedIssued = i >= rows.length - 1 ? null : rows[Math.max(0, i)].issued;
    render();
  }
  function showLatest() {
    pinnedIssued = null;
    render();
  }
  $('dirLatest').onclick = showLatest;
  // A vertical swipe across the chart should not pin a historical prediction.
  chart.addEventListener('click', (e) => {
    if (!dots.length) return;
    const px = e.clientX - chart.getBoundingClientRect().left;
    select(dots.reduce((a, b) => (Math.abs(px - a.x) < Math.abs(px - b.x) ? a : b)).i);
  });
  chart.addEventListener('keydown', (e) => {
    const pos = { ArrowLeft: selected - 1, ArrowRight: selected + 1, Home: 0, End: Infinity }[e.key];
    if (pos != null) {
      e.preventDefault();
      select(pos);
    }
  });
  new ResizeObserver(render).observe(chart);
  function clear() {
    request++;
    result = null;
    showLatest();
  }
  async function refresh(force = false) {
    if (!force && source !== 'live') return;
    const id = ++request;
    try {
      const next = await fetchJson('/api/directions?source=' + source);
      if (id !== request || next.source !== source) return;
      result = next;
      render();
    } catch {
      if (id !== request) return;
      clear();
      set('directionEmpty', '방향 기록을 다시 불러오는 중입니다.');
    }
  }
  tabs('directionSource', (v) => {
    source = v;
    clear();
    refresh(true);
  });
  return {
    clear,
    showLatest,
    refresh,
    retry() {
      if (
        !result ||
        (source === 'live' &&
          result.points.some((p) => p.status === 'pending' && p.due + 300 <= (Date.now() + offset) / 1000))
      )
        refresh(true);
      else if (source === 'live') render();
    },
  };
}
