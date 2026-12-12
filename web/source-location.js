import { requestJson } from './bounded-request.js';

/** Report that the returned source cannot corroborate the requested snapshot or evidence. */
export class SourceEvidenceMismatch extends Error {}

/** Read through the ordinary local endpoint and reject bytes outside the pinned evidence. */
export async function readSourceLocation(context, {signal, fetcher} = {}) {
  const data = await requestJson(`/api/projects/${encodeURIComponent(context.projectId)}/source`, {
    method:'POST', headers:{'Content-Type':'application/json'}, signal,
    body:JSON.stringify({nodeId:context.nodeId, snapshotId:context.snapshotId}),
  }, {fetcher});
  if (data.snapshotId !== context.snapshotId) {
    throw new SourceEvidenceMismatch('Индекс изменился. Перезагрузите карту.');
  }
  if (context.expectedSourceHash && data.sourceByteHash !== context.expectedSourceHash) {
    throw new SourceEvidenceMismatch('Байты файла отличаются от свидетельства. Обновите карту архитектуры.');
  }
  if (context.expectedFile && data.file !== context.expectedFile) {
    throw new SourceEvidenceMismatch('Файл ответа отличается от свидетельства. Обновите карту архитектуры.');
  }
  return data;
}
