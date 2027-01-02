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
        last_decision: {
          status: 'retained',
          at: now - 7200,
          paired: 150,
          incumbent: 'net-1h-v7 · 2027-01-01 21:55 KST',
          proposed: 'net-1h-v8 · 2027-01-01 22:15 KST',
          reasons: ['4시간 방향을 2건 덜 맞혔습니다.'],
          current: { price: 20, direction: 80, mae: 3, balanced: 0.6, net: 0.003, drawdown: 0.02 },
          challenger: { price: 26, direction: 78, mae: 2, balanced: 0.6, net: 0.003, drawdown: 0.01 },
        },
        trial: {
          paired: 18,
          version: 'net-1h-v8',
          up: 0.46,
          rises: 8,
          falls: 10,
          price: { count: 24, current: 3, challenger: 6 },
          direction: { count: 18, current: 10, challenger: 9 },
          level: 1005,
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
  assert.match(await page.locator('#qualityQuote').innerText(), /4시간 뒤 하락/);
  assert.match(await page.locator('#reviewCounts').innerText(), /상승 8건 · 하락 10건/);
  const cards = page.locator('.score-card');
  assert.match(await cards.first().innerText(), /3건 더 맞힘/);
  assert.match(await cards.last().innerText(), /1건 덜 맞힘/);
  assert.equal(await cards.first().locator('.challenger strong').innerText(), '25.00%');
  assert.equal(await cards.last().locator('.challenger strong').innerText(), '50.00%');
  assert.equal(
    await cards
      .first()
      .locator('.challenger i')
      .evaluate((el) => el.style.width),
    '25%',
  );
  assert.match(await page.locator('#decisionNames').innerText(), /22:15 KST/);
  assert.match(await page.locator('#decisionReasons').innerText(), /2건 덜/);
  await page.locator('#lastDecision summary').click();
  assert.match(await page.locator('#qualityScore').innerText(), /53.33% \(80건\) → 52.00% \(78건\)/);
  await page.locator('#trainingDetails summary').click();
  assert.match(await page.locator('#qualityContext').innerText(), /BTC·ETH/);
  await page.locator('#qualityQuote').click();
  assert.match(await page.locator('#qualityChoices').innerText(), /1,005원 · 38.00%/);
  const plot = page.locator('#qualityPlot');
  for (const width of [1440, 390, 320]) {
    await page.setViewportSize({ width, height: 860 });
    const comparison = page.locator('main > .comparison:last-child');
    assert.ok(await comparison.isVisible());
    const returns = await page.locator('main > .performance').boundingBox();
    assert.ok((await comparison.boundingBox()).y >= returns.y + returns.height);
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
