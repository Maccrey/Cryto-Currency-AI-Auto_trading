'use strict';

function createQualityView({ $, set, number, stamp, rate, fetchJson }) {
  const chart = $('qualityPlot'),
    svg = chart.querySelector('svg');
  const metrics = [
    ['hits', 'price', '1시간', '#ad9fff'],
    ['flat', 'price', '현재가 유지', '#9aacc9'],
    ['correct', 'direction', '4시간', '#55e0bd'],
  ];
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
  function node(tag, text, cls) {
    const item = document.createElement(tag);
    if (text != null) item.textContent = text;
    if (cls) item.className = cls;
    return item;
  }

  function scoreCard(title, score) {
    const card = node('article', null, 'score-card');
    const header = node('div', null, 'row');
    header.append(node('h3', title));
    card.append(header);
    if (!score?.count) {
      card.append(node('p', '아직 결과가 나온 예측이 없습니다.', 'no-scores'));
      return card;
    }
    const n = score.count,
      diff = score.challenger - score.current;
    const change =
      diff === 0
        ? '동률'
        : number(Math.abs(diff)) +
          '건 ' +
          (diff > 0 ? '더' : '덜') +
          ' 맞힘 · ' +
          (diff > 0 ? '+' : '−') +
          number((Math.abs(diff) * 100) / n, 2) +
          '%p';
    header.append(node('span', change, 'score-change ' + (diff > 0 ? 'gain' : diff < 0 ? 'loss' : 'even')));
    for (const [name, key] of [
      ['새 모델', 'challenger'],
      ['운영 모델', 'current'],
    ]) {
      const hits = score[key];
      const line = node('div', null, 'score-line ' + key);
      const bar = node('div', null, 'score-track');
      bar.setAttribute('aria-hidden', 'true');
      const fill = node('i');
      fill.style.width = (100 * hits) / n + '%';
      bar.append(fill);
      line.append(
        node('b', name),
        bar,
        node('strong', rate(hits, n)),
        node('span', number(hits) + '/' + number(n) + '건'),
      );
      card.append(line);
    }
    return card;
  }

  function decision(info) {
    const box = $('lastDecision');
    box.hidden = !info;
    if (!info) return;
    const applied = info.status === 'promoted';
    const short = info.status === 'insufficient';
    set(
      'decisionTitle',
      applied
        ? '직전 결과 · 새 모델로 교체'
        : short
          ? '직전 결과 · 평가 자료가 부족해 기존 모델 유지'
          : '직전 결과 · 기존 모델을 유지한 이유',
    );
    set('decisionWhen', stamp(info.at, 'full') + ' KST · ' + number(info.paired) + '건 비교');
    $('decisionNames').replaceChildren(
      node('span', (applied ? '이전 모델 ' : '계속 사용 ') + info.incumbent),
      node('span', (applied ? '새로 적용 ' : '적용하지 않음 ') + info.proposed),
    );
    const reasons = $('decisionReasons');
    reasons.replaceChildren(...info.reasons.map((reason) => node('li', reason)));
    reasons.hidden = !info.reasons.length;
    const stats = $('qualityScore');
    stats.parentElement.hidden = !info.paired || short;
    stats.replaceChildren();
    if (!info.paired || short) return;
    const format = (key, v) =>
      ['price', 'direction'].includes(key)
        ? rate(v, info.paired) + ' (' + number(v) + '건)'
        : key === 'mae'
          ? number(v, 4) + '원'
          : number(v * 100, key === 'balanced' ? 2 : 3) + '%';
    for (const [key, label] of [
      ['price', '1시간 가격'],
      ['direction', '4시간 방향'],
      ['balanced', '상승·하락별 적중률의 평균'],
      ['mae', '평균 가격 오차'],
      ['net', '비용을 뺀 모의 수익률'],
      ['drawdown', '모의 최대 낙폭'],
    ]) {
      const line = node('div');
      line.append(
        node('span', label),
        node('b', format(key, info.current[key]) + ' → ' + format(key, info.challenger[key])),
      );
      stats.append(line);
    }
    stats.prepend(node('p', '평가 당시 운영 모델 → 새 모델'));
  }

  function details(d, result) {
    const report = d?.report,
      review = report?.competition,
      a = review?.latest;
    const trial = result?.trial,
      comparing = !!(review?.candidate && result);
    set('qualityStatus', comparing ? '실시간 비교 중' : report ? '새 모델 준비 중' : '학습 준비 중');
    const names = $('modelNames'),
      scores = $('modelScores');
    names.replaceChildren();
    scores.replaceChildren();
    if (report)
      names.append(
        node(
          'span',
          '운영 모델  ' + report.version + ' · ' + stamp(report.cutoff, 'full') + ' KST',
          'current',
        ),
      );
    if (comparing) {
      names.append(
        node(
          'span',
          '새 모델  ' + (trial?.version || '첫 예측 대기') + ' · ' + stamp(review.candidate, 'full') + ' KST',
          'challenger',
        ),
      );
      scores.append(
        scoreCard('1시간 가격 적중률', trial?.price),
        scoreCard('4시간 방향 적중률', trial?.direction),
      );
    }
    $('modelProgress').hidden = !comparing;
    if (comparing) {
      const count = trial?.paired ?? 0,
        min = result.minimum,
        side = result.minimum_side ?? 12;
      const up = trial?.rises ?? 0,
        down = trial?.falls ?? 0;
      const progress = $('reviewProgress');
      progress.max = min;
      progress.value = Math.min(min, count);
      set('qualityTrial', '두 예측 모두 채점 완료 · ' + number(count) + ' / ' + number(min) + '건');
      set('reviewCounts', '실제 상승 ' + number(up) + '건 · 하락 ' + number(down) + '건');
      set(
        'reviewHint',
        count >= min && Math.min(up, down) >= side
          ? '비교할 자료가 모였습니다. 다음 학습 때 교체 여부를 결정합니다.'
          : '같은 시각에 낸 예측끼리 비교합니다. 두 결과가 모두 나온 ' +
              min +
              '건 이상과 상승·하락 각각 ' +
              side +
              '건 이상이 필요합니다.',
      );
    }
    decision(result?.last_decision);
    set(
      'qualityFeedback',
      a
        ? '체결 기록 ' +
            number(a.exact) +
            '건을 학습했습니다. 예상가가 실제보다 낮았던 경우 ' +
            a.low +
            '건, 높았던 경우 ' +
            a.high +
            '건, 가격 범위 안에서 거래되지 않은 경우 ' +
            a.gap +
            '건입니다.\n방향 학습 ' +
            number(review.feedback) +
            '건 중 놓친 상승 ' +
            a.missed_up +
            '건, 놓친 하락 ' +
            a.missed_down +
            '건입니다. 손실로 끝난 매매는 ' +
            review.losses +
            '건입니다.'
        : '학습 자료를 모으고 있습니다.',
    );
    const peers = ['BTC', 'ETH', 'XRP'].filter((_, i) => a?.peers[i] > 0);
    set(
      'qualityContext',
      a
        ? '1시간봉 ' +
            number(a.hourly) +
            '개 · 함께 본 종목 ' +
            (peers.join('·') || '없음') +
            ' · 호가와 체결량 ' +
            number(a.flow) +
            '건' +
            (d.flow_error ? ' (수집 지연)' : d.flow_at ? ' · 최근 수집 ' + stamp(d.flow_at) : '') +
            (review.equal_sides ? ' · 상승과 하락의 학습 비중을 조정했습니다.' : '')
        : '',
    );
    $('qualityLevels').hidden = !trial?.candidates?.length;
    const choices = $('qualityChoices');
    choices.replaceChildren();
    if (!trial?.candidates?.length) return;
    set(
      'qualityQuote',
      '새 모델의 예측 · ' +
        stamp(trial.issued) +
        ' · ' +
        ['하락장', '횡보장', '상승장'][trial.regime + 1] +
        ' · 예상 ' +
        number(trial.level) +
        (trial.touch_enabled === false ? '원 (기본 예상가)' : '원') +
        ' · 4시간 뒤 ' +
        (trial.up >= 0.5 ? '상승' : '하락'),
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
