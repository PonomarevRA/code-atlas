/** Exercise the real static viewer in Chromium using a private mock origin and inert files. */
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { extname, resolve } from 'node:path';

const { chromium } = await import(process.env.ATLAS_PLAYWRIGHT_MODULE);
const browser = await chromium.launch({ executablePath: process.env.ATLAS_TEST_CHROMIUM });
const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });
page.setDefaultTimeout(5000);
const schemes = JSON.parse(await readFile('web/color-schemes.json', 'utf8'));
const palette = schemes.map(scheme => {
  const values = Object.entries(scheme.tokens).map(([key, color]) => '--atlas-' + key + ':' + color);
  return ':root[data-color-scheme="' + scheme.id + '"]{' + values.join(';') + '}';
}).join('\n');
const origin = 'http://127.0.0.1:38768';
const bogus = '<img src=x onerror=alert(1)>';
const calls = [], errors = [];
let ready = false;
const first = { revision: 'r1', fileName: 'a.dll', architecture: 'x64', format: 'CLI', symbolCount: 2 };
const second = { ...first, revision: 'r2', fileName: 'a'.repeat(175) + '.class', format: 'JVM' };
const versions = [first, second];
const sample = { id: 'm1', name: 'Calc', kind: 'method', representations: ['il', 'csharp'] };
const seconds = { id: 'm2', name: bogus, kind: 'method', representations: ['bytecode'] };

/** Separate recorded write requests from every read, including browser history restoration. */
function api(action, payload) {
  calls.push({ action, payload });
  switch (action) {
    case 'list': return { artifacts: versions };
    case 'node': return { links: [{ name: 'Calc', revision: 'r1', symbolId: 'm1', status: 'candidate', reason: bogus }] };
    case 'search':
      if (payload.query === 'absent') return { symbols: [] };
      if (payload.revision === 'r2') return { symbols: [seconds] };
      if (payload.cursor) return { symbols: [{ ...sample, id: 'overload', name: 'Overload' }] };
      return { symbols: [ready ? sample : { ...sample, preparable: true, representations: [] }], nextCursor: 'page' };
    case 'read': return { text: payload.cursor ? 'end' : (payload.representation + bogus + '\n').repeat(75), nextCursor: payload.cursor ? null : 'more' };
    case 'compare': return { text: bogus, truncated: true, environment: { left: 'x64', right: 'JVM' } };
    case 'import': return { jobId: 'upload', status: 'running' };
    case 'cancel': return { jobId: 'upload', status: 'cancelled' };
    case 'prepare': return { jobId: 'prepare', status: 'queued' };
    case 'job':
      if (payload.jobId === 'prepare') ready = true;
      return { jobId: payload.jobId, status: ready ? 'completed' : 'running', revision: 'r1' };
    case 'delete': versions.splice(versions.findIndex(v => v.revision === payload.revision), 1); return { deleted: true };
    default: throw Error(action);
  }
}

page.on('pageerror', error => errors.push(error.message));
await page.route('**/*', async route => {
  const request = route.request();
  const url = new URL(request.url());
  if (url.origin !== origin) return route.abort();
  if (url.pathname.startsWith('/api/artifacts/')) {
    assert.equal(request.method(), 'POST');
    return route.fulfill({ json: api(url.pathname.split('/').pop(), request.postDataJSON()) });
  }
  if (url.pathname === '/api/color-schemes') return route.fulfill({ json: { schemes } });
  if (url.pathname === '/api/color-schemes/styles.css') return route.fulfill({ contentType: 'text/css', body: palette });
  const asset = resolve('web', '.' + url.pathname);
  assert.ok(asset.startsWith(resolve('web') + '/'));
  const types = { '.js': 'text/javascript', '.html': 'text/html', '.css': 'text/css', '.json': 'application/json' };
  const body = await readFile(asset).catch(() => null);
  return body ? route.fulfill({ contentType: types[extname(asset)], body }) : route.fulfill({ status: 404 });
});

