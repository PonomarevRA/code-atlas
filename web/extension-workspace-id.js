const localId = /^[a-z][a-z0-9-]{0,47}$/;
const workspaceId = /^[a-z][a-z0-9-]{0,47}\.[a-z][a-z0-9-]{0,47}$/;

/** Accept only an address in the mod namespace, independent of the active catalogue. */
export function normalizeExtensionWorkspace(value) {
  return typeof value === 'string' && value === value.trim() && workspaceId.test(value) ? value : null;
}

/** Copy bounded, inert navigation metadata while keeping the mount owned by the mod. */
export function extensionWorkspaceDescriptor(modId, { id, label, mount } = {}) {
  if (!localId.test(modId) || typeof id !== 'string' || id !== id.trim() || !localId.test(id) ||
      typeof label !== 'string' || !label.trim() || label.length > 100 || typeof mount !== 'function') {
    throw new TypeError('Workspace requires a local ID, a label of up to 100 characters and a mount function');
  }
  return Object.freeze({ id: `${modId}.${id}`, label: label.trim(), mount });
}
