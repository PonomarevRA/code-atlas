/** Проверяет, относится ли завершённая сборка к текущему выбору, включая восстановление пустой карты. */
function wantsCompletedMap(state, job, projectId) {
  // The committed map can remain A while the user is already loading B (or closing A).
  if (Object.hasOwn(state, 'requestedProjectId')) return state.requestedProjectId === projectId;
  return !job.recovery && (!state.project || state.project.id === projectId);
}

/**
 * Принимает завершение сборки без повторного открытия уже показанного снимка.
 * Активный или ещё строящийся путь остаётся на своём snapshotId до явного перехода.
 * refreshProjects и openProject проверяют актуальность сборки до публикации каталога и графа.
 */
export async function openCompletedMap({ state, job, projectId, refreshProjects, openProject,
  hasActivePath, status, isCurrent = () => true }) {
  await refreshProjects(isCurrent);
  if (!isCurrent()) return;
  if (!wantsCompletedMap(state, job, projectId)) {
    status('Индексация завершена. Проект доступен в списке.');
    return;
  }
  const latest = state.projects.find(project => project.id === projectId);
  const sameProject = () => state.project?.id === projectId;
  if (sameProject() && latest?.snapshotId && latest.snapshotId === state.graph.metadata?.snapshotId) {
    state.project = latest;
    state.pendingMapUpdate = null;
    status('Карта обновлена. Открытый снимок уже актуален.');
    return;
  }
  /** Сохраняет только ссылку на новую ревизию; старый путь никогда не получает её snapshotId. */
  function deferForPath() {
    if (!isCurrent() || !sameProject() || !hasActivePath()) return false;
    state.pendingMapUpdate = { projectId, snapshotId: latest?.snapshotId || null };
    status('Новая карта готова. Текущий путь сохранён на прежнем снимке. Нажмите «Открыть обновлённую карту», чтобы перейти.');
    return true;
  }
  if (deferForPath()) return;
  const options = job.recovery ? { viewMode: job.recoveryViewMode, algorithm: job.recoveryAlgorithm } : {};
  // Полный граф читается без snapshotId в URL. Принимаем только опубликованную ревизию.
  if (latest?.snapshotId) options.expectedSnapshotId = latest.snapshotId;
  options.isCurrent = () => isCurrent()
    && wantsCompletedMap(state, job, projectId) && !(sameProject() && hasActivePath());
  const accepted = await openProject(projectId, true, options);
  if (accepted === false) deferForPath();
}

/** Метка существующей кнопки отличает запуск индексации от принятия уже готовой карты. */
export function pendingMapUpdate(state) {
  return Boolean(state.project && state.pendingMapUpdate?.projectId === state.project.id);
}
