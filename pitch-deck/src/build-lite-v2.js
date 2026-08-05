/**
 * ForgeOS lean deck build.
 *
 *   node pitch-deck/src/build-lite.js
 *
 * Renders src/deck-lite-v2.html in headless Chrome and writes:
 *   build/ForgeOS-Deck-Lite-v2.pdf       1920 × 1080 print-quality PDF
 *   build/preview-lite-v2/slide-NN.png   one 1920 × 1080 PNG per slide, for review
 *
 * Requires puppeteer-core and a local Chrome. Set CHROME_PATH to override.
 */

const fs = require('fs');
const path = require('path');

const SRC = path.join(__dirname, 'deck-lite-v2.html');
const BUILD = path.join(path.dirname(__dirname), 'build');
const PREVIEW = path.join(BUILD, 'preview-lite-v2');

const CHROME =
  process.env.CHROME_PATH ||
  '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome';

const W = 1920;
const H = 1080;

(async () => {
  const puppeteer = (await import('puppeteer-core')).default;

  fs.mkdirSync(PREVIEW, { recursive: true });

  const browser = await puppeteer.launch({
    executablePath: CHROME,
    headless: 'new',
    args: ['--no-sandbox', '--font-render-hinting=none', '--force-color-profile=srgb'],
  });

  const page = await browser.newPage();
  await page.setViewport({ width: W, height: H, deviceScaleFactor: 2 });
  await page.goto('file://' + SRC, { waitUntil: 'networkidle0', timeout: 120000 });

  await page.evaluateHandle('document.fonts.ready');
  await new Promise((r) => setTimeout(r, 1500));

  const audit = await page.evaluate(() => {
    return [...document.querySelectorAll('.slide')].map((s, i) => {
      const overflowY = s.scrollHeight - s.clientHeight;
      const overflowX = s.scrollWidth - s.clientWidth;
      const box = s.getBoundingClientRect();
      let worst = null;
      for (const el of s.querySelectorAll('*')) {
        if (el.closest('.footer')) continue;
        const r = el.getBoundingClientRect();
        if (r.width === 0 || r.height === 0) continue;
        const below = r.bottom - (box.bottom - 76);
        const right = r.right - (box.right - 24);
        if (below > 1 || right > 1) {
          const amount = Math.max(below, right);
          if (!worst || amount > worst.amount) {
            worst = {
              amount: Math.round(amount),
              tag: el.tagName.toLowerCase(),
              cls: (el.className || '').toString().slice(0, 48),
              text: (el.textContent || '').trim().slice(0, 48),
            };
          }
        }
      }
      return { index: i + 1, id: s.id, overflowY, overflowX, worst };
    });
  });

  const problems = audit.filter((a) => a.overflowY > 1 || a.overflowX > 1 || a.worst);
  if (problems.length) {
    console.log('\nLAYOUT WARNINGS');
    for (const p of problems) {
      console.log(
        `  slide ${String(p.index).padStart(2)} (${p.id}) ` +
          `overflowY=${p.overflowY} overflowX=${p.overflowX}` +
          (p.worst ? `  worst: +${p.worst.amount}px  <${p.worst.tag}.${p.worst.cls}> "${p.worst.text}"` : '')
      );
    }
  } else {
    console.log('\nLayout audit: all slides fit.');
  }
  fs.writeFileSync(path.join(BUILD, 'layout-audit-lite-v2.json'), JSON.stringify(audit, null, 2));

  const handles = await page.$$('.slide');
  for (let i = 0; i < handles.length; i++) {
    const file = path.join(PREVIEW, `slide-${String(i + 1).padStart(2, '0')}.png`);
    await handles[i].screenshot({ path: file });
  }
  console.log(`Rendered ${handles.length} slide previews to ${PREVIEW}`);

  const pdfPath = path.join(BUILD, 'ForgeOS-Deck-Lite-v2.pdf');
  await page.pdf({
    path: pdfPath,
    width: `${W}px`,
    height: `${H}px`,
    printBackground: true,
    preferCSSPageSize: true,
    margin: { top: 0, right: 0, bottom: 0, left: 0 },
  });
  const kb = (fs.statSync(pdfPath).size / 1024).toFixed(0);
  console.log(`Wrote ${pdfPath} (${kb} KB)`);

  await browser.close();
})();
