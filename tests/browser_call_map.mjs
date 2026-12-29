/** Exercise the live As Git workspace against a local PostgreSQL map. No writes to project data. */
import assert from 'node:assert/strict';
import {join} from 'node:path';
const {chromium} = await import(process.env.ATLAS_PLAYWRIGHT_MODULE || 'playwright');
const base = new URL(process.env.ATLAS_BROWSER_ORIGIN);
const id = process.env.ATLAS_POSTGRES_PROJECT;
assert.ok(['127.0.0.1', 'localhost', '[::1]'].includes(base.hostname) && id);
const browser = await chromium.launch({headless:true, executablePath:process.env.ATLAS_TEST_CHROMIUM});
const page = await browser.newPage({viewport:{width:1500, height:960}, reducedMotion:'reduce'});
const map = page.locator('#call-map'), input = map.locator('#call-query');
const errors = [], requests = [];
page.on('pageerror', error => errors.push(error.message));
page.on('request', req => requests.push(new URL(req.url()).pathname));
page.setDefaultTimeout(12000);

/** Take local evidence only if explicitly requested. */
async function capture(name) {
  if (process.env.ATLAS_AUDIT_DIR) await page.screenshot({path:join(process.env.ATLAS_AUDIT_DIR, name + '.png')});
}

/** Wait for the exact central method, not a name still visible in another branch. */
async function centered(name) {
  await map.locator('.cm-current').getByText(name, {exact:true}).waitFor();
  assert.equal(await map.locator('.cm-current bdi').first().textContent(), name);
}

/** Search for a declaration, including against a partial snapshot. */
async function visit(name) {
  await input.fill(name);
  await map.locator('.cm-matches').getByText(name, {exact:true}).first().click();
  await centered(name);
}

try {
  await page.addInitScript(() => window === window.top && localStorage.setItem('atlas-color-scheme', JSON.stringify({id:'dark', base:'dark'})));
  await page.goto(new URL('/?repo=' + encodeURIComponent(id) + '&view=asgit&overview=closed&mods=off', base).href);
  await map.locator('.cm-current').waitFor();
  await capture('entry');
  assert.equal(await page.locator('#view-mode').inputValue(), 'asgit');
  await page.keyboard.press('/');
  assert.equal(await input.evaluate(el => el === document.activeElement), true);
  await visit('pg_plan_query()');
  await capture('plan');
  const root = map.locator('.cm-center');
  assert.equal(await map.locator('.cm-row:not(.cm-center)').count(), 11);
  assert.equal(await map.locator('svg path').count(), 11);
  const toggle = map.locator('.cm-row').filter({hasText:'planner()'}).locator('[data-toggle^=outgoing]').first();
  await toggle.click();
  const standard = map.locator('.cm-child').getByText('standard_planner()', {exact:false}).first();
  await standard.waitFor();
  await capture('expanded');
  await checkFooter();
  await standard.click();
  await centered('standard_planner()');
  await map.getByRole('button', {name:'Назад по вызовам'}).click();
  await centered('pg_plan_query()');
  await standard.waitFor();
  await map.getByRole('button', {name:'Вперёд по вызовам'}).click();
  await centered('standard_planner()');
  await map.getByRole('button', {name:'Назад по вызовам'}).click();
  await toggle.click();
  assert.equal(await map.locator('.cm-child').count(), 0);
  await map.getByRole('button', {name:'Вызывают', exact:true}).click();
  assert.equal(await map.locator('.cm-group').count(), 1);
  assert.match(await map.locator('.cm-group').innerText(), /Кто вызывает/);
  await map.getByRole('button', {name:'Вызывает', exact:true}).click();
  assert.match(await map.locator('.cm-group').innerText(), /Что вызывает/);
  await map.getByRole('button', {name:'Все', exact:true}).click();
  await root.getByRole('button').click();
  await page.locator('#source-viewer').waitFor();
  await page.locator('#source-title').filter({hasText:'postgres.c'}).waitFor();
  await page.locator('#source-viewer [data-source=close]').click();
  await centered('pg_plan_query()');
  await visit('errmsg()');
  const incoming = map.locator('[data-page=incoming]');
  await incoming.getByRole('button', {name:'Следующая страница'}).click();
  await incoming.getByText(/7–12/).waitFor();
  await incoming.getByRole('button', {name:'Предыдущая страница'}).click();
  await incoming.getByText(/1–6/).waitFor();
  await input.fill('no such <img src=x> function');
  await map.getByText('Совпадений в вызовах нет').waitFor();
  await input.press('Escape');
  assert.equal(await input.inputValue(), '');
  assert.equal(requests.some(path => path.endsWith('/graph')), false);
  if (!await page.locator('#view-mode').isVisible()) await page.locator('[data-activity="map"]').click();
  await page.selectOption('#view-mode','centers');
  await map.waitFor({state:'hidden'});
  await page.locator('#key-node-map').waitFor();
  await page.selectOption('#view-mode','asgit');
  await map.locator('.cm-current').waitFor();
  assert.equal(await map.getByRole('button', {name:'Назад по вызовам'}).isDisabled(), true);
  await checkViewRace();
  await checkViewHistory();
  // Exercise narrow reflow in the actual host and guard against UI data becoming HTML.
  await page.setViewportSize({width:320,height:960});
  await visit('heap_insert()');
  await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
  assert.ok(await map.evaluate(el => el.scrollWidth <= el.clientWidth + 1));
  assert.ok(await map.locator('svg path').count());
  await page.evaluate(() => { document.documentElement.style.fontSize = ''; });
  await page.setViewportSize({width:1500, height:960});
  await checkLifecycle();
  assert.deepEqual(errors, []);
  console.log('As Git PostgreSQL PASS', browser.version());
} finally {
  await browser.close();
}


