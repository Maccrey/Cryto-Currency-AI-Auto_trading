// Render synthetic issued / replay records. Only GETs to the local dashboard.
const assert = require('node:assert/strict');
const test = require('node:test');
const { chromium } = require('playwright-core');

test('One-hour price shows unrounded changes, source inputs and a matched baseline', async (t) => {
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
    if (url.pathname !== '/api/forecasts') return route.continue();
    const source = url.searchParams.get('source');
    const live = source === 'live';
    const issued = Math.floor(Date.now() / 1000) - 10;
    const point = {
      issued,
      due: issued + 3600,
      estimate: 1000,
      raw: 1000.28,
      base: 1000,
      change: 0.00028,
      momentum: -0.004,
      volume_ratio: 1.82,
      vwap_gap: 0.00002,
      error80: 0.005,
      base_error80: 0.004,
      status: 'pending',
      actual: null,
    };
    const historical = {
      ...point,
      issued: issued - 3600,
      due: issued,
      actual: 1001,
      status: 'miss',
      error80: null,
    };
    const legacy = { issued: issued - 3900, due: issued - 300, estimate: 1001, actual: 1001, status: 'hit' };
    return route.fulfill({
      json: {
        source,
        hits: live ? 1 : 0,
        misses: 1,
        pending: live ? 1 : 0,
        accuracy: live ? 0.5 : 0,
        mae: live ? 0.5 : 1,
        points: live ? [legacy, historical, point] : [historical],
        comparison: { count: 1, same: 1, mae: 0.72, baseline_mae: 1 },
        intervals: { count: 1, inside: 1, fixed: 0 },
      },
    });
  });
  await page.goto(origin + '/dashboard?market=KRW-XRP');
  await page.getByText('1,000.28원', { exact: true }).first().waitFor();
  const panel = page.locator('#priceBasis');
  await panel.locator('summary').click();
  for (const label of [
    '+0.028%',
    '1.82배',
    'AI 0.720원',
    '현재가 유지 1.000원',
    '보조지표로 조정한 예상 범위',
    '실시간 채점 1건 중 예상 범위 안 1건',
    '기본 범위 안 0건',
  ]) {
    assert.ok((await panel.innerText()).includes(label), label);
  }
  for (const width of [320, 390, 768, 1440]) {
    await page.setViewportSize({ width, height: 800 });
    assert.equal(
      await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth),
      true,
      String(width),
    );
    await page.locator('#openLog').click();
    const rows = page.locator('#logRows tr');
    assert.equal(await rows.count(), 3);
    assert.match(await rows.first().innerText(), /1,000\s+1,000.28\s+\+0.028%/);
    assert.match(await rows.last().innerText(), /—\s+1,001\s+—/);
    await page.locator('#closeLog').click();
  }
  await page.locator('#priceSource [data-value="replay"]').click();
  await page
    .locator('#priceMove')
    .getByText(/마지막 검증 기준/)
    .waitFor();
  assert.equal(await page.locator('#priceRange').textContent(), '');
  assert.equal(await page.locator('#rangeResults').textContent(), '');
  assert.deepEqual(errors, []);
});
