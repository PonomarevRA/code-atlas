/** Real map controls, persisted guide, file import, and standalone offline reader. */
import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {architectureEdgeKey} from '../web/architecture-guide.js';
import {pathToFileURL} from 'node:url';

const {chromium} = await import(process.env.ATLAS_PLAYWRIGHT_MODULE || 'playwright');
const [origin, fixturePath, directory] = process.argv.slice(2);
assert.equal(new URL(origin).hostname, '127.0.0.1');
const {projectId} = JSON.parse(await readFile(fixturePath, 'utf8'));
const args = {headless:true};
if (process.env.ATLAS_TEST_CHROMIUM) args.executablePath = process.env.ATLAS_TEST_CHROMIUM;
const browser = await chromium.launch(args);
const target = origin + '/?repo=' + projectId + '&view=architecture';

/** Select a synthetic declaration through the same entry as a real client. */
async function visit(page, name) {
  const search = page.locator('#navigation-search');
  if (!await search.isVisible()) await page.locator('[data-activity="search"]').click();
  await search.fill(name);
  await page.locator('#navigation-results .navigation-result').first().waitFor();
  await search.press('Enter');
}

/** Expose the system actions and select the map without mutating fixtures. */
async function system(page) {
  if (!await page.locator('#view-mode').isVisible()) await page.locator('[data-activity="map"]').click();
  if (await page.locator('#view-mode').inputValue() !== 'system') {
    await page.locator('#view-mode').selectOption('system');
  }
  await page.locator('#architecture-save-view:not([disabled])').waitFor();
}

/** Download the validated artifact emitted through the actual reader controls. */
async function download(page, format, name) {
  const pending = page.waitForEvent('download');
  await page.locator('#architecture-download-' + format).click();
  const file = await pending;
  await file.saveAs(directory + '/' + name);
}

