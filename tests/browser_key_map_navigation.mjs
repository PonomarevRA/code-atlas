/** Exercise the full map controller and its real SVG, with a frozen, network-free graph. */
import assert from 'node:assert/strict';
import {readFile, writeFile} from 'node:fs/promises';
import {reviewRoute} from './browser_key_map_route.mjs';
const {chromium} = await import(process.env.ATLAS_PLAYWRIGHT_MODULE || 'playwright');
const browser = await chromium.launch({headless: true, executablePath: process.env.ATLAS_TEST_CHROMIUM});
const page = await browser.newPage({viewport: {width: 1200, height: 760}, reducedMotion: 'reduce'});
page.setDefaultTimeout(5000);
const errors = [];
page.on('pageerror', error => errors.push(error.message));

/** Only local production modules and styles are served to this browser context. */
async function serve(route) {
  const url = new URL(route.request().url());
  if (url.origin !== 'http://map.test') return route.abort();
  if (url.pathname === '/') {
    const links = ['styles', 'vendor/ag-design/tokens', 'vendor/ag-design/styles', 'design-adapter', 'key-map-route']
      .map(name => '<link rel="stylesheet" href="/' + name + '.css">').join('');
    return route.fulfill({contentType: 'text/html', body: '<!doctype html><meta charset="utf-8">' + links +
      '<div style="display:flex"><svg width="800" height="720"><g></g></svg>' +
      '<aside class="inspector" style="width:320px;padding:12px;overflow:auto;height:720px"><section id="selection"></section></aside></div>'});
  }
  if (!/^\/[\w/-]+\.(css|js)$/.test(url.pathname)) return route.abort();
  if (process.env.ATLAS_AUDIT_DIR && /^\/(audit|width-audit|form-row-audit|form-row-inspection)\.js$/.test(url.pathname)) {
    const body = await readFile(process.env.ATLAS_AUDIT_DIR + url.pathname);
    return route.fulfill({body, contentType: 'text/javascript'});
  }
  const body = await readFile(new URL('../web' + url.pathname, import.meta.url));
  return route.fulfill({body, contentType: url.pathname.endsWith('.js') ? 'text/javascript' : 'text/css'});
}

/**
 * Keep two similarly named peers outside the starting viewport, plus one inbound consumer.
 * @param {string} excelFormula Optional captured worksheet formula for the workbook scenario.
 */
