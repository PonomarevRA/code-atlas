import assert from 'node:assert/strict';
import { mkdir, writeFile } from 'node:fs/promises';
import { join } from 'node:path';

const base = process.env.ATLAS_BROWSER_ORIGIN;
assert.match(base, /^http:\/\/127\.0\.0\.1:\d+$/);
const { chromium } = await import(process.env.ATLAS_PLAYWRIGHT_MODULE);
const browser = await chromium.launch({
  executablePath: process.env.ATLAS_TEST_CHROMIUM,
  args: ['--no-sandbox'],
});
const artifacts = process.env.ATLAS_BROWSER_ARTIFACTS;
const itemId = 'workspace-fixture';
const workspaceId = itemId + '.review';
const mapUrl = base + '/?repo=legacy-fixture';
const extensionUrl = mapUrl + '&workspace=' + workspaceId;
const nav = '[data-workspace-entry="' + workspaceId + '"]';
const output = '#workspace-fixture-output';
const errors = [];

/** Switching the activated test revision uses the real pinned asset routes. */
async function setEnabled(request, enabled) {
  const catalogResponse = await request.get('/api/mods');
  assert.ok(catalogResponse.ok(), await catalogResponse.text());
  const item = (await catalogResponse.json()).mods.find(candidate => candidate.id === itemId);
  assert.ok(item);
  const activation = await request.post('/api/mods/' + itemId + '/activation', {
    data: { enabled, fingerprint: item.fingerprint },
    headers: { Origin: base },
  });
  assert.ok(activation.ok(), await activation.text());
}

/** Capture element bounds where the real extension and the host rail meet. */
async function geometry(page) {
  return page.evaluate(selector => {
    const surface = document.querySelector('#extension-workspace');
    const panel = surface.getBoundingClientRect();
    const button = document.querySelector(selector).getBoundingClientRect();
    return {
      width: window.innerWidth, columnWidth: Math.round(panel.width),
      stableLeftRail: button.right <= panel.left + 1,
      noPageOverflow: document.documentElement.scrollWidth <= document.documentElement.clientWidth,
      noSurfaceOverflow: surface.scrollWidth <= surface.clientWidth + 1,
      targetHeight: Math.round(button.height),
      background: getComputedStyle(surface).backgroundColor,
    };
  }, nav);
}

