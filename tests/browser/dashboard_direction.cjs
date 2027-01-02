// The direction chart uses independent tabs and time ranges. Only GETs to the local dashboard.
const assert = require('node:assert/strict');
const test = require('node:test');
const { chromium } = require('playwright-core');

test('Direction timeline, independent replay, flat result, touch and keyboard navigation', async (t) => {
  const browser = await chromium.launch({
    executablePath: process.env.CHROME_PATH || '/usr/bin/google-chrome',
  });
  t.after(() => browser.close());
  const page = await browser.newPage();
  const origin = 'http://127.0.0.1:8080';
  const errors = [];
  const now = Math.floor(Date.now() / 1000);
  let pending = 1;
  page.on('pageerror', (error) => errors.push(error.message));
  await page.route('**/*', async (route) => {
    const request = route.request(),
      url = new URL(request.url());
    if (request.method() !== 'GET' || url.origin !== origin) return route.abort();
    if (url.pathname !== '/api/directions') return route.continue();
    const source = url.searchParams.get('source');
    const live = source === 'live';
    const xrp = url.searchParams.get('market') === 'KRW-XRP';
    const sample = (index, side, status, actual) => {
      const issued = now - index * 300;
      return {
        issued,
        due: issued + 14400,
        base: 1000,
        side,
        status,
        actual,
        samples: actual == null ? 0 : 99,
      };
    };
    const points = live
      ? [
          sample(52, 'down', 'hit', 999.1),
          sample(51, 'up', 'miss', 998.97),
          sample(50, 'down', 'flat', 1000),
          ...Array.from({ length: pending }, (_, i) => sample(3 - i, xrp ? 'up' : 'down', 'pending', null)),
        ]
      : Array.from({ length: 160 }, (_, i) => sample(210 - i, 'down', 'hit', 999.32));
    return route.fulfill({
      json: {
        source,
        scored: live ? 3 : 160,
        hit: live ? 1 : 160,
        miss: +live,
        flat: +live,
        pending: live ? pending : 0,
        missing: 0,
        points,
      },
    });
  });
  await page.goto(origin + '/dashboard?market=KRW-XRP');
  const plot = page.locator('#directionPlot');
  const latest = page.locator('#dirLatest');
  const assertLatest = async (count) => {
    assert.equal(await plot.getAttribute('aria-valuenow'), String(count));
    assert.equal(await plot.getAttribute('aria-valuemax'), String(count));
    assert.ok(await page.locator('#dirNext').isDisabled());
    assert.ok(await latest.isDisabled());
    const [marker, rightmost] = await plot.evaluate((el) => [
      el.querySelector('circle:not(.direction-dot)').getAttribute('cx'),
      el.querySelector('.direction-dot:last-of-type').getAttribute('cx'),
    ]);
    assert.equal(marker, rightmost);
  };
  await page.locator('#directionNow').getByText('▲ UP').waitFor();
  await assertLatest(4);
  assert.equal(await page.locator('#directionRate').innerText(), '33.33%');
  assert.match(await page.locator('#directionLatest').innerText(), /보합/);
  for (const key of ['pending', 'hit', 'miss', 'flat'])
    assert.equal(await plot.locator('.direction-dot.' + key).count(), 1);
  await plot.press('Home');
  assert.match(await plot.getAttribute('aria-valuetext'), /5분 평균 999.10원.*실제 DOWN.*정답/);
  await plot.press('ArrowRight');
  assert.match(await page.locator('#directionDetail').innerText(), /실제 DOWN.*오답/);
  await plot.press('End');
  assert.match(await page.locator('#directionDetail').innerText(), /UP.*대기/);
  await page.locator('#directionSource [data-value="replay"]').click();
  await page.locator('#directionRate').getByText('100.00%').waitFor();
  assert.equal(await page.locator('#priceSource [aria-pressed="true"]').getAttribute('data-value'), 'live');
  for (const width of [1440, 390, 320]) {
    await page.setViewportSize({ width, height: 800 });
    await assertLatest(160);
    await page.locator('#dirBack').click();
    assert.ok(Number(await plot.getAttribute('aria-valuenow')) < 160);
    await page.locator('#dirNext').click();
    await assertLatest(160);
    await plot.locator('.direction-dot').first().click();
    assert.match(await plot.getAttribute('aria-valuetext'), /DOWN.*999.32원/);
    await plot.press('Home');
    await latest.click();
    await assertLatest(160);
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  }
  await page.locator('#dirBack').click();
  await page.locator('#directionSource [data-value="live"]').click();
  await page.locator('#directionNow').getByText('▲ UP').waitFor();
  await assertLatest(4);
  // A new forecast advances the default selection but leaves an inspected point in place.
  pending++;
  await page.evaluate(() => directionView.refresh());
  await assertLatest(5);
  await plot.press('ArrowLeft');
  const inspected = await plot.getAttribute('aria-valuetext');
  pending++;
  await page.evaluate(() => directionView.refresh());
  assert.equal(await plot.getAttribute('aria-valuemax'), '6');
  assert.equal(await plot.getAttribute('aria-valuetext'), inspected);
  await page.locator('#refresh').click();
  await assertLatest(6);
  const other = page.locator('#pairTabs a:not([aria-current])').first();
  if (await other.count()) {
    await plot.press('Home');
    await other.click();
    await page.locator('#directionNow').getByText('▼ DOWN').waitFor();
    await assertLatest(6);
  }
  assert.deepEqual(errors, []);
});