async function mount(excelFormula = '') {
  const {createFullKeyMap} = await import('/key-map-controller.js');
  const {SvgViewport, resetSvgViewport} = await import('/svg-viewport.js');
  const nodes = ['Validate', 'Resolve', 'Resolve', 'Save'].map((label, ord) => ({
    ord, id: 'n' + ord, label, kind: 'method', file: ['api', 'local', 'remote', 'db'][ord] + '/Service.cs',
    x: 400 + ord * 1500, y: 300, line: 9 + ord,
  }));
  const snapshotId = 'frozen';
  if (excelFormula) {
    Object.assign(nodes[0], {id: 'xlsx:0', file: 'Budget.xlsx', kind: 'excel_cell', label: 'Итог!C5', line: null});
    Object.assign(nodes[1], {id: 'xlsx:1', file: 'Budget.xlsx', kind: 'excel_cell', label: 'Ввод!A2', line: null});
  }
  const calls = window.calls = [];
  const view = window.view = {
    svg: document.querySelector('svg'), viewport: document.querySelector('g'),
    camera: {x: 0, y: 0, scale: 1},
    render() { resetSvgViewport(this); },
    fit() {
      const {x, y, width, height} = this.virtualMapBounds;
      const scale = width ? Math.min(760 / width, 680 / height) : .01;
      this.camera = width ? {scale, x: 400 - (x + width / 2) * scale, y: 360 - (y + height / 2) * scale}
        : {scale, x: 0, y: 0};
      this.transform();
    },
    transform() {
      const {x, y, scale} = this.camera;
      this.viewport.setAttribute('transform', 'translate(' + x + ',' + y + ') scale(' + scale + ')');
      this.viewportWindow.update();
      window.map.viewportChanged();
    },
  };
  view.viewportWindow = new SvgViewport(view);
  const level = window.level = document.createElement('select');
  for (const value of ['auto', 'projects', 'areas', 'files', 'symbols']) level.add(new Option(value, value));

  /**
   * Simulate the real projections and exercise races without depending on the server clock.
   * @param {string} path Project API route and optional query.
   * @param {object} body Present only for a save request.
   * @returns {Promise<object>} One frozen API response.
   */
  async function request(path, body) {
    const {pathname, searchParams} = new URL(path, location.href);
    const params = Object.fromEntries(searchParams);
    calls.push({pathname, ...params, body});
    if (window.routeFixture) {
      const response = window.routeFixture({pathname, params, body, nodes, snapshotId});
      if (response) return response;
    }
    if (pathname.endsWith('view')) return {view: {id: 'demo/selection'}};
    if (pathname.endsWith('path')) {
      const source = Number(params.dependencyRoot), target = Number(params.dependencyTarget);
      const route = source === 3 ? [3, 0, target] : [source, target];
      if (window.delayPath) {
        window.delayPath = false;
        await new Promise(resolve => { window.releasePath = resolve; });
      }
      if (window.invalidSnapshot) return {snapshotId: 'obsolete', nodes: []};
      if (window.exhausted) return {snapshotId, found: false, status: 'budget-exhausted', nodes: []};
      if (params.dependencyDirection === 'incoming') return {snapshotId, found: false, status: 'no-path', nodes: []};
      if (Number(params.dependencyDepth) < route.length - 1) {
        return {snapshotId, found: false, status: 'depth-exhausted', nodes: []};
      }
      return {snapshotId, found: true, status: 'found', distance: route.length - 1, nodes: route.map(ord => nodes[ord])};
    }
    if (pathname.endsWith('layout')) return {snapshotId, bounds: {}, nodeCount: nodes.length};
    if (pathname.endsWith('pattern')) {
      if (!window.pattern) return {snapshotId, files: []};
      if (params.dependencyTarget !== undefined) {
        return {snapshotId, focusedFiles: [3, 0, 1], rootFile: 3, dependencyCount: 2, focusedFileEdges: [[0, 3], [0, 1]]};
      }
      if (params.dependencyRoot !== undefined) {
        const focusedFiles = params.dependencyDirection === 'incoming' ? [0, 3] : [0, 1, 2];
        if (window.delayPattern) {
          window.delayPattern = false;
          await new Promise(resolve => { window.releasePattern = resolve; });
        }
        return {snapshotId, focusedFiles, rootFile: Number(params.dependencyRoot), dependencyCount: focusedFiles.length - 1};
      }
      const files = nodes.map((node, index) => ({
        g: index % 2, project: index % 2 ? 'Client' : 'Server', root: index < 2,
        block: {...node, id: index, level: 2, rootOrdinal: index, width: 450, height: 350, total: 3},
      }));
      return {snapshotId, files, groups: [{id: '1', label: 'Server'}, {id: '2', label: 'Client'}],
        edges: [[0, 1, 1], [0, 2, 1], [3, 0, 1], [3, 1, 1]], links: [[0, 1, 2]]};
    }
    if (pathname.endsWith('neighbors')) {
      const ordinal = Number(params.ordinal);
      if (excelFormula) {
        const excel = ordinal ? {sheet: 'Ввод', address: 'A2'} : {sheet: 'Итог', address: 'C5', formula: excelFormula};
        const edge = {direction: ordinal ? 'incoming' : 'outgoing', relation: 'formula_reference', node: nodes[1 - ordinal]};
        return {snapshotId, node: {...nodes[ordinal], excel}, neighbors: [edge]};
      }
      if (ordinal === 0 && window.delayNeighbors) {
        window.delayNeighbors = false;
        await new Promise(resolve => { window.releaseNeighbors = resolve; });
      }
      const neighbors = ordinal === 0 ? [
        {direction: 'outgoing', relation: 'calls', node: nodes[1]},
        {direction: 'outgoing', relation: 'reads', node: nodes[2]},
        {direction: 'incoming', relation: 'calls', node: nodes[3]},
      ] : [{direction: 'incoming', relation: 'calls', node: nodes[0]}];
      return {snapshotId, neighbors, node: nodes[ordinal], truncated: !ordinal, truncatedDirections: ordinal ? [] : ['outgoing']};
    }
    if (window.delayNext && params.dependencyDirection === 'incoming') {
      window.delayNext = false;
      await new Promise(resolve => { window.release = resolve; });
    }
    const traced = params.dependencyRoot !== undefined;
    const incoming = params.dependencyDirection === 'incoming';
    let count = incoming ? 1 : 2;
    if (params.dependencyDepth === '0') count = 0;
    if (window.wide) count = 120;
    if (params.level !== 'symbols') {
      const level = ['projects', 'areas', 'files'].indexOf(params.level);
      const block = {id: 7, label: 'Scope', level, x: 0, y: 0, width: 800, height: 600, total: 4,
        file: level === 2 ? 'api/Service.cs' : '', rootOrdinal: 0, root: nodes[0], focused: traced};
      return {snapshotId, blocks: [block], context: [], density: [], blockLinks: [], edges: [], nodes: [],
        dependencyCount: traced ? count : undefined};
    }
    return {snapshotId, blocks: [], context: [], density: [], blockLinks: [], edges: [],
      dependencyCount: traced ? count : undefined,
      nodes: nodes.map(node => ({...node, focused: !node.ord || (incoming ? node.ord === 3 : node.ord !== 3)}))};
  }
  window.map = createFullKeyMap({view, level, request, inspector: document.querySelector('#selection'),
    status: document.createElement('p'), caption: document.createElement('p'),
    revealDetails() {
      if (window.detailsWidth) view.svg.style.width = window.detailsWidth + 'px';
    },
    onViewSaved() { window.refreshes = (window.refreshes || 0) + 1; },
    openSource(node) { window.opened = node.id; }});
  await window.map.start({repository: 'demo', snapshotId});
  view.camera = {scale: 1.4, x: -88, y: -120};
  view.transform();
}

