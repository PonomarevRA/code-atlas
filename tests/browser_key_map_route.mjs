/** Additional routes for the production controller exercised by browser_key_map_navigation.mjs. */
import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';

/**
 * Supply parallel edges, repeated names, and source reads that deliberately ignore abort.
 */
function installRouteFixture() {
  const hash = 'a'.repeat(64);
  window.routeFixture = ({pathname, params, body, nodes, snapshotId}) => {
    const [caller, target] = nodes;
    if (pathname.endsWith('source')) {
      if (window.failExcerpt) {
        const error = new Error('Synthetic unavailable source');
        if (Number.isInteger(window.failExcerpt)) error.status = window.failExcerpt;
        window.failExcerpt = false;
        throw error;
      }
      const reply = {...body, file: caller.file, startLine: body.line - 1,
        text: 'before\r\nresolve(<img src=x>)\r\n' + 'a'.repeat(100)};
      if (window.staleExcerpt) reply.snapshotId = 'other';
      if (window.delayExcerpt) {
        window.delayExcerpt = false;
        return new Promise(resolve => { window.releaseExcerpt = () => resolve(reply); });
      }
      return reply;
    }
    if (pathname.endsWith('window') && params.level === 'symbols') {
      const edge = {source: caller.id, target: target.id, relation: 'calls', focused: true};
      return {snapshotId, blocks: [], context: [], density: [], blockLinks: [], dependencyCount: 2,
        nodes: nodes.map(node => ({...node, focused: node.ord < 2})), edges: [edge, {...edge, target: 'n2', focused: false}]};
    }
    if (!pathname.endsWith('path')) return;
    const root = Number(params.dependencyRoot), end = Number(params.dependencyTarget);
    const ordinals = root === end ? [root] : root === 3 ? [3, 0, end] : [root, end];
    const result = {snapshotId, found: true, status: 'found', distance: ordinals.length - 1,
      nodes: ordinals.map(ord => ({...nodes[ord], fileBlock: ord}))};
    if (params.includeSteps !== 'true' || window.legacy) return result;
    const analysis = {status: 'partial', omittedEdges: 7, truncated: true};
    if (window.missing) return {snapshotId, found: false, status: 'no-path', nodes: [], analysis};
    const steps = [];
    for (let i = 1; i < ordinals.length; i++) {
      const dir = params.dependencyDirection;
      const source = nodes[ordinals[dir === 'incoming' ? i : i - 1]];
      const destination = nodes[ordinals[dir === 'incoming' ? i - 1 : i]];
      const locations = [14, 16].map((line, edgeOrdinal) =>
        ({nodeId: source.id, file: source.file, line, edgeOrdinal, sourceHash: hash}));
      const relations = [
        {relation: 'imports', status: 'not-call', confidence: 'EXTRACTED', candidate: false, locations: []},
        {relation: 'dispatches_to', status: 'not-call', confidence: 'INFERRED', candidate: true, locations: []},
        {relation: 'calls', status: source.ord ? 'ambiguous' : 'available', confidence: 'EXTRACTED',
          candidate: false, locations, unverified: ['ambiguous']},
      ];
      steps.push({source: source.id, target: destination.id, direction: dir, relations});
    }
    return {...result, steps, analysis};
  };
}

/**
 * Apply the built-in palette tokens and verify real rendered text and controls.
 * @param {object} page Browser containing the open call excerpt.
 * @param {Function} reviewWidth Four matched viewport and font samples.
 * @param {string[]} regions Inspector scopes, including the inner content tracks.
 */
async function reviewThemes(page, reviewWidth, regions) {
  const palettes = JSON.parse(await readFile(new URL('../web/color-schemes.json', import.meta.url), 'utf8'));
  // The actual workspace reserves two 48px navigation rails around the mobile inspector.
  await page.locator('aside').evaluate(aside => { aside.style.maxWidth = 'calc(100vw - 96px)'; });
  for (const palette of palettes) {
    const {color, size} = await page.evaluate(({id, tokens}) => {
      const root = document.documentElement;
      for (const [name, value] of Object.entries(tokens)) root.style.setProperty('--atlas-' + name, value);
      root.dataset.colorScheme = id;
      root.dataset.colorMode = id;
      root.style.colorScheme = id;
      const targets = document.querySelectorAll('.key-route-option input, .key-route button');
      const sizes = [];
      for (const control of targets) {
        const {width, height} = control.getBoundingClientRect();
        if (width > 0 && height > 0) sizes.push(width, height);
      }
      return {color: getComputedStyle(document.querySelector('.key-route mark')).backgroundColor, size: Math.min(...sizes)};
    }, palette);
    const rgb = palette.tokens.accent.slice(1).match(/../g).map(value => parseInt(value, 16));
    assert.equal(color, 'rgb(' + rgb.join(', ') + ')');
    assert.ok(size >= 24);
    await reviewWidth(regions, palette.id === 'light' ? 'steps-' : 'steps-dark-');
    if (process.env.ATLAS_EVIDENCE_DIR) {
      const active = page.locator('.key-route [aria-current=step]');
      await page.setViewportSize({width: 1200, height: 900});
      await active.evaluate(button => {
        document.documentElement.style.fontSize = '';
        document.querySelector('aside').style.width = '320px';
        document.querySelector('svg').style.display = '';
        button.scrollIntoView({block: 'start'});
      });
      await page.locator('aside').screenshot({path: process.env.ATLAS_EVIDENCE_DIR + '/detail-' + palette.id + '.png'});
    }
  }
}

