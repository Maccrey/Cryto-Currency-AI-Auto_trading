'use strict';

function createQualityView({ $, set, number, stamp, rate, fetchJson }) {
  const chart = $('qualityPlot'),
    svg = chart.querySelector('svg');
  const metrics = [
    ['hits', 'price', '1시간', '#ad9fff'],
    ['flat', 'price', '현재가 유지', '#9aacc9'],
    ['correct', 'direction', '4시간', '#55e0bd'],
  ];
  const states = {
    initial: '첫 모델 적용',
    waiting: '학습 자료 수집 중',
    collecting: '후보 검증 중',
    retained: '기존 모델 유지',
    promoted: '검증 통과 · 모델 교체',
    insufficient: '자료 부족 · 기존 모델 유지',
  };
  let days = [],
    index = -1,
    request = 0,
    positions = [];
  function render() {
    chart.setAttribute('aria-disabled', String(!days.length));
    $('qualityEmpty').hidden = !!days.length;
    if (!days.length) {
      svg.replaceChildren();
      positions = [];
      set('qualityDetail', '목표 시각의 날짜별로 집계합니다. 대기와 시세 누락은 제외합니다.');
      return;
    }
    if (index < 0 || index >= days.length) index = days.length - 1;
    const width = Math.max(195, chart.clientWidth),
      left = 40,
      right = width - 22;
    const first = days[0].day,
      last = days.at(-1).day;
    const y = (d, h, n) => 12 + 94 * (1 - d[h] / d[n]);
    const x = (day) =>
      last === first ? (left + right) / 2 : left + ((right - left) * (day - first)) / (last - first);
    positions = days.map((d) => x(d.day));
    let html = '';
    for (const v of [0, 50, 100]) {
      const cy = 12 + 94 * (1 - v / 100);
      html +=
        '<path d="M' +
        left +
        ' ' +
        cy +
        ' H' +
        right +
        '" stroke="#2f3b54" stroke-dasharray="3 4"/><text x="1" y="' +
        (cy + 4) +
        '">' +
        v +
        '%</text>';
    }
    html += '<path d="M' + positions[index] + ' 5V112" stroke="#7082ac"/>';
    metrics.forEach(([hits, total, , color], k) => {
      let previous = null;
      days.forEach((d, i) => {
        if (!d[total]) {
          previous = null;
          return;
        }
        const cx = positions[i] + (days.length < 14 ? (k - 1) * 7 : 0),
          cy = y(d, hits, total);
        if (previous && d.day - previous.day === 86400) {
          html +=
            '<line x1="' +
            previous.cx +
            '" y1="' +
            previous.cy +
            '" x2="' +
            cx +
            '" y2="' +
            cy +
            '" stroke="' +
            color +
            '" stroke-width="1.8" ' +
            (k === 1 ? 'stroke-dasharray="4 4"' : '') +
            '/>';
        }
        html +=
          '<circle class="quality-dot" cx="' +
          cx +
          '" cy="' +
          cy +
          '" r="' +
          (i === index ? 4 : 2.5) +
          '" fill="' +
          color +
          '" stroke="#111725"/>';
        previous = { cx, cy, day: d.day };
      });
    });
    const gap = Math.max(1, Math.ceil((58 * (last - first)) / 86400 / (right - left)));
    days.forEach((d, i) => {
      if (
        i === index ||
        (Math.abs(positions[i] - positions[index]) > 45 && ((d.day - first) / 86400) % gap === 0)
      ) {
        html +=
          '<text text-anchor="middle" x="' + positions[i] + '" y="129">' + stamp(d.day, 'day') + '</text>';
      }
    });
    svg.setAttribute('viewBox', '0 0 ' + width + ' 138');
    svg.innerHTML = html;
    const d = days[index];
    const text =
      stamp(d.day, 'day') +
      ' · ' +
      metrics
        .map(
          ([h, n, label]) =>
            label + ' ' + (d[n] ? rate(d[h], d[n]) + ' (' + d[h] + '/' + d[n] + ')' : '채점 대기'),
        )
        .join(' · ');
    set('qualityDetail', text);
    chart.setAttribute('aria-valuemax', String(days.length));
    chart.setAttribute('aria-valuenow', String(index + 1));
    chart.setAttribute('aria-valuetext', text);
  }
  chart.addEventListener('pointerdown', (e) => {
    if (!positions.length) return;
    const px = e.clientX - chart.getBoundingClientRect().left;
    index = positions.reduce(
      (best, v, i) => (Math.abs(v - px) < Math.abs(positions[best] - px) ? i : best),
      0,
    );
    render();
  });
  chart.addEventListener('keydown', (e) => {
    const next = { Home: 0, End: days.length - 1, ArrowLeft: index - 1, ArrowRight: index + 1 }[e.key];
    if (next == null || !days.length) return;
    e.preventDefault();
    index = Math.max(0, Math.min(days.length - 1, next));
    render();
  });
  new ResizeObserver(render).observe(chart);
  function details(d, result) {
    const report = d?.report,
      review = report?.competition,
      a = review?.latest;
    const trial = result?.trial;
    set(
      'qualityStatus',
      report ? '운영 ' + report.version + ' · ' + (states[review?.status] || '평가 대기') : '학습 준비 중',
    );
    set(
      'qualityTrial',
      review?.candidate && result
        ? '후보 ' +
            (trial?.version ? trial.version + ' · ' : '') +
            stamp(review.candidate, 'full') +
            ' · 동시 채점 ' +
            number(trial?.paired ?? 0) +
            ' / ' +
            number(result.minimum) +
            '건 이상 · 상승과 하락 각 12건 이상 필요'
        : '',
    );
    const c = review?.current,
      n = review?.challenger;
    set(
      'qualityScore',
      c && n
        ? '직전 평가 ' +
            number(review.paired) +
            '건 · 운영 → 후보 · 가격 ' +
            rate(c.price, review.paired) +
            ' → ' +
            rate(n.price, review.paired) +
            ' · 방향 ' +
            rate(c.direction, review.paired) +
            ' → ' +
            rate(n.direction, review.paired) +
            ' · 모의 수익률 ' +
            number(c.net * 100, 3) +
            '% → ' +
            number(n.net * 100, 3) +
            '%'
        : '',
    );
    set(
      'qualityFeedback',
      a
        ? '실제 체결 반영 ' +
            number(a.exact) +
            '건 · 예상가가 낮음 ' +
            a.low +
            ' / 높음 ' +
            a.high +
            ' / 범위 내 미체결 ' +
            a.gap +
            ' · 방향 반영 ' +
            number(review.feedback) +
            '건 · 상승 오판 ' +
            a.missed_up +
            ' / 하락 오판 ' +
            a.missed_down +
            ' · 매매 손실 ' +
            review.losses +
            '건'
        : '새 평가 자료 수집 중',
    );
    const peers = ['BTC', 'ETH', 'XRP'].filter((_, i) => a?.peers[i] > 0);
    set(
      'qualityContext',
      a
        ? '장기 시간봉 ' +
            number(a.hourly) +
            '개 · 연관 시세 ' +
            (peers.join('·') || '대기') +
            ' · 호가·체결 표본 ' +
            number(a.flow) +
            '개' +
            (d.flow_error ? ' (수집 지연)' : d.flow_at ? ' · 최근 수집 ' + stamp(d.flow_at) : '')
        : '',
    );
    $('qualityLevels').hidden = !trial?.candidates?.length;
    const choices = $('qualityChoices');
    choices.replaceChildren();
    if (!trial?.candidates?.length) return;
    set(
      'qualityQuote',
      '검증 후보 · ' +
        stamp(trial.issued) +
        ' · ' +
        ['하락장', '횡보장', '상승장'][trial.regime + 1] +
        ' · 예상 ' +
        number(trial.level) +
        (trial.touch_enabled === false ? '원 (가격 보정 보류)' : '원') +
        ' · 4시간 ' +
        (trial.up >= 0.5 ? 'UP' : 'DOWN'),
    );
    for (const [level, score] of trial.candidates) {
      const item = document.createElement('div');
      item.textContent = number(level) + '원 · ' + rate(score, 1);
      const bar = document.createElement('i');
      bar.style.width = 100 * Math.min(1, Math.max(0, score)) + '%';
      item.appendChild(bar);
      choices.appendChild(item);
    }
  }
  function clear() {
    request++;
    days = [];
    index = -1;
    render();
    details(null, null);
  }
  async function refresh(d) {
    if (!d?.market) return;
    const id = ++request;
    try {
      const result = await fetchJson('/api/quality', d.market);
      if (id !== request || d.market !== result.market) return;
      const selected = index >= 0 && index < days.length - 1 ? days[index].day : null;
      days = result.days;
      index = days.findIndex((day) => day.day === selected);
      render();
      details(d, result);
    } catch {
      if (id !== request) return;
      clear();
      set('qualityEmpty', '채점 기록 연결 대기');
    }
  }
  clear();
  return { clear, refresh };
}