const targets = ['.key-map-history', '.key-map-trace', '.key-map-directions', '.key-neighbors',
  '.key-neighbors label', '.key-neighbors details', '.key-peer'];
const scenarios = ['normal', 'narrow', 'text200', 'narrow-text200'];

/** Use real font sizes and side panel allocations, including the 320px viewport boundary. */
async function reviewWidth(regions = targets, prefix = '') {
  const reports = {};
  for (const scenario of scenarios) {
    const narrow = scenario.startsWith('narrow');
    const enlarged = scenario.endsWith('text200');
    await page.setViewportSize({width: narrow ? 320 : 1200, height: 900});
    reports[scenario] = await page.evaluate(async ({targets, narrow, enlarged, audit}) => {
      document.querySelector('svg').style.display = narrow ? 'none' : '';
      document.documentElement.style.fontSize = enlarged ? '32px' : '16px';
      const aside = document.querySelector('aside');
      aside.style.width = narrow ? '100%' : '360px';
      aside.scrollTop = 0;
      await document.fonts.ready;
      const checks = [];
      const auditModule = audit ? await import('/audit.js') : null;
      const option = document.querySelector('.key-route-option:not([hidden])');
      if (option && document.querySelector('.key-route-detail')) {
        // The checkbox has one text track with an 8px gap. Relations and endpoints share an 8px inset.
        const box = node => node.getBoundingClientRect();
        const input = box(option.querySelector('input'));
        const label = box(option.querySelector('span'));
        const rows = document.querySelectorAll('.key-route-endpoint, .key-route-relation');
        const rail = box(document.querySelector('.key-route-detail')).left + 2;
        const anchors = [Math.abs(label.left - input.right - 8), Math.abs(input.left - box(option).left)];
        for (const row of rows) {
          anchors.push(Math.abs(box(row).left - rail), Math.abs(box(row.firstElementChild).left - rail - 8));
        }
        if (Math.max(...anchors) > 1) throw new Error('Inspector tracks or insets have drifted');
      }
      for (const selector of targets) {
        const target = document.querySelector(selector);
        target.dataset.agWidth = 'content';
        target.dataset.agWidthMinEm = '6';
      }
      for (const selector of targets) {
        const target = document.querySelector(selector);
        const overflow = Math.max(0, ...[target, ...target.querySelectorAll('*')].map(item =>
          item.clientWidth > 0 ? item.scrollWidth - item.clientWidth : 0));
        checks.push({selector, overflow, font: parseFloat(getComputedStyle(target).fontSize),
          width: target.clientWidth, report: auditModule?.auditInterface(target).layoutWidths});
      }
      return checks;
    }, {targets: regions, enlarged, narrow, audit: !!process.env.ATLAS_AUDIT_DIR});
    if (process.env.ATLAS_EVIDENCE_DIR) {
      await page.locator('aside').screenshot({path: process.env.ATLAS_EVIDENCE_DIR + '/' + prefix + scenario + '.png'});
    }
  }
  if (process.env.ATLAS_EVIDENCE_DIR) {
    await writeFile(process.env.ATLAS_EVIDENCE_DIR + '/' + prefix + 'layout.json', JSON.stringify(reports));
  }
  for (const scenario of scenarios) {
    for (const [index, item] of reports[scenario].entries()) {
      assert.ok(item.width > 0 && item.overflow <= 1, scenario + ' ' + item.selector + ' overflow ' + item.overflow);
      const base = reports[scenario.startsWith('narrow') ? 'narrow' : 'normal'][index];
      if (scenario.endsWith('text200')) assert.ok(item.font >= 2 * base.font, item.selector);
    }
  }
  console.log('PASS · ' + regions.length + ' inspector regions × 4 viewport and font cases');
}

