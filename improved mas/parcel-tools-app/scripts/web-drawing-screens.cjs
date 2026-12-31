// The three drawing screens, with real data in them, at one phone width.
const path = require('path');
const assert = require('assert/strict');
const { layoutProblems } = require('./web-layout.cjs');
const { fingers } = require('./web-touch.cjs');

const POINTS = '1,0,0\n2,100,0\n3,100,50\n4,0,50\n';
const DXF = path.join(__dirname, 'web-e2e-fixture.dxf');

async function checkDrawingScreens(page, url, width) {
  const found = [];
  // "Saved" messages sit over the toolbar for a few seconds; judge the layout without them
  const toastsGone = () => page.waitForFunction(() => !/saved!|✅|📁 Please/.test(
    [...document.body.children].filter((e) => !e.classList.contains('web-overlay') && e.id !== 'root').map((e) => e.textContent).join(' ')
    + [...document.querySelectorAll('#root .fixed')].map((e) => e.textContent).join(' ')), null, { timeout: 8000 }).catch(() => null);
  const look = async (name) => {
    await toastsGone();
    for (const problem of await layoutProblems(page)) found.push(`${width}px ${name}: ${problem}`);
    if (process.env.SHOTS_DIR) await page.screenshot({ path: `${process.env.SHOTS_DIR}/${name}-${width}.png` });
  };

  await page.goto(`${url}/#/parcel-calculator`);
  await page.setInputFiles('#load-points', { name: `p${width}.pnt`, mimeType: 'text/plain', buffer: Buffer.from(POINTS) });
  const save = page.getByRole('dialog', { name: 'Save Project As' });
  await save.waitFor({ timeout: 8000 }).catch(async (e) => { await page.screenshot({ path: `${process.env.SHOTS_DIR}/fail.png` }); console.log('FAILED AT', width, page.url()); throw e; });
  await save.getByLabel('File name').fill(`job${width}.prcl`);
  await look('save-dialog');
  await save.getByRole('button', { name: 'Save', exact: true }).click();
  await save.waitFor({ state: 'detached' });
  await page.waitForTimeout(2500); // let the "saved" messages leave

  for (const id of ['1', '2', '3']) {
    await page.fill('#point-id-input', id);
    await page.press('#point-id-input', 'Enter');
  }
  await look('calculator');

  // Folding or unfolding the phone must not lose the work in progress
  const before = await page.getByText(/ACTIVE CORNERS \(\d+\)/i).first().textContent();
  for (const next of [750, width]) await page.setViewportSize({ width: next, height: 800 });
  assert.equal(await page.getByText(/ACTIVE CORNERS \(\d+\)/i).first().textContent(), before);

  for (const tab of [/Saved Parcels \(/, /All Versions \(/, /Error Calculations/, /User Guide/]) {
    await page.getByRole('button', { name: tab }).click();
    await look(`calculator-tab-${String(tab).replace(/\W+/g, '')}`);
  }

  await page.goto(`${url}/#/plotting`);
  await page.locator('canvas').first().waitFor();
  await look('plotting');

  await page.goto(`${url}/#/dxf-import`);
  await page.getByRole('button', { name: /OPEN DWG/ }).click();
  const picker = page.getByRole('dialog', { name: 'Open AutoCAD File' });
  const [chooser] = await Promise.all([page.waitForEvent('filechooser'), picker.getByRole('button', { name: 'Upload from phone' }).click()]);
  await chooser.setFiles(DXF);
  await picker.waitFor({ state: 'detached' });
  await page.waitForTimeout(2500);
  await look('cad');

  // Tap inside the parcel to select it, then pinch
  const canvas = page.locator('canvas').first();
  const box = await canvas.boundingBox();
  const hand = await fingers(page);
  await hand.tap(box.x + box.width * 0.38, box.y + box.height * 0.45);
  await page.getByText('Live Computed Parcel Area').waitFor();
  await look('cad-selected');
  await page.getByRole('button', { name: /CREATE PARCEL/ }).click();
  await page.getByText(/Review/).first().waitFor();
  await look('cad-review');
  await page.getByRole('button', { name: /ESC to Cancel/ }).click();
  for (const panel of [/^\s*LAYERS/, /^\s*PARCELS/]) {
    const button = page.getByRole('button', { name: panel }).first();
    await button.click();
    await look(`cad-panel-${String(panel).replace(/\W+/g, '')}`);
    await button.click();
  }
  return found;
}

module.exports = { checkDrawingScreens };