try {
  await page.goto(origin + '/artifacts.html?projectId=p&snapshotId=s&nodeId=n');
  await page.click('#matches button');
  await page.waitForSelector('#prepare');
  assert.ok(calls.every(call => ['list', 'node', 'search'].includes(call.action)));
  await page.click('#importer summary');
  await page.setInputFiles('#binary', { name: 'test.class', mimeType: 'application/octet-stream', buffer: Buffer.from('fake') });
  await page.click('#add');
  await page.click('#cancel');
  await page.waitForSelector('#job:text("отменена")');
  assert.equal(calls.find(call => call.action === 'import').payload.contentBase64, 'ZmFrZQ==');
  await page.click('#prepare');
  await page.waitForSelector('#code:text("il")');
  await page.selectOption('#view', 'csharp');
  await page.waitForSelector('#code:text("csharp")');
  await page.locator('#code').evaluate(node => { node.scrollTop = 100; });
  await page.click('#next');
  await page.waitForSelector('#code:text("end")');
  await page.goBack();
  await page.waitForSelector('#code:text("csharp")');
  assert.equal(await page.locator('#code').evaluate(node => node.scrollTop), 100);
  await page.goForward();
  await page.waitForSelector('#code:text("end")');
  await page.click('#pin');
  await page.selectOption('#revision', 'r2');
  await page.click('#results button');
  await page.click('#compare');
  await page.waitForSelector('#diff');
  assert.equal(await page.textContent('#diff'), bogus);
  assert.equal(await page.locator('main img').count(), 0);
  assert.match(await page.textContent('#warning'), /часть/);
  const { left, right } = calls.find(call => call.action === 'compare').payload;
  assert.deepEqual(left, { revision: 'r1', symbolId: 'm1', representation: 'csharp' });
  assert.deepEqual(right, { revision: 'r2', symbolId: 'm2', representation: 'bytecode' });
  assert.equal(calls.filter(call => call.action === 'prepare').length, 1);
  await page.keyboard.press('Escape');
  assert.equal(await page.locator('#results button:focus').count(), 1);
  await page.keyboard.press('/');
  assert.equal(await page.locator('#query:focus').count(), 1);
  for (const width of [1280, 881, 880, 879, 320]) {
    await page.setViewportSize({ width, height: 850 });
    for (const scale of [100, 200]) {
      for (const theme of ['light', 'dark']) {
        const issues = await page.evaluate(async ({ scale, theme }) => {
          const root = document.documentElement;
          root.style.fontSize = scale + '%';
          root.dataset.colorScheme = theme;
          // The public design bundle omits the optional audit library.
          // Check geometry and disclosure links in the browser at each scale.
          const issues = [];
          const controls = document.querySelectorAll('main :is(button,input,select,textarea,a[href])');
          for (const control of controls) {
            if (!control.getClientRects().length || control.closest('[hidden],[inert]')) continue;
            const key = control.id || control.tagName;
            const bounds = control.getBoundingClientRect();
            if (Math.min(bounds.width, bounds.height) < 24) issues.push('Small target ' + key);
            const refs = control.getAttribute('aria-controls');
            if (refs === null) continue;
            for (const id of refs.trim().split(/\s+/)) {
              if (!document.getElementById(id)) issues.push('Broken aria-controls ' + key);
            }
          }
          for (const element of document.querySelectorAll('html,main,#workspace,#catalog,#viewer,#comparison,#reader,.row')) {
            if (element.scrollWidth > element.clientWidth + 1) issues.push('Overflow ' + (element.id || element.tagName));
          }
          return issues;
        }, { scale, theme });
        assert.deepEqual(issues, [], [width, scale, theme, JSON.stringify(issues)].join('/'));
        // Use the browser-facing accessibility tree, including implicit labels.
        const interactive = page.locator('main :is(button,input,select,textarea,a[href]):visible');
        const visible = await interactive.count();
        assert.ok(visible > 0);
        const snapshot = await page.locator('main').ariaSnapshot();
        const unnamed = snapshot.split('\n').filter(row =>
          /^\s*- (button|link|textbox|searchbox|combobox|checkbox|radio|spinbutton|slider|listbox|switch)(?:$|:| \[| "")/.test(row));
        assert.deepEqual(unnamed, [], 'Unnamed controls at ' + [width, scale, theme].join('/'));
      }
    }
  }
  await page.fill('#query', 'absent');
  await page.press('#query', 'Enter');
  await page.waitForSelector('#results:text("Нет подходящих")');
  await page.click('#catalog summary');
  await page.click('#remove');
  await page.keyboard.press('Escape');
  assert.equal(calls.filter(call => call.action === 'delete').length, 0);
  await page.click('#remove');
  await page.click('#delete');
  await page.waitForSelector('#job:text("удалена")');
  assert.equal(calls.filter(call => call.action === 'delete').length, 1);
  assert.ok(calls.every(call => call.payload.projectId === 'p' && !call.payload.catalogId));
  await page.goto(origin + '/artifacts.html');
  await page.waitForSelector('#results button');
  const catalog = new URL(page.url()).searchParams.get('catalogId');
  assert.match(catalog, /^[a-f0-9]{32}$/);
  assert.equal(calls.at(-1).payload.catalogId, catalog);
  assert.deepEqual(errors, []);
  console.log('Artifact navigation, explicit jobs, compare, keyboard, history, scope, safe output, responsive layout PASS');
} finally {
  await browser.close();
}