/**
 * Reopen the real saved-view page using only its two immutable cards. Deliberately include the
 * ordinary selection metadata so it cannot overwrite the journey's direction and order.
 */
async function reviewSavedJourneys() {
  const html = await readFile(new URL('../web/view.html', import.meta.url), 'utf8');
  const nodes = [{id: 'a', label: 'Start', file: 'A.cs', line: 1}, {id: 'b', label: 'End', file: 'B.cs', line: 2}];
  const box = {x: 10, y: 90, width: 190, height: 90};
  const layout = {width: 480, height: 220, nodes: {a: box, b: {...box, x: 260}}};
  const journeys = {
    visited: {kind: 'visited', nodeIds: ['a', 'b', 'a']},
    path: {kind: 'path', nodeIds: ['a', 'b'], depth: 2, direction: 'incoming'},
    neighborhood: {kind: 'neighborhood', nodeIds: ['a', 'b'], depth: 1, direction: 'outgoing'},
  };
  await page.route('http://map.test/api/views/*', route => {
    const kind = new URL(route.request().url()).pathname.split('/').at(-1);
    const metadata = {selection: {depth: 0, maxNodes: 120}, journey: journeys[kind]};
    const view = {id: kind, title: 'Saved', snapshotId: 'frozen', createdAt: '2026-12-01',
      layout, nodes, metadata, edges: [{source: 'a', target: 'b', relation: 'calls'}]};
    return route.fulfill({json: {view}});
  });
  for (const kind of ['visited', 'path', 'neighborhood', 'ordinary']) {
    await page.goto('http://map.test/?id=' + kind);
    await page.evaluate(async markup => {
      // Use the page's actual controls without running unrelated menu and appearance scripts.
      const parsed = new DOMParser().parseFromString(markup, 'text/html');
      document.body.replaceChildren(...parsed.body.children);
      await import('/view-page.js');
    }, html);
    await page.locator('#saved-graph [data-node-id="a"]').waitFor();
    const summary = page.locator('.key-map-saved-journey');
    const provenance = await page.locator('#saved-provenance').innerText();
    if (kind === 'ordinary') {
      assert.equal(await summary.count(), 0);
      assert.match(provenance, /входящие и исходящие/);
      continue;
    }
    assert.doesNotMatch(provenance, /входящие и исходящие/);
    if (kind === 'neighborhood') {
      assert.match(await summary.innerText(), /Исходящие · Глубина обхода · 1/);
      assert.equal(await summary.locator('ol').count(), 0);
    } else {
      await summary.locator('summary').click();
      const order = await summary.locator('li').allTextContents();
      const expected = ['Start · A.cs:1', 'End · B.cs:2'];
      if (kind === 'visited') expected.push('Start · A.cs:1');
      else assert.match(await summary.innerText(), /Входящие · Глубина обхода · 2/);
      assert.deepEqual(order, expected);
    }
  }
  console.log('PASS · immutable viewer shows path order, repeated visits, neighborhood and legacy selection');
}

