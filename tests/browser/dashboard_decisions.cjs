// Read-only render check against the local dashboard, using synthetic decision history.
const assert = require('node:assert/strict');
const test = require('node:test');
const { chromium } = require('playwright-core');

test('Decision history distinguishes missed breakouts from demo fills', async (t) => {
  const browser = await chromium.launch({
    executablePath: process.env.CHROME_PATH || '/usr/bin/google-chrome',
  });
  t.after(() => browser.close());
  const page = await browser.newPage();
  const origin = 'http://127.0.0.1:8080';
  const errors = [];
  page.on('pageerror', (error) => errors.push(error.message));
  await page.route('**/*', async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    if (request.method() !== 'GET' || url.origin !== origin) return route.abort();
    if (url.pathname !== '/api/state') return route.continue();
    const response = await route.fetch();
    const d = await response.json();
    d.demo.fill_count = 0;
    d.enabled = d.online = true;
    d.decision = { ...d.decision, side: 'hold', prediction: 0.0032, reason: 'uncertainty' };
    d.edge = 0.0008;
    d.entry_buffer = 0.003;
    d.required_move = 0.00802;
    d.report = { ...d.report, breakout: { samples: 14, wins: 2, adjustment: 0 } };
    d.indicators = [58.21, 0.00312, 19.32];
    d.report.entry = { buffer: 0.002 };
    d.loss_review = { closed: 0, losses: 0, last: null };
    d.report.reflection = {
      samples: 910,
      losses: 0,
      active: [false, true, true, false],
      before: 0.00328,
      after: 0.00321,
    };
    d.telegram = { last_sent: d.now, last_failed: d.now - 30 };
    d.report.indicators = {
      entry: { active: true, samples: 900 },
      band: { active: false, samples: 812 },
    };
    d.report.entry_comparison = {
      days: 5,
      previous_net: -0.00015,
      previous_buys: 2,
      net: -0.00005,
      buys: 1,
      zero_margin_buys: 1,
    };
    d.pattern_trial = {
      target: 0.1,
      tested: 1215,
      qualified: 0,
      hours: 168,
      label: '거래대금 4배 이상',
      recent: 0.00302,
      cagr: 0.00548,
      closed: 8,
      wins: 1,
      trimmed: -0.00492,
      started: d.now - 7200,
      matches: 1,
      holding: true,
      forward_closed: 0,
      forward_net: -0.00052,
      last_match: d.now - 3600,
      last_net: -0.004,
    };
    d.report.pattern_effect = { samples: 3, mae: 0.005 };
    d.decision_review = {
      hours: 14,
      count: 168,
      buys: 0,
      skipped: { evaluated: 152, positive: 33 },
      holds: { edge: 165, uncertainty: 1, stale: 2 },
      first: d.now - 50100,
      latest: d.now,
      best: { net: 0.0032, edge: 0.0038 },
      breakouts: 2,
      recent: [
        { ts: d.now, side: 'hold', reason: 'edge', prediction: -0.004, pending: true },
        { ts: d.now - 7200, side: 'hold', reason: 'edge', prediction: -0.006, net: 0.0027 },
      ],
    };
    return route.fulfill({ response, json: d });
  });
  await page.goto(origin + '/dashboard');
  const review = page.locator('#decisionReview');
  await review.locator('summary').click();
  const content = await review.innerText();
  for (const label of [
    '판단 168회 · 매수 0회',
    '최근 7일 데모 복기 · 청산 0건 · 손실 0건',
    '손실 0건을 학습했습니다. 시장 상황 4가지 중 2가지에서 예측을 조정합니다.',
    '순수익률 평균 절대오차 0.3280 → 0.3210%p',
    '텔레그램 전송 확인',
    '매수를 보류한 152회 중 33회',
    '순수익 기준 미달 165회',
    '예측 오차 반영 후 미달 1회',
    '모델 재평가 대기 2회',
    '+0.320% / 당시 기준 +0.380%',
    '설정 기준 +0.080%에 예측 오차 0.300%p',
    '예상 순수익률 +0.380% 초과',
    'RSI 58.2',
    'ATR 0.312%',
    'ADX 19.3',
    '매수 기준 · 0.100%p 추가 · 검증 900건',
    '예상 범위 · 기본값 유지 · 검증 812건',
    '최근 5일 과거 모의 검증 · 기존 -0.0150% (매수 2회) → 새 기준 -0.0050% (매수 1회)',
    '오차 가산 없이 매수한 1회 포함',
    '연복리 10% 검증 · 1,215개 조합 중 0개 통과',
    '최근 2년 연복리 +0.302%',
    '최대 이익 1건 제외 -0.492%',
    '1시간 예측 오차 학습 3건',
    '가상 보유 중 · 청산 0건 · 누적 -0.052% · 데모 주문 미반영',
    '+0.802%',
    '14건 중 이익 2건',
    '채점 대기',
    '매도 가정 +0.270%',
  ])
    assert.ok(content.includes(label), label);
  assert.equal(await page.locator('#fillCount').innerText(), '0건');
  assert.match(await page.locator('#reason').innerText(), /예측 오차를 반영한 매수 기준 \+0\.380%/);
  for (const width of [1440, 850, 390, 320]) {
    await page.setViewportSize({ width, height: 900 });
    assert.ok(
      await review.evaluate(
        (el) => el.scrollWidth <= el.clientWidth && document.documentElement.scrollWidth <= innerWidth,
      ),
    );
  }
  assert.deepEqual(errors, []);
});
