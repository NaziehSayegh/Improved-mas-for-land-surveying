// Walks the rest of the app's features at phone widths and reports pass/fail: node scripts/web-walk.cjs
const { startServer } = require('./web-server.cjs');
const { layoutProblems } = require('./web-layout.cjs');
let playwright;
try { playwright = require('playwright'); } catch { playwright = require('/usr/lib/node_modules/playwright'); }

const POINTS = '1,0,0\n2,100,0\n3,100,50\n4,0,50\n5,0,80\n6,100,80\n';

async function walk(browser, url, width) {
  const context = await browser.newContext({ viewport: { width, height: 800 }, hasTouch: true, acceptDownloads: true });
  const page = await context.newPage();
  page.setDefaultTimeout(8000);
  const errors = [];
  page.on('pageerror', (e) => errors.push(e.message));
  const results = [];
  const settle = () => page.waitForTimeout(3500);
  const step = async (name, fn) => {
    try {
      await fn();
      await settle();
      // Measure before the fit check, which scrolls things around itself
      const wide = await page.evaluate(() => { const m = document.querySelector('.pt-calc'); if (!m) return ''; const extra = m.scrollWidth - m.clientWidth;
        return extra > 1 ? `calculator is ${extra}px too wide: ${[...m.querySelectorAll('*')].filter((c) => c.getBoundingClientRect().right > m.getBoundingClientRect().right + 2 && !c.closest('.pt-tabs') && !c.querySelector('*')).slice(0, 4).map((c) => c.tagName + '.' + String(c.className).slice(0, 50)).join(' , ')}` : ''; });
      const problems = await layoutProblems(page);
      if (wide) problems.unshift(wide);
      if (process.env.SHOTS_DIR) await page.screenshot({ path: `${process.env.SHOTS_DIR}/walk-${name.replace(/\W+/g, '-')}-${width}.png` });
      results.push([name, problems.length ? `FITS? ${problems.slice(0, 3).join(' | ')}` : 'pass']);
    } catch (e) {
      results.push([name, `FAIL ${e.message.split('\n').slice(0, 3).join(' ')}`]);
      if (process.env.SHOTS_DIR) await page.screenshot({ path: `${process.env.SHOTS_DIR}/walk-fail-${name.replace(/\W+/g, '-')}-${width}.png` }).catch(() => {});
    }
  };
  const tab = (re) => page.getByRole('button', { name: re }).click();
  const addCorners = async (ids) => {
    for (const id of ids) {
      await page.fill('#point-id-input', id);
      await page.press('#point-id-input', 'Enter');
    }
  };
  const answer = async (name) => page.getByRole('button', { name, exact: true }).last().click();
  const saveParcel = async (number, ids) => {
    await page.getByPlaceholder('e.g. 102/B').fill(number);
    await addCorners([...ids, ids[0]]);
    await answer('Cancel'); // no curves
    await page.getByText('Would you like to save this parcel now?').waitFor();
    await answer('Confirm');
  };

  await page.goto(url);
  await page.fill('input[type=email]', 'owner@parceltools.test');
  await page.fill('input[type=password]', 'secret123');
  await page.click('button[type=submit]');
  await page.getByText('WORK MODE').first().waitFor();
  await page.goto(`${url}/#/parcel-calculator`);
  await page.setInputFiles('#load-points', { name: `w${width}.pnt`, mimeType: 'text/plain', buffer: Buffer.from(POINTS) });
  const save = page.getByRole('dialog', { name: 'Save Project As' });
  await save.getByLabel('File name').fill(`walk${width}.prcl`);
  await save.getByRole('button', { name: 'Save', exact: true }).click();
  await save.waitFor({ state: 'detached' });
  await settle();

  await step('save two parcels', async () => {
    await saveParcel('1', ['1', '2', '3', '4']);
    await settle();
    await saveParcel('2', ['4', '3', '6', '5']);
    await page.getByText('Saved Parcels (2)').first().waitFor();
  });
  await step('saved parcels list', async () => {
    await tab(/Saved Parcels \(2\)/);
    await page.getByTitle('Load into editor').first().waitFor();
  });
  await step('single PDF export', async () => {
    await page.getByTitle('Export this single parcel as PDF').first().click();
    const [pdf] = await Promise.all([page.waitForEvent('download'), page.getByRole('button', { name: /Export.*PDF|^(Export|Confirm|OK|Skip)/ }).last().click()]);
    if (!pdf.suggestedFilename().endsWith('.pdf')) throw new Error(pdf.suggestedFilename());
  });
  await step('edit a saved parcel with undo and redo', async () => {
    await page.getByTitle('Load into editor').first().click();
    await page.getByText(/Editing saved Parcel/).waitFor();
    await tab(/Visual Map/);
    await page.getByRole('button', { name: /Clear Active/ }).scrollIntoViewIfNeeded().catch(() => {});
    await addCorners(['5']);
    const undo = page.getByTitle('Undo (Ctrl+Z)').first();
    await undo.click();
    await page.getByTitle('Redo (Ctrl+Y)').first().click();
    await undo.click();
    await page.getByTitle('Stop editing without saving (Esc)').first().click();
  });
  await step('add a curve', async () => {
    await page.getByPlaceholder('e.g. 102/B').fill('3');
    await addCorners(['1', '2', '3', '4']);
    await page.getByPlaceholder('e.g. 1', { exact: true }).fill('1');
    await page.getByPlaceholder('e.g. 2', { exact: true }).fill('2');
    await page.getByPlaceholder('0.00').last().fill('5');
    await page.getByRole('button', { name: '+ Add Curve' }).click();
    await page.getByRole('button', { name: 'Delete', exact: true }).first().waitFor();
    await page.getByRole('button', { name: /Clear Active/ }).click();
    await answer('Confirm');
  });
  await step('all versions list', async () => {
    await tab(/All Versions \(/);
    await page.getByTitle('Load into editor').first().waitFor();
  });
  await step('error calculations', async () => {
    await tab(/Error Calculations/);
    await page.getByRole('button', { name: 'All', exact: true }).click();
    await page.locator('input[type=number]:visible').last().fill('8000');
    await page.getByRole('button', { name: 'Calculate Adjustment' }).click();
    await page.getByText('Adjustment Results').waitFor();
  });
  await step('export all parcels to PDF', async () => {
    await tab(/Saved Parcels \(/);
    await page.getByRole('button', { name: /Export All \(\d+\) to 1 File/ }).click();
    const [pdf] = await Promise.all([page.waitForEvent('download'), page.getByRole('button', { name: /📄 Export|^(Export|Confirm|OK|Skip)/ }).last().click()]);
    if (!pdf.suggestedFilename().endsWith('.pdf')) throw new Error(pdf.suggestedFilename());
  });
  await step('data files add a point', async () => {
    await page.goto(`${url}/#/data-files`);
    await page.getByPlaceholder('e.g. 26').fill('26');
    await page.getByPlaceholder('0.00').first().fill('10');
    await page.getByPlaceholder('0.00').last().fill('10');
    await page.getByRole('button', { name: 'Add point' }).click();
    await page.getByText('26', { exact: true }).first().waitFor();
  });
  await step('assistant answers', async () => {
    await page.goto(`${url}/#/assistant`);
    const box = page.locator('textarea, input[type=text]').last();
    await box.fill('how do I add a curve?');
    await box.press('Enter');
    await page.waitForTimeout(2000);
  });
  await step('admin panel', async () => {
    await page.goto(`${url}/#/admin`);
    await page.getByText(/owner@parceltools\.test/).first().click();
  });
  await step('work mode', async () => { await page.goto(`${url}/#/work-mode`); });
  results.push(['no script errors', errors.length ? `FAIL ${errors.slice(0, 3).join(' | ')}` : 'pass']);
  await context.close();
  return results;
}

(async () => {
  const server = await startServer(8124);
  const browser = await playwright.chromium.launch();
  try {
    for (const width of (process.env.WIDTHS || '360,750').split(',').map(Number)) {
      for (const [name, result] of await walk(browser, server.url, width)) console.log(`${width}px ${name}: ${result}`);
    }
  } finally {
    await browser.close();
    server.stop();
  }
})();