try {
  const context = await browser.newContext({viewport:{width:1440,height:920},acceptDownloads:true,reducedMotion:'reduce'});
  const page = await context.newPage();
  const exceptions = [];
  page.on('pageerror', error => exceptions.push(error.message));
  await page.goto(target);
  await page.locator('#project-name').waitFor();
  for (const name of ['Produce','Consume','Query']) await visit(page,name);
  await system(page);
  const initialCamera = await page.locator('#viewport').getAttribute('transform');
  await page.locator('#zoom-in').click();
  await page.locator('#graph').focus();
  await page.locator('#graph').press('ArrowRight');
  const camera = await page.locator('#viewport').getAttribute('transform');
  assert.notEqual(camera,initialCamera);
  const edge = page.locator('#viewport .system-edge[aria-label*="publishes"]').first();
  await edge.focus();
  await edge.press('Enter');
  const opener = page.getByRole('button',{name:'Пройти от этой связи'});
  await opener.click();
  const guide = page.getByRole('region',{name:'Пошаговый разбор связей'});
  await guide.getByRole('button',{name:/consumes/}).click();
  await guide.getByRole('heading',{name:/consumes/}).waitFor();
  const stored = await page.evaluate(() => JSON.parse(localStorage.getItem('atlas.saved-architecture-v1') || '[]'));
  assert.equal(stored[0]?.view?.route?.length,2,JSON.stringify({status:await page.locator('#architecture-saved-status').innerText(),entries:stored.length}));

  const readyAfterRefresh = page.waitForResponse(response =>
    response.url().includes('/api/projects/' + projectId + '/overview?') && response.ok());
  await page.reload();
  await readyAfterRefresh;
  await page.locator('#project-name').filter({hasText:/project/i}).waitFor();
  await system(page);
  await guide.getByRole('heading',{name:/consumes/}).waitFor({timeout:10000}).catch(async error => {
    throw new Error('Resume failed: ' + JSON.stringify({
      status:await page.locator('#architecture-saved-status').innerText(),
      mode:await page.locator('#view-mode').inputValue(),
      map:await page.locator('#graph-stats').textContent(),
      selection:await page.locator('#selection').textContent(),
      drawer:await page.locator('#workspace-right').getAttribute('aria-hidden'),
      started:stored[0]?.view.startKeys.length,
      storedRoute:stored[0]?.view.route,
      lookup:await page.evaluate(async id => {
        const api = await import('/architecture-saved-model.js');
        return Boolean(api.getSavedArchitecture(localStorage,id));
      },projectId),
      errors:exceptions,
    }),{cause:error});
  });
  assert.match(await page.locator('#architecture-saved-status').innerText(),/восстановлена/);
  assert.equal(await page.locator('#viewport').getAttribute('transform'),camera);

  await page.locator('#architecture-save-view').click();
  const reader = page.frameLocator('#architecture-saved-reader');
  await reader.getByText(/Шаг 2\./).waitFor();
  await download(page,'view','saved.json');
  await download(page,'html','saved.html');
  const json = await readFile(directory + '/saved.json','utf8');
  const html = await readFile(directory + '/saved.html','utf8');
  for (const output of [json,html]) assert.doesNotMatch(output,/HTTP_SECRET|QUERY_SECRET|SQL_SECRET|public void Consume/);
  const data = JSON.parse(json);
  assert.equal(data.route.length,2);
  assert.ok(data.scene.nodes.length);
  await page.locator('#architecture-saved-close').click();
  await page.locator('#architecture-open-view').click();
  await page.locator('#architecture-import-view').setInputFiles(directory + '/saved.json');
  await reader.getByText(/Шаг 2\./).waitFor();
  await reader.getByText(/Порядок выполнения неизвестен/).waitFor();
  await reader.locator('.scenario-chapter[open]').getByText('Асинхронная передача').waitFor();
  const sources = page.locator('#architecture-saved-sources');
  await sources.getByText(/Flow.cs:7.*исходник недоступен/).waitFor();
  await page.locator('#architecture-saved-close').click();
  // Reload restores the architecture before raw declarations load. Load an exact local raw anchor.
  await visit(page,'Consume');
  await system(page);
  await page.locator('#architecture-open-view').click();
  await sources.getByRole('button',{name:/Открыть Flow.cs:7/}).click();
  await page.waitForFunction(() =>
    document.querySelector('#source-viewer [data-source="code"]')?.textContent.includes('public void Consume()'));

  await page.locator('#source-viewer [data-source="close"]').click();
  const direct = data.graph.edges.find(edge => edge.relation === 'requests' && edge.evidence.some(item => item.line === 9));
  assert.ok(direct, 'fixture includes a source-backed direct HTTP relationship');
  const key = architectureEdgeKey(direct);
  const selectedDirect = {...data,route:[key],startKeys:[key]};
  await page.locator('#architecture-open-view').click();
  await page.locator('#architecture-import-view').setInputFiles({
    name:'direct.json', mimeType:'application/json', buffer:Buffer.from(JSON.stringify(selectedDirect)),
  });
  await reader.locator('.scenario-chapter[open]').getByText('Прямой вызов').waitFor();
  await reader.getByText(/Возможность исключения неизвестна/).waitFor();
  await download(page,'html','direct.html');

  // Architecture capture does not infer exception relations. Exercise an explicit
  // source-backed exception supplied by a portable fixture at the same anchor.
  const handler = {
    id:'fixture-catches', source:direct.target, target:direct.source, relation:'catches',
    evidence:[{file:'Errors.cs',line:19,repositoryId:projectId}],
  };
  const exceptionFixture = {
    ...selectedDirect, route:[key,architectureEdgeKey(handler)],
    graph:{...selectedDirect.graph,edges:[...selectedDirect.graph.edges,handler]},
  };
  await page.locator('#architecture-import-view').setInputFiles({
    name:'exception.json', mimeType:'application/json', buffer:Buffer.from(JSON.stringify(exceptionFixture)),
  });
  await reader.locator('.scenario-chapter[open]').getByText('Связь обработки исключения').waitFor();
  await download(page,'html','exception.html');

  const offline = await browser.newContext({offline:true,viewport:{width:320,height:900}});
  const portable = await offline.newPage();
  const network = [];
  portable.on('request',request=>{ if (/^https?:/.test(request.url())) network.push(request.url()); });
  await portable.goto(pathToFileURL(directory + '/saved.html').href);
  await portable.getByText('Текущий шаг').waitFor();
  await portable.locator('svg').waitFor();
  await portable.evaluate(()=>{document.documentElement.style.fontSize='200%';});
  const width = await portable.evaluate(()=>({visible:innerWidth,full:document.documentElement.scrollWidth}));
  assert.ok(width.full <= width.visible+1,JSON.stringify(width));
  const scenario = portable.locator('.scenario > summary');
  await scenario.focus();
  await scenario.press('Enter');
  assert.equal(await portable.locator('.scenario').getAttribute('open'),null);
  await scenario.press('Space');
  assert.equal(await portable.locator('.scenario').getAttribute('open'),'');
  const firstChapter = portable.locator('.scenario-chapter').first();
  await portable.keyboard.press('Tab');
  assert.equal(await firstChapter.locator('summary').evaluate(summary => summary === document.activeElement),true);
  await portable.keyboard.press('Enter');
  assert.equal(await firstChapter.getAttribute('open'),'');
  await firstChapter.getByText(/Flow.cs:6/).waitFor();

  await portable.goto(pathToFileURL(directory + '/direct.html').href);
  await portable.locator('.scenario-chapter[open]').getByText('Прямой вызов').waitFor();
  await portable.getByText(/Порядок выполнения неизвестен/).waitFor();
  await portable.getByText(/Возможность исключения неизвестна/).waitFor();
  await portable.evaluate(()=>{document.documentElement.style.fontSize='200%';});
  assert.ok(await portable.evaluate(()=>document.documentElement.scrollWidth <= innerWidth+1));

  await portable.goto(pathToFileURL(directory + '/exception.html').href);
  await portable.locator('.scenario-chapter[open]').getByText('Связь обработки исключения').waitFor();
  await portable.getByText(/Условие, момент и результат обработки неизвестны/).waitFor();
  await portable.getByText(/Errors.cs:19/).waitFor();
  assert.deepEqual(network,[]);
  assert.deepEqual(exceptions,[]);
  console.log('P0 browser: saved exact route resumed, imported, opened local source, with keyboard/standalone direct, asynchronous and supplied exception scenarios.');
  await offline.close();
  await context.close();
} finally { await browser.close(); }
