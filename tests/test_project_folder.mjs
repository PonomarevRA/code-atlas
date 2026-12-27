/** Изолированная форма с настоящим контроллером и обработчиком отправки из app.js. */
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { LocalProjectPicker } from '../web/project-picker.js';

const catalog = [
  { id: 'one', path: '/one', includeExcel: true }, { id: 'two', path: '/two' },
  { id: 'plain', path: '/tmp/Revenue', includeExcel: false },
  { id: 'space', path: '/tmp/Revenue ', includeExcel: true },
];
const source = await readFile(new URL('../web/app.js', import.meta.url), 'utf8');
const submit = source.slice(source.indexOf("$('project-form').addEventListener('submit'"),
  source.indexOf("$('projects').addEventListener('change'"));

/** События выбора не заменяют браузерный сценарий с доверенным кликом по кнопке. */
function form(report = assert.fail) {
  const nodes = new Map();
  const $ = id => {
    if (!nodes.has(id)) nodes.set(id, Object.assign(new EventTarget(), {
      value: '', open: false, checked: false, focus() {}, scrollIntoView() {},
    }));
    return nodes.get(id);
  };
  globalThis.document = { getElementById: $ };
  const mode = $('source-mode');
  const path = $('project-path');
  const excel = $('project-excel');
  const button = $('project-browse');
  const details = $('repository-add');
  mode.value = 'local';
  const picker = new LocalProjectPicker({ projects: () => catalog, reveal() {}, report });
  picker.sync(catalog[0]);
  return {
    $, mode, path, excel, button, details, picker,
    type(value) { path.value = value; path.dispatchEvent(new Event('input')); },
    check(value) { excel.checked = value; excel.dispatchEvent(new Event('change')); },
    begin() { button.dispatchEvent(new Event('atlas-folder-open')); },
    finish(value) { button.dispatchEvent(new CustomEvent('atlas-folder-result', {detail:value})); },
  };
}

{
  const h = form();
  h.details.open = true;
  assert.equal(h.excel.checked, true);
  h.picker.sync(catalog[1]);
  assert.equal(h.path.value, '/two');
  assert.equal(h.excel.checked, false);
  assert.equal(h.details.open, true);
  h.type('/one');
  assert.equal(h.excel.checked, true);
  h.type('/two/nested');
  h.check(true);
  h.picker.sync(catalog[1]);
  h.begin();
  assert.equal(h.button.disabled, true);
  h.finish(null);
  assert.equal(h.button.disabled, false);
  assert.equal(h.path.value, '/two/nested');
  assert.equal(h.excel.checked, true);
  h.begin();
  h.type('/edited');
  h.finish('/older-choice');
  assert.equal(h.path.value, '/edited');
  h.begin();
  h.finish('/chosen folder/проект');
  assert.equal(h.path.value, '/chosen folder/проект');
  assert.equal(h.excel.checked, true);
}

{
  const h = form();
  h.mode.value = 'remote';
  h.begin();
  h.finish(null);
  assert.equal(h.mode.value, 'remote');
  assert.equal(h.details.open, false);
  h.begin();
  h.finish('/two');
  assert.equal(h.mode.value, 'local');
  assert.equal(h.details.open, true);
  assert.equal(h.excel.checked, false);
  h.begin();
  h.mode.value = 'remote';
  h.mode.dispatchEvent(new Event('change'));
  h.finish('/one');
  assert.equal(h.mode.value, 'remote');
  assert.equal(h.path.value, '/two');
}

// Браузер удалил бы CR/LF из значения поля и отправил бы путь соседней папки.
for (const lineBreak of ['\r', '\n', '\r\n']) {
  const errors = [];
  const h = form(message => errors.push(message));
  const invalid = '/tmp/Rev' + lineBreak + 'enue';
  h.begin();
  h.finish(invalid);
  assert.equal(h.path.value, '/one');
  assert.equal(h.excel.checked, true);
  assert.equal(h.button.disabled, false);
  assert.equal(h.picker.revision, 0);
  assert.match(errors[0], /перенос строки/);
  h.picker.sync({ path: invalid, includeExcel: true });
  assert.equal(h.path.value, '');
  assert.equal(h.excel.checked, false);
  assert.equal(errors.length, 2);
}

// Одинаковые на вид имена папок должны различаться и в каталоге, и в POST.
for (const project of catalog.slice(2)) {
  const h = form();
  h.type(project.path);
  assert.equal(h.excel.checked, project.includeExcel);
  h.begin();
  h.finish(project.path);
  assert.equal(h.path.value, project.path);
  assert.equal(h.excel.checked, project.includeExcel);
  let send, payload;
  h.$('project-form').addEventListener = (_, handler) => { send = handler; };
  const host = {
    $: h.$, state: { project }, projectPicker: h.picker, status: assert.fail,
    controls() {}, refreshProjects() {}, openProject() {}, watchJob() {},
    api(url, data) { payload = data; return { project }; },
  };
  new Function(...Object.keys(host), submit)(...Object.values(host));
  await send(new Event('submit'));
  assert.deepEqual(payload, { path: project.path, includeExcel: project.includeExcel });
}

// Публикация сбрасывает только отправленный черновик. Ошибка или более свежий ввод сохраняют его.
for (const outcome of ['published', 'failed', 'new-input']) {
  const h = form();
  h.details.open = true;
  h.type('/new');
  h.check(true);
  const project = { id: 'new', path: '/new', includeExcel: true };
  const state = { project: catalog[0] };
  let send;
  h.$('project-form').addEventListener = (_, handler) => { send = handler; };
  const host = {
    $: h.$, state, projectPicker: h.picker, status: assert.fail, controls() {}, refreshProjects() {},
    api(url, data) {
      assert.equal(url, '/projects');
      assert.deepEqual(data, { path: '/new', includeExcel: true });
      return { project, job: { id: 'build' } };
    },
    openProject(id) {
      assert.equal(id, project.id);
      state.project = { ...project, includeExcel: false };
      h.picker.sync(state.project);
      assert.equal(h.excel.checked, true);
    },
    watchJob(job, publish) {
      assert.equal(job.id, 'build');
      if (outcome === 'failed') return;
      if (outcome === 'new-input') h.type('/next');
      state.project = project;
      publish();
    },
  };
  new Function(...Object.keys(host), submit)(...Object.values(host));
  await send(new Event('submit'));
  h.picker.sync(catalog[1]);
  const expected = { published: '/two', failed: '/new', 'new-input': '/next' };
  assert.equal(h.details.open, outcome !== 'published');
  assert.equal(h.path.value, expected[outcome]);
  assert.equal(h.excel.checked, outcome !== 'published');
}
console.log('Project folder drafts, delayed selection, cancellation, source mode and Excel submission PASS');
