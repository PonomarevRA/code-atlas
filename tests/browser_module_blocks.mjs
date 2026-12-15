/** Exercise lazy loading, source evidence and pagination through the real Atlas shell. */
import assert from 'node:assert/strict';

const {chromium} = await import(process.env.ATLAS_PLAYWRIGHT_MODULE);
const origin = process.env.ATLAS_BROWSER_ORIGIN;
assert.match(origin, /^http:\/\/127\.0\.0\.1:\d+$/);

/** Check each visible column and confirm the control font really scales with page text. */
async function checkWidth(page, size) {
  const widths = await page.evaluate(percent => {
    document.documentElement.style.fontSize = percent + '%';
    const overflowing = [];
    for (const node of document.querySelectorAll('#module-blocks, #module-blocks *, #module-blocks-open')) {
      if (node.clientWidth && node.scrollWidth > node.clientWidth + 1) overflowing.push(node.tagName);
    }
    const font = getComputedStyle(document.getElementById('module-blocks-close')).fontSize;
    return {overflowing, font:parseFloat(font)};
  }, size);
  assert.deepEqual(widths.overflowing, []);
  return widths.font;
}

const browser = await chromium.launch({headless:true, executablePath:process.env.ATLAS_TEST_CHROMIUM});
try {
  const page = await browser.newPage({viewport:{width:1366, height:900}, reducedMotion:'reduce'});
  page.setDefaultTimeout(10000);
  const errors = [], requests = [];
  page.on('pageerror', error => errors.push(error.message));
  page.on('request', request => {
    if (request.url().endsWith('/module-blocks')) requests.push(request.postDataJSON());
  });
  await page.goto(origin + '/?repo=legacy-fixture&view=system&scale=repositories&display=topology');
  const opener = page.locator('#module-blocks-open');
  const panel = page.locator('#module-blocks');
  await opener.waitFor();
  assert.equal(requests.length, 0);
  await opener.click();
  await panel.locator('.module-block').filter({has:page.locator('strong', {hasText:/^A$/})}).click();
  await panel.getByRole('button', {name:/^B ·/}).waitFor();
  assert.equal(requests.length, 2);
  await panel.getByText(/Импорты ·/).click();
  const site = panel.getByText('A/Handler.cs:3 → B/Repository.cs');
  await site.waitFor();
  await panel.getByRole('button', {name:/^B ·/}).click();
  const declaration = panel.getByText('B/Repository.cs:8', {exact:true});
  await declaration.waitFor();
  assert.equal(requests[2].blockId, 'B');
  await panel.getByRole('button', {name:'Все импорты блока'}).click();
  await site.waitFor();
  await panel.getByRole('button', {name:'← К блоку'}).click();
  await panel.getByRole('button', {name:/Все интерфейсы/}).click();
  await panel.getByRole('button', {name:'Далее'}).click();
  await panel.getByText('Helper20', {exact:true}).waitFor();
  await panel.getByRole('button', {name:'← К блоку'}).click();
  assert.equal(requests.length, 6);
  for (const width of [1366, 320]) {
    await page.setViewportSize({width, height:900});
    // Responsive drawers have independent desktop and mobile visibility preferences.
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    if (!await panel.isVisible()) {
      await opener.click();
      await panel.locator('.module-block').filter({has:page.locator('strong', {hasText:/^B$/})}).click();
      await declaration.waitFor();
    }
    await panel.getByRole('button', {name:/К списку/}).waitFor();
    const baseline = await checkWidth(page, 100);
    assert.equal(await checkWidth(page, 200), baseline * 2);
  }
  const before = requests.length;
  await panel.getByRole('button', {name:/К списку/}).press('Enter');
  await page.keyboard.press('Escape');
  await panel.waitFor({state:'hidden'});
  assert.equal(await page.evaluate(() => document.activeElement.id), 'module-blocks-open');
  assert.equal(requests.length, before);
  assert.deepEqual(errors, []);
  console.log(JSON.stringify({status:'PASS', requests:requests.length}));
} finally {
  await browser.close();
}
