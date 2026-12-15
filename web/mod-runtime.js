/** Optional, explicitly activated mods decorate presentation; the host owns facts and navigation. */
import { requestJson } from './bounded-request.js';
import { extensionWorkspaceDescriptor } from './extension-workspace-id.js';
let enabled = [], decorators = [], workspaces = [], currentSession = null;
export const modErrors = [];
/** Keep hook input small, immutable and detached from snapshot/source objects. */
function facts(node) {
  return Object.freeze({id:node.definitionId || node.readTargetId || node.sourceOwnerId || node.id, visualId:node.id, label:node.label, kind:node.kind,
    file:node.file, line:node.line, comment:node.comment || node.condition || '',
    health:Object.freeze({...node.health && {score:node.health.score, documentationScore:node.health.documentationScore,level:node.health.level}}),
    complexity:Object.freeze({...node.complexity && {score:node.complexity.score,maxNestingDepth:node.complexity.maxNestingDepth}})});
}
/** Release consumers before dependencies, even when one cleanup fails. */
function releaseMods(callbacks) {
  while (callbacks.length) {
    const cleanup = callbacks.pop();
    try {
      // pagehide cannot await promises, but failures must not escape as unhandled rejections.
      const session = currentSession;
      const result = cleanup();
      if (result?.then) Promise.resolve(result).catch(error => {
        if (currentSession === session) modErrors.push(String(error).slice(0, 300));
      });
    } catch (error) {
      modErrors.push(String(error).slice(0, 300));
    }
  }
}

/** Stop waiting even if import() or an older mod ignores the abort signal. */
async function untilCancelled(start, signal) {
  if (signal.aborted) return null;
  let stop;
  const cancelled = new Promise(resolve => { stop = () => resolve(null); });
  signal.addEventListener('abort', stop, { once: true });
  try {
    return await Promise.race([start(), cancelled]);
  } finally {
    signal.removeEventListener('abort', stop);
  }
}

/** Keep hooks private until activation succeeds. Staged disposers are live immediately. */
async function activateFrontend(item, importer, session) {
  const { signal } = session.controller;
  const asset = item.manifest.frontend.split('/').map(encodeURIComponent).join('/');
  const url = `/api/mods/${encodeURIComponent(item.id)}/assets/${item.fingerprint}/${asset}`;
  const module = await untilCancelled(() => importer(url), signal);
  if (signal.aborted) return;
  if (typeof module?.activate !== 'function') throw new Error('Mod must export activate(api)');
  const staged = { decorators: [], workspaces: new Map(), cleanups: [] };
  const lifetime = new AbortController();
  /** A failed activation must not keep background requests alive until the next reload. */
  function release() {
    lifetime.abort();
    releaseMods(staged.cleanups);
  }
  let accepting = true;
  /** Every hook shares the same registration window, even across awaited setup. */
  function assertActive() {
    if (!accepting || signal.aborted) throw new Error('Mod hooks can only be registered during activation');
  }
  const api = Object.freeze({
    apiVersion: 1, modId: item.id, signal: lifetime.signal,
    registerCardDecorator(callback) {
      assertActive();
      if (typeof callback !== 'function' || staged.decorators.length >= 8) throw new Error('Invalid/too many card hooks');
      staged.decorators.push({ id: item.id, callback });
    },
    registerWorkspace(input) {
      assertActive();
      const descriptor = extensionWorkspaceDescriptor(item.id, input);
      if (staged.workspaces.has(descriptor.id) || staged.workspaces.size >= 8) throw new Error('Duplicate or too many workspaces');
      staged.workspaces.set(descriptor.id, descriptor);
    },
    onDispose(callback) {
      assertActive();
      if (typeof callback !== 'function' || staged.cleanups.length >= 8) throw new Error('Invalid/too many disposal hooks');
      staged.cleanups.push(callback);
    },
  });
  session.cleanups.push(release);
  try {
    await untilCancelled(() => {
      const result = module.activate(api);
      if (!result?.then) accepting = false;
      return result;
    }, signal);
    if (signal.aborted) return;
    decorators.push(...staged.decorators);
    workspaces.push(...staged.workspaces.values());
  } catch (error) {
    accepting = false;
    // Activation is sequential. Drop the failed mod's staged registrations immediately.
    if (!signal.aborted) session.cleanups.pop();
    release();
    throw error;
  } finally {
    accepting = false;
  }
}

