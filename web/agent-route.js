import {readingProvenance} from './reading-provenance.js';

/** Whitelist relative coordinates rather than serializing arbitrary graph or source fields. */
export function routeStep({nodeId,file,line,sourceHash}) {
  if(typeof nodeId!=='string' || !nodeId || nodeId.length>1024 || /^[\/]|^[A-Za-z]:|[\x00-\x1f]/.test(nodeId) ||
     typeof file!=='string' || !file || file.length>2000 || /[:\\\x00-\x1f]/.test(file) ||
     file.split('/').some(part=>!part || part==='.' || part==='..') ||
     !Number.isSafeInteger(line) || line<1 ||
     typeof sourceHash!=='string' || !/^[a-f0-9]{64}$/.test(sourceHash))return null;
  return {nodeId,file,line,sourceHash};
}

/**
 * Track explicit selections within one path. Reading order alone does not establish a call.
 * The raw graph supplies the declaration line, the path supplies the checked file-byte hash.
 */
export function selectedRoute(previous, context, nodeId) {
  const {path,projectId,snapshotId,nodes}=context;
  if(!projectId || !snapshotId || path?.snapshotId!==snapshotId || !nodeId)return null;
  const raw=nodes.get(nodeId);
  const target=path.steps.find(item=>item.nodeId===nodeId);
  if(!raw || !target)return null;
  const evidence=readingProvenance(target);
  const file=raw.file || raw.source_file;
  if(evidence.status!=='match' || evidence.file!==file || evidence.snapshotId!==snapshotId)return null;
  const step=routeStep({nodeId,file,line:raw.line,sourceHash:evidence.capturedSourceHash});
  if(!step)return null;
  let steps=[];
  if(previous?.path===path && previous.payload.projectId===projectId && previous.payload.snapshotId===snapshotId){
    const chain=previous.payload.steps;
    const known=chain.findIndex(item=>item.nodeId===nodeId);
    if(known===chain.length-1 && chain[known].file===file && chain[known].line===step.line &&
       chain[known].sourceHash===step.sourceHash)return previous;
    if(known!==-1)steps=chain.slice(0,known);
    else if(path.edges.some(edge=>edge.source===chain.at(-1).nodeId && edge.target===nodeId &&
          edge.relation==='calls' && edge.confidence==='graph'))steps=chain.slice(-7);
  }
  steps.push(step);
  return {path,payload:{version:1,projectId,snapshotId,steps}};
}

/** Copy one compact route. If clipboard access fails, offer the exact same text for manual copy. */
export async function copyRoute(text, item, hint) {
  try{
    await globalThis.navigator.clipboard.writeText(text);
    hint.textContent='Маршрут скопирован. Передайте его агенту для сверки снимка.';
  }catch{
    hint.textContent='Нет доступа к буферу. Скопируйте координаты вручную.';
    const fallback=item.ownerDocument.createElement('textarea');
    fallback.setAttribute('aria-label','Координаты маршрута для агента');
    fallback.readOnly=true;
    fallback.value=text;
    item.querySelector?.('textarea')?.remove();
    item.append(fallback);
  }
}