/**
 * Check the journey on the same independent graph as ordinary map and history tests.
 * @param {object} page Isolated Chromium page.
 * @param {Function} mount Start the real controller with its existing test transport.
 * @param {Function} reviewWidth Measure visible elements at the four supported scale and width combinations.
 */
export async function reviewRoute(page, mount, reviewWidth) {
  await page.setViewportSize({width: 1200, height: 760});
  await page.reload();
  await page.evaluate(installRouteFixture);
  await page.evaluate(mount);
  const panel = page.locator('#selection');
  const point = page.locator('[data-key-symbol="point"]');
  const path = panel.locator('.key-map-path');
  const toggle = panel.locator('.key-route-option input');
  const selectPath = panel.getByRole('button', {name: 'Кратчайший путь'});
  const steps = panel.locator('.key-route-step');
  const calls = panel.getByRole('button', {name: /^Показать вызов/});
  const excerpt = panel.locator('.key-route-excerpt:visible');
  const readCount = () => page.evaluate(() => window.calls.filter(c => c.pathname.endsWith('source')).length);
  const camera = () => page.evaluate(() => ({...view.camera, level: level.value}));
  const focused = locator => locator.evaluate(element => document.activeElement === element);
  await point.first().press('Enter');
  await selectPath.press('Space');
  assert.equal(await toggle.isChecked(), false);
  await toggle.press('Space');
  await panel.locator('.key-peer').filter({hasText: 'local/'}).click();
  const original = await camera();
  await steps.first().press('Enter');
  await panel.getByText(/Часть перехода за пределами/).waitFor();
  assert.equal((await camera()).scale, original.scale);
  assert.notEqual((await camera()).x, original.x);
  assert.match(await path.innerText(), /кандидат/);
  assert.match(await path.innerText(), /импорт/);
  assert.match(await path.innerText(), /Анализ неполный/);
  assert.match(await path.innerText(), /Часть мест вызова/);
  assert.equal(await calls.count(), 2);
  assert.equal(await readCount(), 0);
  await steps.first().press('Tab');
  assert.equal(await focused(calls.first()), true);
  await page.keyboard.press('Enter');
  await excerpt.locator('mark').waitFor();
  assert.equal(await excerpt.locator('mark').innerText(), '14  resolve(<img src=x>)');
  assert.equal(await excerpt.locator('img').count(), 0);
  assert.deepEqual(await page.evaluate(() => window.calls.findLast(call => call.body).body),
    {snapshotId: 'frozen', nodeId: 'n0', edgeOrdinal: 0, line: 14, sourceHash: 'a'.repeat(64)});
  await page.keyboard.press('Escape');
  assert.equal(await focused(calls.first()), true);
  await calls.last().click();
  await excerpt.getByText(/16  ?resolve/).waitFor();
  await panel.getByRole('button', {name: /^Открыть объявление.*local/}).press('Space');
  assert.equal(await page.evaluate(() => window.opened), 'n1');
  await excerpt.getByRole('button', {name: 'Свернуть фрагмент'}).click();
  assert.equal(await focused(calls.last()), true);
  await page.keyboard.press('Escape');
  assert.equal(await focused(steps.first()), true);
  assert.deepEqual(await camera(), original);

  // Fit both symbols by hand. Merely inspecting their step must not move this camera.
  await page.evaluate(() => {
    level.value = 'symbols';
    view.camera = {scale: .2, x: 10, y: 80};
    view.transform();
  });
  const before = await camera();
  await steps.first().click();
  await page.locator('.key-map-edge.key-route-edge').waitFor();
  assert.equal(await page.locator('.key-route-node').count(), 2);
  assert.equal(await page.locator('.key-route-edge').count(), 1);
  assert.deepEqual(await camera(), before);
  await panel.getByRole('button', {name: /^Показать узел.*local/}).click();
  await panel.getByRole('button', {name: /^Назад/}).press('Enter');
  await path.locator('[aria-current=step]').waitFor();
  assert.equal(await focused(steps.first()), true);
  assert.deepEqual(await camera(), before);

  await page.evaluate(() => { window.delayExcerpt = true; });
  await calls.first().click();
  await page.waitForFunction(() => !!window.releaseExcerpt);
  await calls.first().click();
  await page.evaluate(() => { window.staleExcerpt = true; });
  await calls.first().click();
  await excerpt.getByText(/снимок изменился/).waitFor();
  await page.evaluate(() => window.releaseExcerpt());
  assert.equal(await excerpt.locator('code').count(), 0);
  await calls.first().click();
  await page.evaluate(() => { window.staleExcerpt = false; });
  for (const [status, reason] of [[409, /снимок изменился/], [413, /лимит проверки места вызова/]]) {
    await page.evaluate(code => { window.failExcerpt = code; }, status);
    await calls.first().click();
    await excerpt.getByText(reason).waitFor();
    assert.equal(await excerpt.getByRole('button', {name: 'Повторить'}).count(), 0);
    assert.equal(await excerpt.locator('code').count(), 0);
    await calls.first().click();
  }
  await page.evaluate(() => { window.failExcerpt = true; });
  await calls.first().click();
  await excerpt.getByRole('button', {name: 'Повторить'}).press('Enter');
  await excerpt.locator('mark').waitFor();
  await page.evaluate(() => { window.legacy = true; });
  await toggle.uncheck();
  await path.locator('.key-map-path-steps').waitFor();
  await toggle.check();
  await path.getByText(/нет совместимых данных/).waitFor();
  assert.equal(await path.locator('li').count(), 2);
  await page.evaluate(() => { window.legacy = false; window.missing = true; });
  await panel.getByRole('button', {name: 'Входящие', exact: true}).click();
  await path.getByText(/в снимке не найден/).waitFor();
  assert.match(await path.innerText(), /Пропущено связей · 7/);
  await page.evaluate(() => { window.missing = false; });
  await panel.locator('.key-map-depth select').selectOption('2');
  await steps.first().press('Enter');
  assert.match(await steps.first().innerText(), /Resolve → Validate/);
  await path.getByText(/однозначно/).waitFor();
  assert.equal(await calls.count(), 0);

  await panel.getByRole('button', {name: 'Закрыть путь'}).click();
  await selectPath.click();
  await point.nth(1).press('Enter');
  await path.getByText(/Начало и конец совпадают/).waitFor();
  assert.equal(await steps.count(), 0);
  await page.evaluate(() => { window.pattern = true; });
  await page.evaluate(() => window.map.start({repository: 'demo', snapshotId: 'frozen'}));
  await page.locator('[data-key-pattern-file="3"]').click();
  await selectPath.click();
  assert.equal(await toggle.isChecked(), true);
  await page.locator('[data-key-pattern-file="1"]').click();
  const overview = await camera();
  await steps.last().press('Enter');
  await page.locator('.key-map-pattern-edge.key-route-edge').waitFor();
  assert.equal(await page.locator('.key-map-pattern-dot.key-route-node').count(), 2);
  assert.deepEqual(await camera(), overview);
  await calls.first().click();
  await excerpt.locator('mark').waitFor();
  const regions = ['.key-route-option', '.key-route-option span', '.key-map-path', '.key-route',
    '.key-route-step', '.key-route-summary', '.key-route-detail', '.key-route-visibility',
    '.key-route-relation', '.key-route-relation button', '.key-route-excerpt:not([hidden])',
    '.key-route-excerpt:not([hidden]) code', '.key-route-endpoint', '.key-route-actions', '.key-route-actions button'];
  await reviewThemes(page, reviewWidth, regions);
  await page.evaluate(() => {
    document.documentElement.style.fontSize = '';
    document.querySelector('svg').style.display = '';
    window.delayExcerpt = true;
    window.releaseExcerpt = null;
  });
  await page.setViewportSize({width: 1200, height: 760});
  await calls.last().click();
  await page.waitForFunction(() => !!window.releaseExcerpt);
  await steps.first().click();
  await page.evaluate(() => window.releaseExcerpt());
  assert.equal(await excerpt.count(), 0);
  await steps.last().click();
  await page.evaluate(() => { window.delayExcerpt = true; window.releaseExcerpt = null; });
  await calls.first().click();
  await page.waitForFunction(() => !!window.releaseExcerpt);
  await page.evaluate(() => window.map.stop());
  await page.evaluate(() => window.releaseExcerpt());
  assert.equal(await panel.locator('code').count(), 0);
  // A new project keeps its own opt-in. Exercise the actual English controls, not just the strings.
  await page.evaluate(async () => {
    window.pattern = false;
    document.documentElement.lang = 'en';
    await window.map.start({repository: 'other', snapshotId: 'frozen'});
    view.camera = {scale: 1.4, x: -88, y: -120};
    view.transform();
  });
  await point.first().press('Enter');
  await panel.getByRole('button', {name: 'Shortest path'}).press('Enter');
  assert.equal(await toggle.isChecked(), false);
  await toggle.check();
  await panel.locator('.key-peer').filter({hasText: 'local/'}).click();
  await steps.first().press('Enter');
  const showCall = panel.getByRole('button', {name: /^Show call/}).first();
  await page.evaluate(() => { window.failExcerpt = 413; });
  await showCall.press('Space');
  await excerpt.getByText(/call site verification limit/).waitFor();
  assert.equal(await excerpt.getByRole('button', {name: 'Retry'}).count(), 0);
  await excerpt.getByRole('button', {name: 'Collapse excerpt'}).press('Enter');
  await showCall.press('Space');
  await excerpt.locator('mark').waitFor();
  const names = await path.ariaSnapshot();
  assert.match(names, /Show call.*14/);
  assert.match(names, /Open declaration.*local/);
  await page.evaluate(() => window.map.stop());
  console.log('PASS · route arrows, calls, history, camera, pattern, fallback, limits and stale responses');
}
