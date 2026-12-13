import { requestJson } from './bounded-request.js';

/** Resolve exactly one catalog. Never replace a project or a checkout with a standalone catalog. */
export function artifactScope(params) {
  const keys = ['projectId', 'sessionId', 'catalogId'].filter(key => params.has(key));
  if (keys.length > 1 || (keys.length && !params.get(keys[0]))) throw Error('Укажите один каталог артефактов.');
  if (keys.length) return { [keys[0]]: params.get(keys[0]) };
  const key = 'atlas-standalone-artifacts';
  let catalogId;
  try { catalogId = localStorage.getItem(key); } catch { /* The URL retains the ID without storage. */ }
  if (!/^[a-f0-9]{32}$/.test(catalogId)) {
    catalogId = crypto.randomUUID().replaceAll('-', '');
    try { localStorage.setItem(key, catalogId); } catch { /* Storage is optional. */ }
  }
  history.replaceState(null, '', '?catalogId=' + catalogId);
  return { catalogId };
}

/** Bind every call to the original owner. Server errors remain untrusted text. */
export function artifactClient(scope) {
  return async (action, data = {}, signal) => {
    return requestJson('/api/artifacts/' + action, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ...data, ...scope }), signal, redirect: 'error', mode: 'same-origin',
    }, { activity: action === 'job' ? false : 'Артефакты сборки' });
  };
}

/** Use the browser encoder to avoid per-byte string copies for binary files. */
async function encodeFile(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.addEventListener('load', () => resolve(reader.result.split(',')[1]));
    reader.addEventListener('error', () => reject(Error('Не удалось прочитать файл. Выберите его повторно.')));
    reader.readAsDataURL(file);
  });
}

/** Only an explicit form submission may read local bytes. Never send local paths. */
export async function uploadPayload(file, pdb, run) {
  if (!file?.size || pdb?.size === 0) throw Error('Выберите непустой файл.');
  if (file.size + (pdb?.size || 0) > 16 * 1024 * 1024) throw Error('Суммарный размер файлов превышает 16 МиБ.');
  const payload = { fileName: file.name, contentBase64: await encodeFile(file) };
  if (pdb) payload.pdbBase64 = await encodeFile(pdb);
  if (run.trim()) payload.runId = run.trim();
  return payload;
}

/** One poll in flight. A cancellation supersedes the last poll even if that response arrives later. */
export function watchArtifactJob(request, update, finish, interrupted) {
  let timer, sequence = 0, jobId;
  /** Recover from transient poll errors without leaving a missing job permanently busy. */
  async function check(action, body = { jobId }) {
    const current = ++sequence;
    clearTimeout(timer);
    try {
      const job = await request(action, body);
      if (sequence !== current) return;
      jobId = job.jobId || jobId;
      if (job.status === 'running' || job.status === 'queued') {
        if (!jobId) throw Error('Atlas не вернул идентификатор задачи.');
        update(job);
        timer = setTimeout(() => check('job'), 750);
      } else {
        jobId = null;
        finish(job);
      }
    } catch (error) {
      if (sequence !== current) return;
      if ([403, 404, 410].includes(error.status)) jobId = null;
      interrupted(error, !!jobId);
    }
  }
  return {
    start: check,
    resume: () => check('job'),
    cancel: () => check('cancel'),
  };
}
