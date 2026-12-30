// Read-only dashboard test with synthetic responses. See dashboard_fullscreen.cjs for prerequisites.
const assert = require('node:assert/strict');
const test = require('node:test');
const { chromium } = require('playwright-core');

test('Negative forecasts and historical losses stay separate from an untouched demo', async (t) => {
  const browser = await chromium.launch({
    executablePath: process.env.CHROME_PATH || '/usr/bin/google-chrome',
  });
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 390, height: 844 } });
  const origin = 'http://127.0.0.1:8080';
  await page.route('**/*', async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    if (request.method() !== 'GET' || url.origin !== origin) return route.abort();
    if (url.pathname !== '/api/state') return route.continue();
    const response = await route.fetch();
    const d = await response.json();
    const start = d.now - 3600;
    d.decision.prediction = -0.005;
    d.demo = {
      initial: 10000000,
      equity: 10000000,
      cash: 10000000,
      quantity: 0,
      realized: 0,
      pnl: 0,
      net: 0,
      drawdown: 0,
      closed: 0,
      fill_count: 0,
      fills: [],
      curve: [
        [start, 0],
        [d.now, 0],
      ],
    };
    d.report = {
      limits: { initial: 10000000 },
      validation: {
        net: -0.000004,
        closed: 1,
        wins: 0,
        drawdown: 0.000004,
        fills: [
          [start, 'buy', 1100, null],
          [d.now, 'sell', 1099, -40],
        ],
        curve: [
          [start, 0, 0],
          [d.now, -0.000004, -0.001],
        ],
      },
    };
    return route.fulfill({ response, json: d });
  });
  await page.goto(origin + '/dashboard');
  await page.waitForSelector('#returnChart circle');
  const text = (id) => page.locator('#' + id).innerText();
  assert.equal(await text('forecast'), '-0.500%');
  assert.equal(await text('returnTitle'), '데모 수익률');
  assert.equal(await text('net'), '0.00%');
  assert.equal(await text('netAmount'), '0원');
  assert.equal(await text('fillCount'), '0건');
  const labels = await page.locator('#returnChart text').allTextContents();
  assert.deepEqual(
    labels.filter((s) => s.endsWith('%')),
    ['0.00%'],
  );
  await page.click('#series [data-value="validation"]');
  assert.equal(await text('returnTitle'), '검증 수익률');
  assert.equal(await text('net'), '-0.0004%');
  assert.equal(await text('netAmount'), '-40원');
  assert.equal(await text('fillCount'), '2건');
  assert.equal(await text('closed'), '1회');
  assert.equal(await text('realized'), '0원');
  await page.click('#series [data-value="demo"]');
  assert.equal(await text('net'), '0.00%');
  assert.equal(await text('netAmount'), '0원');
});
