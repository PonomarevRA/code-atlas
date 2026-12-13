/** Real Atlas HTTP, local prebuilt managed reader, temporary storage and an isolated browser. */
import assert from 'node:assert/strict';
const { chromium } = await import(process.env.ATLAS_PLAYWRIGHT_MODULE);
const origin = process.env.ATLAS_BROWSER_ORIGIN;
assert.match(origin, /^http:\/\/127\.0\.0\.1:\d+$/);
const browser = await chromium.launch({ executablePath: process.env.ATLAS_TEST_CHROMIUM });
const page = await browser.newPage();
const errors = [], matches = [];
page.on('pageerror', error => errors.push(error.message));
page.on('response', async response => {
  if (response.url().endsWith('/api/artifacts/node')) matches.push(...(await response.json()).links);
});

/** Wait for terminal UI feedback, keeping the server diagnostic when the worker rejects input. */
async function waitForJob(expected) {
  await page.waitForFunction(() => /Файл добавлен\.|Код подготовлен\.|ошибка|отменен/i.test(document.querySelector('#job').textContent),
    null, { timeout: 50000 });
  assert.match(await page.textContent('#job'), expected);
}
try {
  const url = new URL('/artifacts.html', origin);
  url.search = new URLSearchParams({ projectId: process.env.ATLAS_FIXTURE_PROJECT, snapshotId: 'first', nodeId: 'first' });
  await page.goto(url.href);
  await page.waitForSelector('#binary');
  await page.setInputFiles('#binary', process.env.ATLAS_FIXTURE_DLL);
  await page.setInputFiles('#pdb', process.env.ATLAS_FIXTURE_DLL.replace(/\.dll$/, '.pdb'));
  await page.click('#add');
  await waitForJob(/добавлен/);
  await page.waitForSelector('#results button');
  assert.equal(JSON.parse(await page.textContent('#metadata')).metadata.pdb, 'matched');
  await page.click('#matches button:text("SelectMethods")');
  await page.click('#prepare');
  await waitForJob(/подготовлен/);
  await page.waitForSelector('#code');
  await page.selectOption('#view', 'il');
  await page.waitForSelector('#code:text("IL_0000")');
  await page.selectOption('#view', 'csharp');
  await page.waitForSelector('#code:text("SelectMethods")');
  assert.equal(matches.length, 2);
  assert.ok(matches.every(m => m.status === 'matched' && m.file === 'Program.cs' && m.symbolId === matches[0].symbolId));
  assert.deepEqual(errors, []);
  console.log('Managed DLL + Portable PDB, IL, C# PASS', matches[0].file, matches[0].line, matches[0].status);
} catch (error) {
  console.error(await page.textContent('#error'), await page.textContent('#job'), await page.textContent('#matches'), errors);
  throw error;
} finally {
  await browser.close();
}
