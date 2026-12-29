/** Exercise a real PostgreSQL map without creating, updating or removing a project.
 * Set ATLAS_BROWSER_ORIGIN, ATLAS_POSTGRES_PROJECT and optional ATLAS_AUDIT_DIR.
 * The snapshot must include the PostgreSQL server sources with an indexed C call site.
 */
import assert from 'node:assert/strict';
const {chromium}=await import(process.env.ATLAS_PLAYWRIGHT_MODULE || 'playwright');
const base=new URL(process.env.ATLAS_BROWSER_ORIGIN);
const id=process.env.ATLAS_POSTGRES_PROJECT;
assert.ok(['127.0.0.1','localhost','[::1]'].includes(base.hostname) && id,'Specify a local PostgreSQL map');
const browser=await chromium.launch({headless:true,executablePath:process.env.ATLAS_TEST_CHROMIUM});
const page=await browser.newPage({viewport:{width:1440,height:920}, reducedMotion:'reduce'});
const errors=[];
page.setDefaultTimeout(30000);
page.on('pageerror',error=>errors.push(error.message));
const overview=page.locator('#project-overview'), panel=page.locator('#selection');
const guideButton=name=>overview.locator('[data-overview-action=guide-'+name+']');
const select=overview.locator('select');

/** Capture only the explicitly selected local sample when the caller requested an audit. */
async function capture(name) {
  if (process.env.ATLAS_AUDIT_DIR) await page.screenshot({path:process.env.ATLAS_AUDIT_DIR+'/'+name+'.png'});
}

/** Choose a goal using the visible Russian wording without searching by function name. */
async function choose(label) {
  await page.locator('#project-overview-open').click();
  await select.selectOption({label});
}

/** Keep one graph request pending while the user cancels or changes their destination. */
async function checkCancellation() {
  await page.goto(new URL('/?repo='+encodeURIComponent(id)+'&view=architecture&overview=open&mods=off',base).href);
  await select.selectOption({label:'Разбор SQL'});
  const status=page.locator('#status');
  const original=await status.textContent();
  let release;
  const gate=new Promise(resolve=>{release=resolve;});
  await page.route('**/graph?*',async route=>{await gate;await route.fallback();},{times:1});
  const response=page.waitForResponse(r=>r.url().includes('/graph?'));
  try {
    await guideButton('path').click();
    assert.match(await status.textContent(),/Открываем raw_parser/);
    await select.selectOption({label:'Простой SQL-запрос'});
    assert.equal(await status.textContent(),original);
    await guideButton('path').click();
    await guideButton('path').press('Escape');
    assert.equal(await status.textContent(),original);
    await choose('Разбор SQL');
    await guideButton('path').click();
    if (!await page.locator('#view-mode').isVisible()) await page.locator('[data-activity="map"]').click();
    await page.selectOption('#view-mode','asgit');
    await page.locator('#call-map .cm-current').waitFor();
    assert.doesNotMatch(await status.textContent(),/Открываем raw_parser/);
  } finally {
    release();
  }
  const graph=await response;
  assert.ok(graph.ok());
  await graph.finished();
  await page.evaluate(()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve))));
  assert.equal(await page.locator('#view-mode').inputValue(),'asgit');
  assert.ok(await page.locator('#call-map').isVisible());
}

try {
  await page.route('**/*',route=>route.request().url().startsWith(base.origin+'/') ? route.continue() : route.abort());
  await page.goto(new URL('/?repo='+encodeURIComponent(id)+'&view=centers&mods=off',base).href);
  await choose('Простой SQL-запрос');
  assert.equal(await select.locator('option').count(),6);
  await guideButton('map').click();
  await panel.locator('h2').filter({hasText:'exec_simple_query()'}).waitFor();
  await panel.locator('.key-peer').first().waitFor();
  await capture('map');
  await panel.getByRole('button',{name:'Кратчайший путь',exact:true}).click();
  await panel.locator('.key-route-option input').check();
  await panel.locator('.key-peer').filter({hasText:'pg_parse_query()'}).first().click();
  await panel.locator('.key-route-step').first().press('Enter');
  const call=panel.locator('.key-route-relation button').filter({hasText:'postgres.c:'}).first();
  await call.press('Space');
  const code=panel.locator('.key-route-excerpt code');
  await code.waitFor();
  assert.match(await code.innerText(),/pg_parse_query\(query_string\)/);
  await code.evaluate(node=>node.scrollIntoView({block:'center'}));
  await page.locator('.key-route-edge').first().waitFor();
  assert.equal(await page.locator('.key-route-node').count(),2);
  await capture('route');
  await page.keyboard.press('Escape');
  await code.waitFor({state:'hidden'});
  assert.ok(await call.evaluate(node=>node===document.activeElement));
  const target=panel.locator('.key-route-endpoint').filter({hasText:'pg_parse_query()'});
  const declaration=Number((await target.locator('span').first().innerText()).split(':').at(-1));
  const selected=page.locator('#source-viewer .source-line-selected .source-line-number').first();
  await target.locator('button').last().click();
  assert.equal(Number(await selected.innerText()),declaration);
  await page.keyboard.press('Escape');
  await choose('Разбор SQL');
  const parser=Number((await overview.locator('.overview-guide-info code').innerText()).split(':').at(-1));
  await guideButton('source').click();
  assert.equal(Number(await selected.innerText()),parser);
  await capture('source');
  await page.keyboard.press('Escape');
  await choose('Простой SQL-запрос');
  const started=Date.now();
  const result=page.waitForResponse(response=>response.url().endsWith('/execution-path'));
  await guideButton('path').click();
  const path=await (await result).json();
  assert.ok(path.limits.maxDepth<=2 && path.returnedNodes<=80);
  const title=page.locator('[data-path-toolbar=current]');
  await title.waitFor();
  assert.match(await title.innerText(),/exec_simple_query/);
  await capture('entry');
  assert.deepEqual(errors,[]);
  console.log('PostgreSQL PASS',{declaration,parser,steps:path.returnedNodes,elapsedMs:Date.now()-started});
  await checkCancellation();
  console.log('PostgreSQL cancellation PASS');

  // In code mode the very first navigation promotes a partial projection to the full graph.
  // A second click on an already loaded map would miss the cancellation regression.
  for (const action of ['path','map']) {
    const address=new URL('/?repo='+encodeURIComponent(id)+'&view=architecture&mods=off',base);
    const initial=page.waitForResponse(response=>response.url().includes('/map-overview?'));
    await page.goto(address.href);
    assert.ok((await initial).ok());
    await choose('Разбор SQL');
    const promoted=page.waitForResponse(response=>response.url().includes('/graph?'));
    await guideButton(action).click();
    assert.ok((await promoted).ok());
    await overview.waitFor({state:'hidden'});
    if (action==='path') {
      await title.waitFor();
      assert.match(await title.innerText(),/raw_parser/);
    } else {
      await page.waitForFunction(()=>document.querySelector('#project-scope-label').textContent.includes('raw_parser()'));
    }
    console.log('PostgreSQL first click PASS',action);
  }
  assert.deepEqual(errors,[]);
} finally {
  await browser.close();
}
