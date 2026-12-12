/** Own the registered workspaces, their navigation entries and the single mounted extension view. */
export function createExtensionWorkspaces({
  workspace, rail, surface, createEntry, coreButton, defaultFocus, onNavigate, onError,
  onOpen, onChange, getScope,
}) {
  const document = workspace.ownerDocument;
  const heading = surface.querySelector('h2');
  const content = surface.querySelector('[data-extension-content]');
  const entries = new Map();
  let active = null;

  /** Dispose after revoking the signal so late async work cannot own the mounted surface. */
  function release(previous) {
    if (!previous) return;
    previous.controller.abort();
    try { previous.dispose?.(); }
    catch (error) { onError(previous.descriptor.id, error); }
  }

  /** Paint states from the selected route and leave the underlying map mounted. */
  function sync() {
    const id = active?.descriptor.id;
    workspace.toggleAttribute('data-extension-workspace', Boolean(id));
    surface.hidden = !id;
    coreButton.hidden = !id;
    rail.hidden = !entries.size;
    for (const [key, { button }] of entries) {
      button.classList.toggle('activity-active', key === id);
      if (key === id) button.setAttribute('aria-current', 'page');
      else button.removeAttribute('aria-current');
    }
  }

  /** Keep the active view usable when a destination cannot be mounted. */
  function show(id, { focus = false } = {}) {
    if (active?.descriptor.id === id || (!active && id === null)) return true;
    const previous = active;
    const containedFocus = previous && surface.contains(document.activeElement);
    if (id === null) {
      active = null;
      sync();
      content.replaceChildren();
      onChange?.(null);
      if (focus || containedFocus) defaultFocus.focus({ preventScroll: true });
      release(previous);
      return true;
    }
    const descriptor = entries.get(id)?.descriptor;
    if (!descriptor) return false;
    const controller = new document.defaultView.AbortController();
    let view;
    try {
      view = descriptor.mount({ document, signal: controller.signal, getScope });
      if (view?.then) {
        Promise.resolve(view).catch(() => {});
        throw new TypeError('Workspace mount must return synchronously');
      }
      if (view?.element?.nodeType !== 1 || view.element.ownerDocument !== document ||
          view.element.parentNode || view.element.contains(surface) ||
          (view.dispose !== undefined && typeof view.dispose !== 'function')) {
        throw new TypeError('Workspace mount must return a detached element and optional dispose');
      }
    } catch (error) {
      controller.abort();
      onError(id, error);
      return false;
    }
    active = { descriptor, controller, dispose: view.dispose?.bind(view) };
    heading.textContent = descriptor.label;
    content.replaceChildren(view.element);
    sync();
    onChange?.(id);
    onOpen?.();
    if (focus || containedFocus) heading.focus({ preventScroll: true });
    release(previous);
    return true;
  }

  /** Reconcile a successfully activated catalogue without retaining replaced factories or buttons. */
  function replace(descriptors) {
    const next = new Map(descriptors.map(item => [item.id, item]));
    if (active && next.get(active.descriptor.id) !== active.descriptor) show(null);
    for (const [id, entry] of entries) {
      if (next.get(id) === entry.descriptor) continue;
      if (entry.button === document.activeElement) defaultFocus.focus({ preventScroll: true });
      entry.button.remove();
      entries.delete(id);
    }
    for (const descriptor of next.values()) {
      if (entries.has(descriptor.id)) continue;
      const button = createEntry(descriptor.label);
      button.dataset.workspaceEntry = descriptor.id;
      button.setAttribute('aria-controls', surface.id);
      button.addEventListener('click', () => {
        if (entries.get(descriptor.id)?.button === button) onNavigate(descriptor.id);
      });
      entries.set(descriptor.id, { descriptor, button });
      rail.append(button);
    }
    sync();
  }

  const openMap = () => onNavigate(null);
  coreButton.addEventListener('click', openMap);
  sync();
  return {
    show, replace,
    get activeId() { return active?.descriptor.id ?? null; },
    dispose() {
      coreButton.removeEventListener('click', openMap);
      replace([]);
    },
  };
}
