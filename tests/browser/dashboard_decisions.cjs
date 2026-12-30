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
    d.required_move = 0.005012;
    d.report = { ...d.report, breakout: { samples: 14, wins: 2, adjustment: 0 } };
    d.decision_review = {
      hours: 14,
      count: 168,
      buys: 0,
      holds: { edge: 166, stale: 2 },
      first: d.now - 50100,
      latest: d.now,
      best: { net: -0.00389, edge: 0.0008 },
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
    '순수익 기준 미달 166회',
    '모델 만료 2회',
    '-0.389%',
    '+0.501%',
    '14건 중 이익 2건',
    '채점 대기',
    '매도 가정 +0.270%',
  ])
    assert.ok(content.includes(label), label);
  assert.equal(await page.locator('#fillCount').innerText(), '0건');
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
