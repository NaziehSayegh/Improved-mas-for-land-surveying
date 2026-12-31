// Real finger events (through Chrome DevTools) on the drawings.
const assert = require('assert/strict');

async function fingers(page) {
  const cdp = await page.context().newCDPSession(page);
  const send = (type, points) => cdp.send('Input.dispatchTouchEvent', { type, touchPoints: points.map(([x, y], id) => ({ x, y, id })) });
  return {
    async tap(x, y) { await send('touchStart', [[x, y]]); await send('touchEnd', []); await page.waitForTimeout(250); },
    async drag(from, to) {
      await send('touchStart', [from]);
      for (let i = 1; i <= 8; i++) await send('touchMove', [[from[0] + (to[0] - from[0]) * i / 8, from[1] + (to[1] - from[1]) * i / 8]]);
      await send('touchEnd', []); await page.waitForTimeout(250);
    },
    // Two fingers move apart around a centre; factor 2 doubles their distance
    async pinch([x, y], factor) {
      const at = (half) => [[x - half, y], [x + half, y]];
      await send('touchStart', at(40));
      for (let i = 1; i <= 10; i++) await send('touchMove', at(40 * (1 + (factor - 1) * i / 10)));
      await send('touchEnd', []); await page.waitForTimeout(250);
    },
  };
}

async function calculatorTouch(page, points) {
  await page.setInputFiles('#load-points', { name: 'touch.pnt', mimeType: 'text/plain', buffer: Buffer.from(points) });
  await page.getByRole('dialog', { name: 'Save Project As' }).getByRole('button', { name: 'Cancel' }).click();
  await page.waitForTimeout(800);
  const canvas = page.locator('canvas').first();
  const zoom = async () => Number((await page.getByText(/Zoom: [\d.]+x/).first().textContent()).match(/[\d.]+(?=x)/)[0]);
  const box = await canvas.boundingBox();
  const centre = [box.x + box.width / 2, box.y + box.height / 2];
  const hand = await fingers(page);

  const before = await zoom();
  await hand.pinch(centre, 2);
  assert.ok(await zoom() > before * 1.6, `pinch did not zoom: ${before} -> ${await zoom()}`);
  await page.getByText('ACTIVE CORNERS (0)', { exact: false }).first().waitFor();
  await hand.drag(centre, [centre[0] + 60, centre[1] + 40]);
  await page.getByText('ACTIVE CORNERS (0)', { exact: false }).first().waitFor();

  await page.getByTitle('Reset Fit View').click();
  await page.waitForTimeout(500);
  const z = await zoom();
  const corner = (dx, dy) => [centre[0] + dx * z, centre[1] + dy * z];
  // bottom-left, bottom-right, top-right, top-left, then the first again to close; a finger is a little off
  for (const [x, y] of [corner(-50, 25), corner(50, 25), corner(50, -25), corner(-50, -25), corner(-50, 25)]) await hand.tap(x + 12, y - 10);
  await page.getByText(/5[,]?000(\.0+)?\b/).first().waitFor();
}

module.exports = { fingers, calculatorTouch };
