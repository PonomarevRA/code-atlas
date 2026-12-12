/** Run against an isolated Atlas server with state and context.json from tests.path_walkthrough_fixture. */
import assert from 'node:assert/strict';
import { readFile, writeFile, mkdir } from 'node:fs/promises';
import { join } from 'node:path';

const { chromium } = await import(process.env.ATLAS_PLAYWRIGHT_MODULE || 'playwright');
const { ATLAS_PATH_URL: origin, ATLAS_PATH_CONTEXT: contextFile, ATLAS_PATH_EVIDENCE_DIR: output } = process.env;
assert.match(origin || '', /^http:\/\/127\.0\.0\.1:\d+$/);
const { projectId, nodes } = JSON.parse(await readFile(contextFile, 'utf8'));
const path = new URL('/', origin);
path.search = new URLSearchParams({ repo: projectId, view: 'architecture', display: 'flow', path: nodes.plan_order, node: nodes.plan_order });
await mkdir(output, { recursive: true });
const browser = await chromium.launch({ headless: true, executablePath: process.env.ATLAS_TEST_CHROMIUM });
const evidence = [];

/** Wait for asynchronous restore and require the actual SVG selection to match the visible explanation. */
async function expectStep(page, index, label) {
  const reading = page.locator('#path-walkthrough');
  await reading.getByText(`Шаг ${index} из 4`, { exact: true }).waitFor();
  const title = await reading.locator('[data-path-walkthrough="title"]').textContent();
  assert.match(title, new RegExp(label));
  const selected = page.locator('#viewport .path-card[aria-pressed="true"]');
  assert.equal(await selected.count(), 1);
  assert.match(await selected.getAttribute('aria-label'), new RegExp(label));
}

/** Read the canvas scale without changing camera state. */
async function scale(page) {
  return page.locator('#viewport').evaluate(element => element.transform.baseVal.consolidate()?.matrix.a);
}

/** Exercise the existing raw-symbol diagram when detailed method flow is unavailable. */
async function verifyRawPath() {
  const page = await browser.newPage({ viewport: { width: 1440, height: 960 }, reducedMotion: 'reduce' });
  try {
    await page.route('**/execution-path', async route => {
      const response = await route.fetch();
      const body = await response.json();
      for (const step of body.steps) delete step.methodFlow;
      await route.fulfill({ response, json: body });
    });
    await page.goto(path.href);
    await expectStep(page, 1, 'plan_order');
    const next = page.getByRole('button', { name: 'Следующий шаг чтения' });
    await next.click();
    await expectStep(page, 2, 'validate_order');
    await next.click();
    await expectStep(page, 3, 'inspect_line');
    assert.match(await page.locator('[data-path-walkthrough="evidence"]').innerText(), /validate_order.*orders.py/);
    evidence.push({ mode: 'raw-path', revealedNestedBlock: true });
  } finally {
    await page.close();
  }
}

try {
  for (const config of [
    {width: 1440, text: 100, theme: 'light'},
    {width: 320, text: 100, theme: 'dark'},
    {width: 1440, text: 200, theme: 'dark'},
    {width: 320, text: 200, theme: 'light'},
  ]) {
    const page = await browser.newPage({ viewport: { width: config.width, height: 960 }, reducedMotion: 'reduce' });
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    try {
      await page.goto(path.href);
      await expectStep(page, 1, 'plan_order');
      await page.evaluate(async ({ text, theme }) => {
        document.documentElement.style.fontSize = `${text}%`;
        const {colorSchemes} = await import('/color-scheme.js');
        const schemes = colorSchemes();
        await schemes.ready;
        schemes.apply({id: theme}, false);
      }, config);
      const previous = page.getByRole('button', { name: 'Предыдущий шаг чтения' });
      const next = page.getByRole('button', { name: 'Следующий шаг чтения' });
      assert.equal(await previous.isDisabled(), true);
      const initialScale = await scale(page);
      await next.click();
      await expectStep(page, 2, '^order$');
      assert.match(await page.locator('[data-path-walkthrough="evidence"]').innerText(), /Проверка условия.*orders.py:3/);
      await page.goBack();
      await expectStep(page, 1, 'plan_order');
      await page.goForward();
      await expectStep(page, 2, '^order$');
      await next.press('ArrowRight');
      await expectStep(page, 3, 'validate_order');
      assert.match(await page.locator('[data-path-walkthrough="evidence"]').innerText(), /Вызов.*orders.py:4/);
      assert.equal(await scale(page), initialScale);
      await next.press('Enter');
      await expectStep(page, 4, 'record_order');
      assert.equal(await next.isDisabled(), true);
      await next.press('ArrowLeft');
      await expectStep(page, 3, 'validate_order');
      if (config.width > 320) {
        await page.getByRole('button', { name: 'Вместить схему' }).click();
        await page.locator('#viewport .path-card').filter({ hasText: 'plan_order' }).first().click();
        await expectStep(page, 1, 'plan_order');
      }
      const geometry = await page.locator('#path-walkthrough').evaluate(root => {
        const detail = root.querySelector('.path-walkthrough-detail');
        const buttons = Array.from(root.querySelectorAll('button'), button => button.getBoundingClientRect());
        return { panelWidth: root.clientWidth, overflow: root.scrollWidth - root.clientWidth,
          detailOverflow: detail.scrollWidth - detail.clientWidth,
          detailFont: parseFloat(getComputedStyle(detail).fontSize),
          buttonOffset: Math.abs(buttons[0].bottom - buttons[1].bottom) };
      });
      assert.ok(geometry.panelWidth > 0 && geometry.overflow <= 1 && geometry.detailOverflow <= 1, JSON.stringify(geometry));
      assert.ok(geometry.buttonOffset <= 1, JSON.stringify(geometry));
      await page.screenshot({ path: join(output, `reading-${config.width}-${config.text}.png`) });
      await page.locator('[data-path-toolbar="presentation"]').selectOption('documentation');
      await page.locator('#method-documentation').waitFor();
      assert.equal(await page.locator('#path-walkthrough').isVisible(), false);
      await page.locator('[data-method-doc="diagram"]').click();
      await expectStep(page, config.width > 320 ? 1 : 3, config.width > 320 ? 'plan_order' : 'validate_order');
      assert.deepEqual(errors, []);
      evidence.push({ ...config, ...geometry });
    } finally {
      await page.close();
    }
  }
  assert.equal(evidence[2].detailFont, evidence[0].detailFont * 2);
  assert.equal(evidence[3].detailFont, evidence[1].detailFont * 2);
  await verifyRawPath();
  await writeFile(join(output, 'browser-report.json'), JSON.stringify(evidence, null, 2) + '\n');
  console.log('Path walkthrough: controls, SVG, explanation, browser history and responsive layout passed');
} finally {
  await browser.close();
}
