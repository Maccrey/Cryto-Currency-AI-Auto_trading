// Read-only smoke test against a running AI dashboard. Requires Chrome and playwright-core.
// Run with node --test tests/browser/dashboard_fullscreen.cjs
const assert = require('node:assert/strict');
const test = require('node:test');
const { chromium } = require('playwright-core');

const origin = 'http://127.0.0.1:8080';
test('Dashboard fullscreen and settings controls', async (t) => {
  const browser = await chromium.launch({
    executablePath: process.env.CHROME_PATH || '/usr/bin/google-chrome',
  });
  t.after(() => browser.close());
  const errors = [];
  for (const width of [1440, 390, 320]) {
    const mobile = width < 500;
    const page = await browser.newPage({
      viewport: { width, height: 900 },
      isMobile: mobile,
      hasTouch: mobile,
    });
    page.on('pageerror', (err) => errors.push(err.message));
    await page.route('**/*', (route) => {
      const req = route.request();
      return req.method() === 'GET' && new URL(req.url()).origin === origin
        ? route.continue()
        : route.abort();
    });
    // Exercise the in-tab fallback on the narrowest screen.
    if (width === 320)
      await page.addInitScript(() => {
        Element.prototype.requestFullscreen = undefined;
        Element.prototype.webkitRequestFullscreen = undefined;
      });
    await page.goto(origin + '/dashboard');
    const selected = page.locator('#pairTabs a[aria-current="page"]');
    await selected.waitFor();
    const settings = page.getByRole('link', { name: '거래 설정' });
    const button = page.locator('#fullscreen');
    const toggle = () => (mobile ? button.tap() : button.click());
    for (const active of [false, true]) {
      if (active) await toggle();
      await page.waitForSelector('#fullscreen[aria-pressed="' + active + '"]');
      assert.equal(await page.evaluate(() => !!document.fullscreenElement), active && width !== 320);
      assert.equal(await button.getAttribute('aria-label'), active ? '전체화면 종료' : '전체화면');
      assert.equal(await settings.innerText(), '설정');
      assert.equal((await settings.locator('svg').boundingBox()).width, 19);
      const box = await settings.boundingBox();
      assert.deepEqual([box.width, box.height], [80, 40]);
      assert.ok(box.x + box.width <= width);
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    }
    const other = page.locator('#pairTabs a:not([aria-current])').first();
    if (await other.count()) {
      const market = await other.getAttribute('data-market');
      await other.click();
      await page.waitForSelector('#pairTabs a[aria-current][data-market="' + market + '"]');
      assert.equal(await settings.getAttribute('href'), '/settings?market=' + market);
      assert.equal(await button.getAttribute('aria-pressed'), 'true');
      assert.equal(await page.evaluate(() => !!document.fullscreenElement), width !== 320);
    }
    if (width === 320) await page.keyboard.press('Escape');
    else if (mobile) await toggle();
    else await page.evaluate(() => document.exitFullscreen());
    await page.waitForSelector('#fullscreen[aria-pressed="false"]');
    assert.equal(await page.evaluate(() => document.documentElement.classList.contains('expanded')), false);
    await page.close();
  }
  assert.deepEqual(errors, []);
});
