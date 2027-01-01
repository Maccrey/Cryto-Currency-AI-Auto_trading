const assert = require('node:assert/strict');
const test = require('node:test');
const { chromium } = require('playwright-core');

test('KST results and a frozen challenger remain separate from the deployed forecasts', async (t) => {
  const browser = await chromium.launch({
    executablePath: process.env.CHROME_PATH || '/usr/bin/google-chrome',
  });
  t.after(() => browser.close());
  const page = await browser.newPage();
  const origin = 'http://127.0.0.1:8080';
  const errors = [];
  page.on('pageerror', (e) => errors.push(e.message));
  await page.route('**/*', async (route) => {
    const req = route.request(),
      url = new URL(req.url());
    if (url.origin !== origin || req.method() !== 'GET') return route.abort();
    const market = url.searchParams.get('market');
    const now = Math.floor(Date.now() / 1000);
    if (url.pathname === '/api/state') {
      const res = await route.fetch(),
        state = await res.json();
      state.report.competition = {
        status: 'collecting',
        candidate: now - 7200,
        feedback: 12,
        losses: 2,
        latest: {
          exact: 98,
          low: 9,
          high: 2,
          gap: 1,
          missed_up: 2,
          missed_down: 3,
          hourly: 4315,
          flow: 8,
          peers: [30, 32, 0],
        },
      };
      return route.fulfill({ json: state });
    }
    if (url.pathname !== '/api/quality') return route.continue();
    const days = Array.from({ length: 30 }, (_, i) => ({
      day: 1798729200 + i * 86400,
      price: 20,
      hits: i % 9,
      flat: i % 6,
      direction: i === 0 ? 0 : 10,
      correct: i % 8,
    }));
    return route.fulfill({
      json: {
        market,
        days,
        minimum: 144,
        trial: {
          paired: 18,
          level: 1005,
          up: 0.56,
          issued: now,
          regime: 1,
          candidates: [
            [1005, 0.38],
            [1004, 0.22],
          ],
        },
      },
    });
  });
  await page.goto(origin + '/dashboard?market=KRW-XRP');
  await page
    .locator('#qualityQuote')
    .getByText(/1,005원/)
    .waitFor();
  assert.match(await page.locator('#qualityTrial').innerText(), /18 \/ 144/);
  assert.match(await page.locator('#qualityContext').innerText(), /BTC·ETH/);
  await page.locator('#qualityQuote').click();
  assert.match(await page.locator('#qualityChoices').innerText(), /1,005원 · 38.00%/);
  const plot = page.locator('#qualityPlot');
  for (const width of [1440, 390, 320]) {
    await page.setViewportSize({ width, height: 860 });
    assert.equal(await plot.locator('.quality-dot').count(), 89);
    await plot.press('Home');
    assert.match(await plot.getAttribute('aria-valuetext'), /01\/01 .*4시간 채점 대기/);
    await plot.press('ArrowRight');
    assert.match(await page.locator('#qualityDetail').innerText(), /01\/02 .*1시간 5.00%/);
    await plot.press('End');
    assert.equal(await plot.getAttribute('aria-valuenow'), '30');
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  }
  assert.deepEqual(errors, []);
});
