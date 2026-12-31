// End-to-end check of the website in a real browser: npm run test:web
const assert = require('assert/strict');
const fs = require('fs');
const path = require('path');
const { startServer } = require('./web-server.cjs');
const { calculatorTouch } = require('./web-touch.cjs');
const { checkScreens, ALL } = require('./web-layout-check.cjs');

let playwright;
try { playwright = require('playwright'); } catch { playwright = require('/usr/lib/node_modules/playwright'); }

const POINTS = '1,0,0\n2,100,0\n3,100,50\n4,0,50\n';
const SHOTS = process.env.SHOTS_DIR;

async function signIn(page, url) {
  await page.goto(url);
  await page.fill('input[type=email]', 'owner@parceltools.test');
  await page.fill('input[type=password]', 'secret123');
  await page.click('button[type=submit]');
  await page.getByText('WORK MODE').first().waitFor();
}

async function functionalFlow(browser, url) {
  const context = await browser.newContext({ viewport: { width: 1280, height: 800 }, acceptDownloads: true });
  const page = await context.newPage();
  const errors = [];
  page.on('pageerror', (e) => errors.push(e.message));
  await signIn(page, url);

  await page.goto(`${url}/#/parcel-calculator`);
  await page.setInputFiles('#load-points', { name: 'site.pnt', mimeType: 'text/plain', buffer: Buffer.from(POINTS) });
  // Loading points into a new project asks where to save it, as on the desktop
  const dialog = page.getByRole('dialog', { name: 'Save Project As' });
  await dialog.getByLabel('File name').fill('field-job.prcl');
  await dialog.getByRole('button', { name: 'Save', exact: true }).click();
  await dialog.waitFor({ state: 'detached' });
  if (SHOTS) await page.screenshot({ path: `${SHOTS}/after-save.png` });

  await page.getByPlaceholder('e.g. 102/B').fill('7');
  for (const id of ['1', '2', '3', '4', '1']) {
    await page.fill('#point-id-input', id);
    await page.press('#point-id-input', 'Enter');
  }
  await page.getByText(/5[,]?000(\.0+)?\b/).first().waitFor();
  // Closing the boundary asks about curves, as on the desktop
  await page.getByRole('button', { name: 'Cancel', exact: true }).click();
  await page.getByText('Would you like to save this parcel now?').waitFor();
  await page.getByRole('button', { name: 'Confirm', exact: true }).click();
  await page.getByText('Saved Parcels (1)').first().waitFor();
  await page.waitForTimeout(3000); // the app saves the project by itself after a change

  // PDF export arrives as a download
  const [pdf] = await Promise.all([page.waitForEvent('download'), (async () => {
    await page.getByRole('button', { name: 'Export PDF' }).first().click();
    const go = page.locator('#export-confirm, #heading-confirm').or(page.getByRole('button', { name: /^(Export|Confirm|OK|Skip)/ }));
    await go.last().click({ timeout: 5000 }).catch(() => {});
  })()]);
  assert.match(pdf.suggestedFilename(), /\.pdf$/);

  // A fresh visit opens the saved project from the server
  await page.reload();
  await page.goto(`${url}/#/`);
  await page.getByRole('button', { name: /My files/ }).click();
  const files = page.getByRole('dialog', { name: 'My files' });
  await files.getByText('field-job.prcl').waitFor();
  await files.getByText('site.pnt').waitFor();
  const [project] = await Promise.all([page.waitForEvent('download'), files.locator('.web-row', { hasText: 'field-job.prcl' }).getByRole('button', { name: '⬇' }).click()]);
  assert.equal(project.suggestedFilename(), 'field-job.prcl');
  const saved = JSON.parse(fs.readFileSync(await project.path(), 'utf-8'));
  assert.equal(Object.keys(saved.loadedPoints).length, 4);
  assert.equal(saved.savedParcels.length, 1);
  assert.equal(saved.savedParcels[0].area, 5000);
  await files.getByRole('button', { name: 'Close' }).click();

  assert.deepEqual(errors, []);
  await context.close();
}

async function touchFlow(browser, url) {
  const context = await browser.newContext({ viewport: { width: 1000, height: 800 }, hasTouch: true });
  const page = await context.newPage();
  const errors = [];
  page.on('pageerror', (e) => errors.push(e.message));
  await signIn(page, url);
  await page.goto(`${url}/#/parcel-calculator`);
  await calculatorTouch(page, POINTS);
  assert.deepEqual(errors, []);
  await context.close();
}

(async () => {
  const server = await startServer();
  const browser = await playwright.chromium.launch();
  try {
    await functionalFlow(browser, server.url);
    await touchFlow(browser, server.url);
    assert.deepEqual(await checkScreens(browser, server.url, ALL), []);
    console.log('web e2e: passed');
  } finally {
    await browser.close();
    server.stop();
  }
})().catch((error) => { console.error(error); process.exit(1); });
