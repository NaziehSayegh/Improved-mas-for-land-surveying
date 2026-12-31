// What "fits the phone" means, checked in the page: nothing sticks out sideways, and every button or
// field can be scrolled to, is not covered by anything, and is big enough for a finger.
const WIDTHS = [320, 360, 412, 750, 900];

async function layoutProblems(page) {
  await page.waitForTimeout(700); // page fade-in and entrance animations
  return page.evaluate(() => {
    const problems = [];
    const label = (e) => `${e.tagName.toLowerCase()} "${(e.getAttribute('aria-label') || e.textContent || e.title || e.placeholder || e.className).toString().trim().replace(/\s+/g, ' ').slice(0, 30)}"`;
    if (document.documentElement.scrollWidth > window.innerWidth + 1) problems.push(`page is ${document.documentElement.scrollWidth}px wide`);
    // Toasts and hidden helpers are not part of the layout
    const controls = [...document.querySelectorAll('button, a[href], input:not([type=hidden]):not([type=file]), select, textarea')]
      .filter((e) => e.checkVisibility({ opacityProperty: true, visibilityProperty: true }) && !e.disabled);
    for (const e of controls) {
      e.scrollIntoView({ block: 'center', inline: 'center' });
      const r = e.getBoundingClientRect();
      if (r.width === 0) continue;
      if (r.left < -1 || r.right > window.innerWidth + 1) { problems.push(`${label(e)} is off screen (${Math.round(r.left)}..${Math.round(r.right)})`); continue; }
      const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
      if (!hit || !(e === hit || e.contains(hit) || hit.closest('label')?.contains(e))) problems.push(`${label(e)} is covered or clipped`);
      const box = e.type === 'checkbox' || e.type === 'radio' ? (e.closest('label') || e).getBoundingClientRect() : r;
      if (window.innerWidth < 600 && e.tagName !== 'A' && box.height < 39.5) problems.push(`${label(e)} is only ${Math.round(box.height)}px tall`);
    }
    // Text cut off sideways inside a box that cannot scroll
    for (const e of document.querySelectorAll('h1, h2, h3, button, p, span')) {
      if (!e.checkVisibility()) continue;
      const r = e.getBoundingClientRect();
      if (r.width && r.right > window.innerWidth + 1 && !e.closest('.overflow-x-auto, .web-scroll-x, table')) problems.push(`${label(e)} text runs off screen`);
    }
    return [...new Set(problems)];
  });
}

module.exports = { WIDTHS, layoutProblems };