/** Exercise real pointer hits and both symbol bands independently of the trace history tests. */
async function reviewClickCards() {
  const card = page.locator('[data-key-symbol="card"]');
  const point = page.locator('[data-key-symbol="point"]').first();
  const caption = page.locator('.key-map-symbol-name').first();
  const transform = () => page.locator('svg > g').getAttribute('transform');
  // Keep Validate under a fixed screen point at either end of the zoom range.
  const move = async (scale, dx = 0) => page.evaluate(async ({scale, dx}) => {
    view.camera = {scale, x: 400 + dx - 400 * scale, y: 300 - 300 * scale};
    view.transform();
    await new Promise(requestAnimationFrame);
  }, {scale, dx});
  await point.waitFor();
  await move(5);
  await caption.waitFor();
  assert.equal(await card.count(), 0);
  await move(.4);
  await caption.waitFor({state: 'detached'});
  assert.equal(await card.count(), 0);
  const initial = await transform();
  await point.click();
  await card.waitFor();
  await page.locator('.key-map-symbol.key-map-traced').first().waitFor();
  assert.equal(await transform(), initial);
  assert.match(await card.textContent(), /Validate/);
  const width = (await card.boundingBox()).width;
  await move(5);
  assert.ok(Math.abs((await card.boundingBox()).width - width) < 1);
  assert.equal(await card.count(), 1);
  await move(5, -600);
  await card.waitFor({state: 'detached'});
  await move(.4);
  await card.waitFor();
  await page.getByRole('button', {name: 'Закрыть карточку'}).click();
  await move(5);
  assert.equal(await card.count(), 0);
  assert.equal(await page.locator('.key-map-symbol.key-map-traced').count(), 1);
  await point.press('Space');
  await card.waitFor();
  await move(1);
  await page.keyboard.press('Escape');
  await card.waitFor({state: 'detached'});
  await move(2);
  assert.equal(await card.count(), 0, 'A viewport update must not remount a dismissed preview');
  assert.equal(await page.evaluate(() => view.viewportWindow.entries.length), 1);
  assert.ok(await page.evaluate(() => calls.every(c => c.cards !== 'true')));
  // Opening the inspector must not crop away a click on the right of a previously wide map.
  await move(1, 292);
  await page.evaluate(() => { window.detailsWidth = 540; });
  await point.click();
  await card.waitFor();
  assert.equal(await page.evaluate(() => view.camera.scale), 1);
  const bounds = await page.locator('svg').boundingBox();
  const marker = await point.locator('[data-key-card-anchor]').boundingBox();
  const preview = await card.boundingBox();
  assert.ok(marker.x + marker.width <= bounds.x + bounds.width);
  assert.ok(preview.x >= bounds.x && preview.x + preview.width <= bounds.x + bounds.width);
  await move(1, 292);
  await card.waitFor({state: 'detached'});
  await page.evaluate(() => { window.detailsWidth = 0; view.svg.style.width = ''; });
  await move(1, -100);
  await card.waitFor();
  await point.click();
  await card.waitFor({state: 'detached'});
  await page.locator('[data-key-card-anchor]').waitFor({state: 'detached'});
  await page.evaluate(() => { window.detailsWidth = 540; });
  const beforeReveal = await transform();
  await point.click();
  await card.waitFor();
  assert.equal(await transform(), beforeReveal);
  await page.keyboard.press('Escape');
  await page.evaluate(() => { window.detailsWidth = 0; view.svg.style.width = ''; });
  for (const [scale, level] of [[.12, 2], [.05, 1], [.015, 0]]) {
    await move(scale);
    await page.locator('[data-key-block="' + level + '"]').waitFor();
    const root = page.locator('[data-key-root="7"]');
    await root.waitFor();
    const camera = await transform();
    await root.click();
    await page.locator('.key-map-representative').waitFor();
    await card.waitFor();
    assert.match(await card.textContent(), /Validate/);
    assert.equal(await transform(), camera);
    await page.keyboard.press('Escape');
    await card.waitFor({state: 'detached'});
  }
  await page.evaluate(() => window.map.stop());
  console.log('PASS · click-only card, stable size, camera, pan, close, Space, Escape and trace');
}

/** Deliver either asynchronous response in the middle of a real pointer gesture. */
async function reviewPendingSelection() {
  const first = page.locator('[data-key-pattern-file="0"]');
  const second = page.locator('[data-key-pattern-file="3"]');
  const card = page.locator('.key-map-card');
  const svg = page.locator('svg').first();
  const active = page.locator('[data-key-card-anchor]');
  const settle = () => page.evaluate(() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done))));
  const camera = await page.locator('svg > g').getAttribute('transform');
  for (const type of ['Neighbors', 'Pattern']) {
    await page.evaluate(type => {
      window['release' + type] = null;
      window['delay' + type] = true;
    }, type);
    await first.press('Enter');
    await page.waitForFunction(type => !!window['release' + type], type);
    await settle();
    const rect = await second.boundingBox();
    await page.mouse.move(rect.x + rect.width / 2, rect.y + rect.height / 2);
    await page.mouse.down();
    await page.evaluate(type => window['release' + type](), type);
    await settle();
    await page.mouse.up();
    await card.filter({hasText: 'Save'}).waitFor();
    assert.equal(await active.getAttribute('data-key-pattern-file'), '3');
    if (type === 'Neighbors') {
      await page.keyboard.press('Escape');
      await card.waitFor({state: 'detached'});
      assert.equal(await active.count(), 1);
      await page.keyboard.press('Escape');
    } else {
      const box = await svg.boundingBox();
      await page.mouse.move(box.x + 10, box.y + 10);
      await page.mouse.down();
      await page.mouse.move(box.x + 60, box.y + 10);
      await page.mouse.move(box.x + 10, box.y + 10);
      await page.mouse.up();
      assert.equal(await active.count(), 1, 'A pan is not a background tap');
      await page.mouse.click(box.x + 10, box.y + 10);
    }
    await active.waitFor({state: 'detached'});
    await card.waitFor({state: 'detached'});
    assert.equal(await page.locator('.key-map-muted').count(), 0);
    assert.equal(await page.locator('svg > g').getAttribute('transform'), camera);
  }
  console.log('PASS · delayed neighbors and focus during click, second Escape, drag and blank tap');
}

