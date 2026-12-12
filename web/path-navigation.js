/**
 * Передаёт карту выбранному пути и отменяет только прежние операции этого окна.
 * Вызывать после проверки доступности raw-узла. Серверная индексация не отменяется;
 * старые загрузчики обязаны проверять свой AbortSignal перед публикацией ответа.
 */
export function beginPathNavigation(state, { history, search, progressive, system } = {}) {
  history?.checkpoint({ cancelRestore: true });
  state.pendingMapLoad?.controller.abort();
  state.searchGraphLoad?.controller.abort();
  search?.cancel();
  progressive?.cancel();
  system?.cancelPending?.();
  system?.suspend?.();
  // The selected path is now the latest intent, even if another project was loading.
  if (Object.hasOwn(state, 'requestedProjectId')) state.requestedProjectId = state.project?.id || null;
  state.loading = false;
}