/** Race a slow snapshot and a slow search against newer responses even if the transport ignores abort. */
async function checkLifecycle() {
  const result = await page.evaluate(async () => {
    const {createCallMap} = await import('/call-map.js');
    const host = document.createElement('div');
    const documentCopy = new DOMParser().parseFromString(await (await fetch('/')).text(), 'text/html');
    host.append(documentCopy.getElementById('call-map'));
    document.body.append(host);
    const panel = host.firstElementChild;
    const pending = [];
    const mock = () => new Promise(resolve => pending.push(resolve));
    const app = createCallMap(panel, mock, () => {});
    const pause = () => new Promise(resolve => setTimeout(resolve, 20));
    const empty = {items:[],total:0,offset:0};
    const node = {ord:0, id:'x', label:'<img src=x>', file:'src/test', line:1};
    app.show('p','old');
    app.show('p','new');
    pending.pop()({snapshotId:'new', node, starts:[node], pageSize:6, incoming:empty, outgoing:empty});
    pending.pop()({snapshotId:'old', node:null});
    await pause();
    const center = panel.querySelector('.cm-current bdi').textContent;
    const input = panel.querySelector('input');
    for (const name of ['old', 'new']) {
      input.value = name;
      input.dispatchEvent(new Event('input'));
      await new Promise(resolve => setTimeout(resolve, 300));
    }
    pending.pop()({snapshotId:'new', matches:[node]});
    pending.pop()({snapshotId:'new', matches:[]});
    await pause();
    const label = panel.querySelector('.cm-matches bdi').textContent;
    const images = panel.querySelectorAll('img').length;
    app.show('other','empty');
    pending.pop()({snapshotId:'empty', node:null});
    await pause();
    const noCalls = panel.querySelector('.cm-status').textContent.includes('нет связей');
    app.hide();
    host.remove();
    return {center, label, images, noCalls};
  });
  assert.deepEqual(result, {center:'<img src=x>',label:'<img src=x>',images:0,noCalls:true});
}

/** The first Code projection must occupy one history slot, just like a snapshot view. */
async function checkViewHistory() {
  const selector = page.locator('#view-mode');
  async function committed(mode) {
    await page.waitForFunction(expected => {
      const entry = history.state;
      return entry?.route.view === expected && document.querySelector('#view-mode').value === expected
        && (expected !== 'architecture' || Boolean(entry.mapPart));
    }, mode);
  }
  for (const mode of ['centers', 'architecture', 'asgit']) {
    await selector.selectOption(mode);
    await committed(mode);
  }
  for (const mode of ['architecture', 'centers', 'asgit']) {
    await page.goBack();
    await committed(mode);
  }
  for (const mode of ['centers', 'architecture', 'asgit']) {
    await page.goForward();
    await committed(mode);
  }
  await map.locator('.cm-current').waitFor();
}

/** A delayed Code overview for this project must not commit over a newer presentation choice. */
async function checkViewRace() {
  const selector = page.locator('#view-mode');
  const before = await map.locator('.cm-current bdi').first().textContent();
  const match = '**/map-overview?*';
  let release;
  const gate = new Promise(resolve => { release = resolve; });
  await page.route(match, async route => {
    const response = await route.fetch();
    await gate;
    await route.fulfill({response});
  }, {times:1});
  const started = page.waitForRequest(match);
  await selector.selectOption('architecture');
  await started;
  try {
    await selector.selectOption('asgit');
  } finally {
    release();
  }
  await page.waitForFunction(() => !document.querySelector('#project-load-state').textContent.startsWith('Открываем'));
  assert.equal(await selector.inputValue(), 'asgit');
  assert.ok(await map.isVisible());
  await centered(before);
}

/** Verify actual text rectangles against the floating activity buttons, including the narrow footer. */
async function checkFooter() {
  for (const width of [1500, 1440, 1366, 1680, 320]) {
    await page.setViewportSize({width, height:960});
    const blocked = await map.evaluate(async panel => {
      await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
      const note = panel.querySelector('.cm-note');
      // Narrow mode scrolls the whole map. The end of the note must be reachable.
      const before = panel.scrollTop;
      panel.scrollTop = panel.scrollHeight;
      const range = document.createRange();
      range.selectNodeContents(note);
      const buttons = Array.from(document.querySelectorAll('.agent-activity-launcher button'),
        button => button.getBoundingClientRect()).filter(b => b.width && b.height);
      const hits = Array.from(range.getClientRects()).filter(r => buttons.some(b =>
        r.left < b.right && r.right > b.left && r.top < b.bottom && r.bottom > b.top));
      panel.scrollTop = before;
      return hits.length;
    });
    assert.equal(blocked, 0, 'Activity covers call-map note at ' + width + 'px');
  }
  await page.setViewportSize({width:1500, height:960});
}