/** Return only workspaces from explicitly enabled, successfully activated frontend mods. */
export function modWorkspaces() { return [...workspaces]; }

/** Retire the previous catalogue before fetching. Safe mode never imports executable assets. */
export async function loadMods({fetcher, importer=url=>import(url), safe=false}={}) {
  const previous = currentSession;
  const session = {controller: new AbortController(), cleanups: []};
  const {signal} = session.controller;
  currentSession = session;
  modErrors.length = 0;
  enabled = []; decorators = []; workspaces = [];
  if (previous) {
    previous.controller.abort();
    releaseMods(previous.cleanups);
  }
  if (safe || signal.aborted) return [];
  let result;
  try {
    result = await requestJson('/api/mods', {signal}, {fetcher, timeoutMs: 5000});
  } catch (error) {
    if (signal.aborted) return [];
    throw error;
  }
  if (signal.aborted) return [];
  const pending = result.mods.filter(item => item.enabled).sort((a,b) => a.id.localeCompare(b.id));
  const attempted = new Set(), active = new Set();
  while (pending.length) {
    const index = pending.findIndex(item => (item.manifest.requires || []).every(id => attempted.has(id)));
    if (index < 0) {
      modErrors.push('Unresolved mod dependencies');
      break;
    }
    const [item] = pending.splice(index, 1);
    attempted.add(item.id);
    try {
      if ((item.manifest.requires || []).some(id => !active.has(id))) throw new Error('Dependency failed to activate');
      if (item.manifest.frontend) await activateFrontend(item, importer, session);
      if (signal.aborted) return [];
      enabled.push(item);
      active.add(item.id);
    } catch (error) {
      if (signal.aborted) return [];
      modErrors.push(`${item.id}: ${String(error).slice(0, 300)}`);
    }
  }
  return enabled;
}

/** Defer optional startup past first paint. A workspace route can request the same job immediately. */
export function scheduleModLoading({initialize, dispose, immediate, host = window}) {
  let frame, idle, timer, loading, closed = false;
  /** A navigation can preempt idle time or close the page before the first frame. */
  function unschedule() {
    if (frame != null) host.cancelAnimationFrame(frame);
    if (idle != null) host.cancelIdleCallback(idle);
    if (timer != null) host.clearTimeout(timer);
    frame = idle = timer = null;
  }
  /** A single promise serves bootstrap, deep links and history restoration. */
  function load() {
    if (closed) return;
    unschedule();
    loading ??= initialize(() => !closed);
    return loading;
  }
  host.addEventListener('pagehide', event => {
    if (event.persisted || closed) return;
    closed = true;
    unschedule();
    dispose();
  });
  if (immediate) load();
  else {
    frame = host.requestAnimationFrame(() => {
      frame = null;
      if (host.requestIdleCallback) idle = host.requestIdleCallback(load, {timeout: 500});
      else timer = host.setTimeout(load, 0);
    });
  }
  return load;
}