try {
  const context = await browser.newContext({ baseURL: base, viewport: { width: 1280, height: 850 } });
  const page = await context.newPage();
  page.setDefaultTimeout(8000);
  page.on('pageerror', error => errors.push(error.message));
  const failed = [];
  page.on('request', request => {
    if (request.url().includes('/assets/') && request.url().includes('/mods/' + itemId + '/')) failed.push(request.url());
  });
  await page.goto(extensionUrl);
  await page.waitForFunction(() => !new URL(location.href).searchParams.has('workspace'));
  assert.equal(await page.locator(nav).count(), 0);
  assert.equal(failed.length, 0, 'disabled mods never load their executable assets');

  await setEnabled(page.request, true);
  await page.goto(mapUrl);
  const button = page.locator(nav);
  assert.equal(await button.getAttribute('aria-label'), 'Обзор расширения');
  await page.waitForFunction(() => history.state?.route?.repo === 'legacy-fixture');
  await page.evaluate(() => { window.workspaceFixtureGraph = document.querySelector('#graph'); });
  const surface = page.locator('#extension-workspace');
  await page.locator('#activity-map').focus();
  await page.keyboard.press('ArrowDown');
  assert.equal(await button.evaluate(node => node === document.activeElement), true);
  await page.keyboard.press('Enter');
  await surface.waitFor();
  assert.equal(await page.locator(output).textContent(), 'legacy-fixture');
  assert.equal(await button.getAttribute('aria-current'), 'page');
  assert.equal(await page.locator('#panel-left-toggle').getAttribute('aria-expanded'), 'false');
  assert.equal(await page.evaluate(() => document.activeElement.id), 'extension-workspace-title');
  assert.equal(new URL(page.url()).searchParams.get('workspace'), workspaceId);
  assert.equal(new URL(page.url()).searchParams.get('repo'), 'legacy-fixture');

  await page.getByRole('button', { name: 'Область с ошибкой' }).click();
  assert.equal(await page.locator(output).textContent(), 'legacy-fixture');
  assert.equal(await page.evaluate(() => window.workspaceFixture.failed.aborted), true);
  assert.match(await page.locator('#status').textContent(), /Fixture mount failed/);
  assert.equal(new URL(page.url()).searchParams.get('workspace'), workspaceId);

  await page.goBack();
  await surface.waitFor({ state: 'hidden' });
  await page.waitForFunction(() => !document.querySelector('#map-history-forward').disabled);
  assert.equal(await page.evaluate(() => window.workspaceFixtureGraph === document.querySelector('#graph')), true);
  assert.equal(await page.evaluate(() => window.workspaceFixture.releases), 1);
  assert.equal(await page.evaluate(() => window.workspaceFixture.aborted), 1);
  await page.goForward();
  await surface.waitFor();
  assert.equal(await page.locator(output).textContent(), 'legacy-fixture');
  await page.reload();
  await surface.waitFor();
  assert.equal(new URL(page.url()).searchParams.get('workspace'), workspaceId);
  assert.equal(await page.locator(output).textContent(), 'legacy-fixture');

  const layouts = [];
  for (const theme of ['light', 'dark']) {
    await page.setViewportSize({ width: 1280, height: 850 });
    const menu = page.locator('.atlas-menu > summary').first();
    await menu.click();
    const select = page.getByRole('combobox', { name: 'Цветовая схема' });
    await select.selectOption(theme);
    assert.equal(await page.locator('html').getAttribute('data-color-scheme'), theme);
    await select.press('Escape');
    for (const [width, percent] of [[1280,100], [1280,200], [320,100], [320,200]]) {
      await page.setViewportSize({ width, height: 850 });
      await page.evaluate(text => { document.documentElement.style.fontSize = text + '%'; }, percent);
      const info = await geometry(page);
      assert.equal(info.stableLeftRail, true);
      assert.equal(info.noPageOverflow, true);
      assert.equal(info.noSurfaceOverflow, true);
      assert.ok(info.columnWidth > 200);
      assert.ok(info.targetHeight >= 44);
      layouts.push({ theme, percent, ...info });
      if (artifacts) {
        await mkdir(artifacts, { recursive: true });
        await page.screenshot({ path: join(artifacts, `atlas-extension-${theme}-${width}-${percent}.png`) });
      }
    }
  }
  assert.notEqual(layouts[0].background, layouts[4].background, 'actual Atlas palettes differ');
  await page.getByRole('button', { name: 'Вернуться к карте' }).click();
  await surface.waitFor({ state: 'hidden' });
  assert.equal(new URL(page.url()).searchParams.get('workspace'), null);
  await button.click();
  await surface.waitFor();
  const manager = await context.newPage();
  await manager.goto(base + '/mods.html');
  const mod = manager.getByRole('heading', { name: 'Workspace fixture' }).locator('..');
  await mod.getByRole('button', { name: 'Выключить', exact: true }).click();
  await page.waitForFunction(() => !new URL(location.href).searchParams.has('workspace'));
  assert.equal(await page.locator(nav).count(), 0);
  assert.equal(await surface.isVisible(), false);

  await setEnabled(page.request, true);
  const requestedAssets = failed.length;
  await page.goto(extensionUrl + '&mods=off');
  await page.waitForFunction(() => !new URL(location.href).searchParams.has('workspace'));
  assert.equal(failed.length, requestedAssets);
  assert.equal(await page.locator(nav).count(), 0);
  assert.deepEqual(errors, []);
  const result = { status: 'PASS', layouts };
  if (artifacts) await writeFile(join(artifacts, 'atlas-extension-results.json'), JSON.stringify(result, null, 2));
  console.log(JSON.stringify(result));
} finally {
  await browser.close();
}
