// Opens each screen at each width and reports what does not fit. Used by web-e2e.cjs.
//   node scripts/web-layout-check.cjs [screen ...]
const { startServer } = require('./web-server.cjs');
const { WIDTHS, layoutProblems } = require('./web-layout.cjs');
const { checkDrawingScreens } = require('./web-drawing-screens.cjs');

let playwright;
try { playwright = require('playwright'); } catch { playwright = require('/usr/lib/node_modules/playwright'); }

const SIGNED_OUT = ['login', 'forgot-password'];
const SIGNED_IN = ['', 'data-files', 'work-mode', 'assistant', 'license', 'admin'];

async function checkScreens(browser, url, names, widths = WIDTHS) {
  const found = [];
  for (const width of widths) {
    const context = await browser.newContext({ viewport: { width, height: width < 600 ? 780 : 830 }, hasTouch: true });
    const page = await context.newPage();
    const look = async (name) => {
      for (const problem of await layoutProblems(page)) found.push(`${width}px /${name}: ${problem}`);
      if (process.env.SHOTS_DIR) await page.screenshot({ path: `${process.env.SHOTS_DIR}/${name || 'menu'}-${width}.png` });
    };
    await page.goto(url);
    await page.waitForSelector('input[type=password]');
    for (const name of SIGNED_OUT.filter((n) => names.includes(n))) {
      await page.goto(`${url}/#/${name}`);
      await page.waitForSelector('input');
      await look(name);
    }
    await page.goto(`${url}/#/login`);
    await page.fill('input[type=email]', 'owner@parceltools.test');
    await page.fill('input[type=password]', 'secret123');
    await page.click('button[type=submit]');
    await page.getByText('WORK MODE').first().waitFor();
    for (const name of SIGNED_IN.filter((n) => names.includes(n))) {
      await page.goto(`${url}/#/${name}`);
      await look(name);
    }
    if (names.includes('drawings')) found.push(...await checkDrawingScreens(page, url, width));
    await context.close();
  }
  return found;
}

module.exports = { checkScreens, ALL: [...SIGNED_OUT, ...SIGNED_IN, 'drawings'] };

if (require.main === module) {
  (async () => {
    const server = await startServer(5079);
    const browser = await playwright.chromium.launch();
    const names = process.argv.slice(2).map((n) => (n === 'menu' ? '' : n));
    const found = await checkScreens(browser, server.url, names.length ? names : module.exports.ALL);
    await browser.close();
    server.stop();
    console.log(found.length ? found.join('\n') : 'layout: everything fits');
    process.exit(found.length ? 1 : 0);
  })();
}
