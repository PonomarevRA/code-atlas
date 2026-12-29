/** Run against a disposable Atlas server. No user profile, API mocks or desktop session required. */
import assert from 'node:assert/strict';
import {mkdir, writeFile} from 'node:fs/promises';
import {join} from 'node:path';

const base = process.env.ATLAS_BROWSER_ORIGIN;
assert.match(base, /^http:\/\/127\.0\.0\.1:\d+$/);
const output = process.env.ATLAS_BROWSER_ARTIFACTS;
const project = process.env.ATLAS_POSTGRES_PROJECT;
const {chromium} = await import(process.env.ATLAS_PLAYWRIGHT_MODULE || 'playwright');
const browser = await chromium.launch({headless: true, executablePath: process.env.ATLAS_TEST_CHROMIUM});
const page = await browser.newPage({reducedMotion: 'reduce'});
const errors = [], measurements = [];
page.on('pageerror', error => errors.push(error.message));
page.setDefaultTimeout(7000);
const gear = page.locator('.atlas-menu > summary');
const wiki = page.locator('.atlas-wiki-shortcut');
const popup = page.locator('.atlas-menu nav');
const picker = popup.getByRole('combobox', {name: 'Цветовая схема'});
const more = page.locator('#workspace-menu > summary');

/** Wait for Atlas to commit the requested project and finish rewriting the initial URL. */
async function waitForCodePage() {
  await more.waitFor();
  if (!project) return;
  await page.waitForFunction(id => {
    const url = new URL(location.href);
    return url.searchParams.get('repo') === id && url.searchParams.get('view') === 'centers'
      && document.querySelectorAll('#project-overview select option').length === 6;
  }, project, {timeout:30000});
}

/** Check the whole link column, including the side where floating agent tools can obscure text. */
async function checkPanel() {
  const geometry = await popup.evaluate(nav => {
    const rect = nav.getBoundingClientRect();
    const blocked = [];
    for (const link of nav.querySelectorAll('a')) {
      const box = link.getBoundingClientRect();
      const y = box.top + box.height / 2;
      if (y <= rect.top || y >= rect.bottom) continue;
      for (const x of [box.left + 8, box.right - 8]) {
        if (!link.contains(document.elementFromPoint(x, y))) blocked.push(link.pathname);
      }
    }
    return {
      blocked, overflow: nav.scrollWidth - nav.clientWidth,
      outside: rect.left < 48 || rect.right > innerWidth || rect.top < 0 || rect.bottom > innerHeight,
      height: rect.height, width: rect.width,
      pageOverflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
      current: [...nav.querySelectorAll('a[aria-current="page"]')].map(link => link.pathname),
    };
  });
  assert.deepEqual(geometry.blocked, []);
  assert.deepEqual(geometry.current, [new URL(page.url()).pathname]);
  assert.equal(geometry.overflow, 0);
  assert.equal(geometry.pageOverflow, 0);
  assert.equal(geometry.outside, false);
  assert.ok(geometry.height >= 150);
  return geometry;
}

/** Both anchors must stay fixed across navigation, independently of the toolbars and page scroll. */
async function capture(stage, theme, scale) {
  await gear.waitFor();
  assert.equal(await gear.getAttribute('aria-label'), 'Страницы Atlas');
  assert.equal(await wiki.getAttribute('href'), '/wiki.html');
  await gear.press('Enter');
  await picker.waitFor();
  if (stage === 'code') await picker.selectOption(theme);
  assert.equal(await picker.inputValue(), theme);
  const fontScale = await popup.evaluate((nav, factor) => {
    const first = nav.querySelector('a');
    const normal = parseFloat(getComputedStyle(first).fontSize);
    for (const node of nav.querySelectorAll('a, label, select')) {
      node.style.fontSize = parseFloat(getComputedStyle(node).fontSize) * factor + 'px';
    }
    nav.scrollTop = 0;
    return parseFloat(getComputedStyle(first).fontSize) / normal;
  }, scale);
  assert.equal(fontScale, scale);
  const panel = await checkPanel();
  const anchors = {gear: await gear.boundingBox(), wiki: await wiki.boundingBox()};
  assert.equal(anchors.gear.x, 0);
  assert.ok(anchors.gear.y + anchors.gear.height <= page.viewportSize().height);
  const {width, height} = page.viewportSize();
  measurements.push({stage, theme, scale, width, height, ...anchors, panel});
  if (output && stage !== 'return') {
    await page.screenshot({path: join(output, `after-${stage}-${theme}-${width}x${height}-${scale}.png`)});
  }
  return anchors;
}

/** The two disclosures are mutually exclusive. Escape restores local focus and Tab dismisses on exit. */
async function checkKeyboard() {
  await more.click();
  assert.equal(await popup.isVisible(), false);
  assert.equal(await page.locator('.workspace-menu-content').evaluate(panel => {
    const bounds = panel.getBoundingClientRect();
    return bounds.left >= 48 && bounds.right <= innerWidth && panel.scrollWidth <= panel.clientWidth;
  }), true);
  await gear.click();
  assert.equal(await page.locator('#workspace-menu').evaluate(menu => menu.open), false);
  await page.keyboard.press('Tab');
  assert.equal(await popup.locator('a').first().evaluate(link => link === document.activeElement), true);
  await page.keyboard.press('Escape');
  assert.equal(await gear.evaluate(control => control === document.activeElement), true);
  await page.keyboard.press('Space');
  await picker.focus();
  await page.keyboard.press('Tab');
  assert.equal(await popup.isVisible(), false);
  await gear.click();
  await page.locator('#panel-left-toggle').click();
  assert.equal(await popup.isVisible(), false);
}

try {
  if (output) await mkdir(output, {recursive: true});
  for (const theme of ['light', 'dark']) {
    for (const [width, height, scale] of [[1250, 635, 1], [320, 620, 1], [540, 320, 1], [1250, 635, 2], [320, 620, 2]]) {
      await page.setViewportSize({width, height});
      const url = new URL('/?mods=off', base);
      if (project) {
        url.searchParams.set('repo', project);
        url.searchParams.set('view', 'centers');
        url.searchParams.set('overview', 'open');
      }
      await page.goto(url.href);
      await waitForCodePage();
      const anchors = await capture('code', theme, scale);
      const original = page.url();
      await popup.getByRole('link', {name: 'Карты данных'}).click();
      await page.waitForURL(base + '/data.html');
      assert.deepEqual(await capture('data', theme, scale), anchors);
      await page.evaluate(() => window.scrollTo(0, document.body.scrollHeight));
      assert.deepEqual(await gear.boundingBox(), anchors.gear);
      assert.equal(await page.locator('.atlas-reference-back').evaluate(link => link.href), original);
      await popup.getByRole('link', {name: 'Карты кода'}).click();
      await page.waitForURL(original);
      await waitForCodePage();
      assert.deepEqual(await capture('return', theme, scale), anchors);
      await checkKeyboard();
    }
  }
  await wiki.click();
  await page.waitForURL(url => url.pathname === '/wiki.html');
  assert.equal(await wiki.getAttribute('aria-current'), 'page');
  assert.deepEqual(errors, []);
  if (output) await writeFile(join(output, 'menu-roundtrip.json'), JSON.stringify(measurements, null, 2));
  console.log(`Atlas menu PASS · ${measurements.length} states · keyboard, Wiki, appearance and map return`);
} finally {
  await browser.close();
}