/** All Flow variants use the same appearance tokens without changing their measured geometry. */
export function applyModTheme(group) {
  for(const item of enabled) {
    const theme=item.manifest.theme;
    if(!theme) continue;
    const bodies=[...group.querySelectorAll('.flow-card-body'),...group.querySelectorAll('.topology-card-body'),...group.querySelectorAll('.mod-card-body')];
    for(const body of bodies) {
      if(theme.fill) body.setAttribute('data-mod-fill', 'true');
      if(theme.stroke) body.setAttribute('data-mod-stroke', 'true');
      for(const [token,attribute] of [['fill','fill'],['stroke','stroke'],['radius','rx'],['borderWidth','stroke-width']])
        if(theme[token]!=null) body.setAttribute(attribute,theme[token]);
    }
    for(const header of [...group.querySelectorAll('.flow-card-header'),...group.querySelectorAll('.topology-card-role-band'),...group.querySelectorAll('.mod-card-header')]) if(theme.headerFill) {
      header.setAttribute('fill',theme.headerFill); header.setAttribute('data-mod-fill', 'true');
    }
    for(const text of [...group.querySelectorAll('.flow-card-name'),...group.querySelectorAll('.topology-card-title')]) {
      if(theme.text) {
        text.setAttribute('fill',theme.text); text.setAttribute('data-mod-fill', 'true');
        for (const span of text.querySelectorAll('tspan')) {
          span.setAttribute('fill',theme.text); span.setAttribute('data-mod-fill', 'true');
        }
      }
      if(theme.fontSize) text.setAttribute('font-size',theme.fontSize);
      const rules=[];if(theme.text)rules.push(`fill:${theme.text}`);if(theme.fontSize)rules.push(`font-size:${theme.fontSize}px`);if(rules.length)text.setAttribute('style',rules.join(';'));
    }
  }
}
/** Delegate navigation to existing host actions; mods never invent node IDs or alter call edges. */
function actions(view,node,group,ready=()=>true) {
  const snapshot=facts(node);
  const perform=action=>{
    if(!ready()) throw new Error('Navigation actions are available only from event handlers');
    const selector=action==='expand'?'.path-card-expand, .node-action-inline':action==='enter'?'.node-action-enter':null;
    const control=selector && group.querySelector(selector);
    if(control?.dispatchEvent) {control.dispatchEvent(new MouseEvent('click',{bubbles:true}));return;}
    if(action==='source') (view.onPathSource || view.onInlineSource)?.(snapshot.id,view.getSourceNode?.(snapshot.id)?.line || node.definitionLine || node.line);
    else if(action==='select') view.onSelect?.(snapshot.id);
    else if(action==='isolate') view.modIsolate?.(snapshot.id);
    else if(action==='expand') view.onToggleBlock?.(node.id);
    else if(action==='enter') view.onEnterBlock?.(node.id);
  };
  return Object.freeze(Object.fromEntries(['source','select','isolate','expand','enter'].map(name=>[name,()=>perform(name)])));
}
/** Hook overlays are committed only after successful rendering; a failed hook leaves the host card intact. */
export function decorateModCard(view,group,node,bounds) {
  if(!enabled.length || !node || (node.transition && !node.compactRow)) return;
  applyModTheme(group);
  const snapshot=facts(node), navigation=actions(view,node,group);
  for(const decorator of decorators) {
    const overlay=document.createElementNS('http://www.w3.org/2000/svg','g');
    overlay.setAttribute('class','atlas-mod-overlay');overlay.setAttribute('data-mod-id',decorator.id);
    let ready=false;
    try {
      const result=decorator.callback(Object.freeze({node:snapshot,overlay,bounds:Object.freeze({...bounds}),actions:actions(view,node,group,()=>ready)}));
      if(result?.then) {Promise.resolve(result).catch(()=>{});throw new Error('Card decorators must be synchronous');}
      ready=true;group.append(overlay);
    }
    catch(error) {modErrors.push(`${decorator.id}: ${String(error).slice(0,300)}`); if(modErrors.length>20) modErrors.shift();}
  }
  const behavior=enabled.map(item=>item.manifest.behavior?.doubleClick).filter(Boolean).at(-1);
  if(behavior) group.addEventListener('dblclick',event=>{
    if(event.target.closest?.('[data-node-action], .path-card-source, .path-card-expand')) return;
    event.preventDefault();event.stopPropagation();navigation[behavior]?.();
  });
}