try {
  await page.route('**/*', serve);
  await page.goto('http://map.test/');
  await page.evaluate(mount);
  await reviewClickCards();
  await page.evaluate(async () => {
    window.pattern = true;
    await window.map.start({repository: 'demo', snapshotId: 'frozen'});
  });
  await page.locator('image.key-map-pattern-field').waitFor();
  await reviewPendingSelection();
  await page.reload();
  await page.evaluate(mount);
  await page.locator('[data-key-symbol="point"]').first().press('Enter');
  const panel = page.locator('#selection');
  await panel.locator('.key-neighbors li button').first().waitFor();
  const search = panel.getByRole('searchbox');
  const peers = panel.locator('.key-neighbors li:not([hidden]) button');
  assert.deepEqual(await panel.locator('.key-neighbors summary').allTextContents(), ['Входящие · 1', 'Исходящие · 2+']);
  assert.equal(await peers.count(), 3);
  assert.match(await panel.innerText(), /загруженной части/);
  const reads = () => page.evaluate(() => calls.filter(c => c.pathname.endsWith('neighbors')).length);
  for (const value of ['REMOTE', 'reads', 'Service.cs:11']) {
    await search.fill(value);
    assert.equal(await peers.count(), 1);
    assert.match(await peers.first().innerText(), /remote\/Service.cs:11/);
  }
  await search.fill('missing');
  assert.equal(await peers.count(), 0);
  assert.match(await panel.innerText(), /Совпадений нет/);
  await search.fill('');
  assert.equal(await reads(), 1);
  console.log('PASS · 2 directions, 3 peers, 5 edits, 1 neighbor read');
  const camera = () => page.evaluate(() => ({...view.camera, level: level.value}));
  await page.evaluate(() => { level.value = 'symbols'; });
  const before = await camera();
  await search.fill('remote');
  await peers.first().press('Enter');
  await panel.getByRole('heading', {name: 'Resolve'}).waitFor();
  const after = await camera();
  assert.notDeepEqual(after, before);
  // Leave the restored node before its filter field is mounted.
  await page.evaluate(() => { window.delayNeighbors = true; });
  await panel.getByRole('button', {name: /^Назад · Validate/}).press('Enter');
  await page.waitForFunction(() => !!window.releaseNeighbors);
  await panel.getByRole('button', {name: /^Вперёд · Resolve/}).click();
  await page.evaluate(() => window.releaseNeighbors());
  await search.waitFor();
  assert.equal(await search.inputValue(), '');
  await panel.getByRole('button', {name: /^Назад · Validate/}).press('Enter');
  await search.waitFor();
  assert.deepEqual(await camera(), before);
  assert.equal(await search.inputValue(), 'remote');
  assert.equal(await peers.count(), 1);
  await search.fill('');
  await panel.getByRole('button', {name: /^Вперёд · Resolve/}).click();
  assert.deepEqual(await camera(), after);
  await panel.getByRole('button', {name: /^Назад/}).click();
  await search.waitFor();
  assert.equal(await search.inputValue(), '');
  await search.fill('local');
  await peers.first().click();
  assert.equal(await panel.getByRole('button', {name: /^Вперёд/}).count(), 0);
  await panel.getByText('Открыть исходник').click();
  assert.equal(await page.evaluate(() => window.opened), 'n1');
  await panel.getByRole('button', {name: /^Назад/}).click();
  await search.waitFor();
  assert.deepEqual(await camera(), before);
  assert.equal(await page.evaluate(() => calls.filter(c => c.pathname.endsWith('layout')).length), 1);
  console.log('PASS · camera, layer, query, Back/Forward and branching, 1 layout read');
  const direction = name => panel.getByRole('button', {name, exact: true});
  const incoming = direction('Входящие'), outgoing = direction('Исходящие');
  const trace = panel.locator('.key-map-trace [role=status]');
  const reported = async text => trace.filter({hasText: text}).waitFor();
  const cameraBeforeTrace = await camera();
  await incoming.press('Enter');
  await reported(/Validate · 1$/);
  assert.equal(await incoming.getAttribute('aria-pressed'), 'true');
  assert.deepEqual(await camera(), cameraBeforeTrace);
  await peers.first().click();
  await reported(/Validate · 1$/);
  assert.equal(await incoming.getAttribute('aria-pressed'), 'false');
  await outgoing.click();
  await reported(/Resolve · 2$/);
  await panel.getByRole('button', {name: /^Назад/}).click();
  await reported(/Validate · 1$/);
  await outgoing.click();
  await reported(/Validate · 2$/);
  await page.evaluate(() => { window.delayNext = true; });
  await incoming.click();
  await page.waitForFunction(() => !!window.release);
  await outgoing.click();
  await reported(/Validate · 2$/);
  await page.evaluate(() => window.release());
  assert.match(await trace.innerText(), /Validate · 2$/);
  await direction('Снять подсветку').press('Enter');
  assert.equal(await outgoing.evaluate(button => button === document.activeElement), true);
  assert.deepEqual(await camera(), before);
  console.log('PASS · incoming/outgoing, re-anchor, stale reply, clear and keyboard focus');

  const depth = panel.locator('.key-map-depth select');
  const path = panel.locator('.key-map-path');
  const form = panel.locator('.key-map-save');
  const steps = path.locator('li button');
  const save = form.getByRole('button', {name: 'Сохранить', exact: true});
  const open = form.getByRole('link', {name: 'Открыть представление'});
  const lastSave = () => page.evaluate(() => calls.findLast(call => call.body).body);
  await outgoing.click();
  await depth.selectOption('0');
  await reported(/Validate · 0$/);
  await form.locator('summary').click();
  await save.click();
  await open.waitFor();
  assert.equal(await open.getAttribute('href'), '/view.html?id=demo%2Fselection');
  assert.deepEqual(await lastSave(), {title: 'Validate', snapshotId: 'frozen', dependencyRoot: 0,
    dependencyDepth: 0, dependencyDirection: 'outgoing'});
  await page.evaluate(() => { window.wide = true; });
  await depth.selectOption('2');
  await form.getByText(/120 узлов/).waitFor();
  assert.ok(await save.isDisabled());
  assert.equal(await open.count(), 0);
  await page.evaluate(() => { window.wide = false; });
  await depth.selectOption('0');
  await direction('Кратчайший путь').press('Enter');
  await path.getByText(/Выберите конечный узел/).waitFor();
  await peers.filter({hasText: 'local/'}).click();
  await path.getByText(/в пределах выбранной глубины/).waitFor();
  await form.locator('summary').click();
  assert.ok(await save.isDisabled());
  await depth.selectOption('1');
  await steps.nth(1).waitFor();
  assert.match(await steps.nth(1).innerText(), /local\/Service.cs:10/);
  assert.deepEqual(await camera(), before);
  await page.waitForFunction(() => calls.some(call => call.pathname.endsWith('window') &&
    call.dependencyRoot === '0' && call.dependencyTarget === '1' && call.dependencyDepth === '1'));
  await page.evaluate(() => { window.delayPath = true; });
  await incoming.click();
  await page.waitForFunction(() => !!window.releasePath);
  await outgoing.click();
  await steps.nth(1).waitFor();
  await page.evaluate(() => window.releasePath());
  assert.equal(await steps.count(), 2);
  await incoming.click();
  await path.getByText(/В этом направлении пути нет/).waitFor();
  assert.ok(await save.isDisabled());
  await page.evaluate(() => { window.exhausted = true; });
  await outgoing.click();
  await path.getByText(/лимита проверяемых связей/).waitFor();
  await page.evaluate(() => { window.exhausted = false; window.invalidSnapshot = true; });
  await depth.selectOption('2');
  await path.getByText(/Карта обновилась/).waitFor();
  await page.evaluate(() => { window.invalidSnapshot = false; });
  await depth.selectOption('1');
  await steps.nth(1).waitFor();
  await form.getByLabel('Название представления').fill('Path A');
  await save.click();
  await open.waitFor();
  assert.deepEqual(await lastSave(), {title: 'Path A', snapshotId: 'frozen', dependencyRoot: 0,
    dependencyTarget: 1, dependencyDepth: 1, dependencyDirection: 'outgoing'});
  await steps.nth(1).click();
  assert.notDeepEqual(await camera(), before);
  await panel.getByRole('button', {name: /^Назад/}).click();
  await steps.nth(1).waitFor();
  assert.deepEqual(await camera(), before);
  assert.equal(await depth.inputValue(), '1');
  await panel.getByRole('button', {name: /^Назад/}).click();
  await reported(/Validate · 0$/);
  assert.equal(await depth.inputValue(), '0');
  assert.equal(await steps.count(), 0);
  await peers.filter({hasText: 'local/'}).click();
  await peers.filter({hasText: 'Validate'}).click();
  await form.locator('summary').click();
  assert.equal(await form.locator('select').inputValue(), 'visited');
  assert.deepEqual(await form.locator('ol li').allTextContents(), ['Validate', 'Resolve', 'Validate']);
  await save.click();
  await open.waitFor();
  assert.deepEqual(await lastSave(), {title: 'Validate · Validate', snapshotId: 'frozen', ordinals: [0, 1, 0]});
  assert.equal(await page.evaluate(() => window.refreshes), 3);
  assert.equal(await page.evaluate(() => calls.filter(c => c.pathname.endsWith('layout')).length), 1);
  console.log('PASS · zero depth, shortest path, limits, stale replies, three save modes and direct cycle');

  await page.evaluate(async () => {
    window.pattern = true;
    await window.map.start({repository: 'demo', snapshotId: 'frozen'});
  });
  const particle = page.locator('[data-key-pattern-file="0"]');
  const preview = page.locator('[data-key-symbol="card"]');
  assert.equal(await preview.count(), 0);
  await page.locator('image.key-map-pattern-field').waitFor();
  await particle.press('Enter');
  await preview.waitFor();
  assert.equal(await preview.count(), 1);
  await reported(/Validate · 2$/);
  await incoming.click();
  await reported(/Validate · 1$/);
  assert.equal(await page.locator('.key-map-pattern-dot.key-map-traced').count(), 2);
  assert.equal(await page.locator('.key-map-pattern-dot.key-map-muted').count(), 2);
  assert.equal(await panel.getByRole('button', {name: /^Назад/}).count(), 0);
  const original = await camera();
  await search.fill('remote');
  await peers.first().click();
  await panel.getByRole('button', {name: /^Назад/}).click();
  await reported(/Validate · 1$/);
  await particle.waitFor();
  assert.deepEqual(await camera(), original);
  assert.equal(await search.inputValue(), 'remote');
  assert.equal(await page.locator('[data-key-pattern-step="1200"]').count(), 1);
  assert.equal(await page.evaluate(() => calls.filter(c => c.pathname.endsWith('pattern') && !c.dependencyDirection).length), 2);
  console.log('PASS · pattern step 1200, directional focus, return from a card without recomputing');
  await page.locator('[data-key-pattern-file="3"]').click();
  await page.locator('.key-map-representative').waitFor();
  await preview.filter({hasText: 'Save'}).waitFor();
  await page.evaluate(async () => {
    view.transform();
    await new Promise(requestAnimationFrame);
  });
  assert.equal(await preview.count(), 1);
  assert.match(await preview.textContent(), /Save/);
  await depth.selectOption('2');
  await direction('Кратчайший путь').click();
  await preview.waitFor({state: 'detached'});
  await page.locator('[data-key-pattern-file="1"]').click();
  await preview.waitFor();
  await steps.nth(2).waitFor();
  await page.waitForFunction(() => document.querySelectorAll('.key-map-pattern-edge.key-map-traced').length === 2);
  assert.equal(await page.locator('.key-map-pattern-edge.key-map-muted').count(), 2);
  assert.deepEqual(await camera(), original);
  await form.locator('summary').click();
  await reviewWidth(['.key-map-path', '.key-map-depth', '.key-map-save'], 'journey-');
  await page.setViewportSize({width: 1200, height: 760});
  await page.evaluate(() => { document.querySelector('svg').style.display = ''; document.documentElement.style.fontSize = ''; });
  await panel.getByRole('button', {name: /^Назад/}).click();
  await panel.getByRole('button', {name: /^Назад/}).click();
  await reported(/Validate · 1$/);
  await search.fill('');
  await panel.getByText('Приблизить к файлу').click();
  await page.locator('[data-key-symbol="point"]').first().waitFor();
  await preview.waitFor();
  assert.equal(await preview.count(), 1);
  await panel.getByRole('button', {name: /^Назад/}).click();
  await particle.waitFor();
  await search.waitFor();
  assert.deepEqual(await camera(), original);
  await reviewWidth();
  await page.evaluate(() => window.map.stop());
  assert.equal(await panel.locator('button').count(), 0);
  await page.setViewportSize({width: 1200, height: 760});
  await page.reload();
  const formula = '=IF(Ввод!A2>0,"<img src=x>","' + 'А'.repeat(88) + '")';
  await page.evaluate(mount, formula);
  await page.locator('[data-key-symbol="point"]').first().press('Enter');
  const expression = panel.locator('.excel-details code');
  assert.equal(await expression.textContent(), formula);
  assert.equal(await panel.locator('img').count(), 0);
  assert.equal(await panel.getByText('Открыть исходник').count(), 0);
  await peers.filter({hasText: 'Ссылка из формулы'}).click();
  await panel.getByRole('heading', {name: 'Ввод!A2'}).waitFor();
  await panel.getByRole('button', {name: /^Назад/}).click();
  assert.equal(await expression.textContent(), formula);
  await reviewWidth(['.excel-details', '.excel-details code'], 'excel-');
  await page.evaluate(() => window.map.stop());
  await reviewRoute(page, mount, reviewWidth);
  await reviewSavedJourneys();
  assert.deepEqual(errors, []);
} finally {
  await browser.close();
}
