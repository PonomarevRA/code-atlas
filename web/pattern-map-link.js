/** Build a same-origin mode URL from repository and snapshot scope, never from arbitrary user links. */
export function patternMapURL(project,snapshotId){
  if(!project?.id||!snapshotId)return null;
  return '/patterns.html?'+new URLSearchParams({repo:project.id,snapshot:snapshotId,name:project.name||project.label||project.id});
}

/** Mount the mode entry next to existing map settings; scope changes only update this link. */
export function bindPatternMapLink(root=document){
  const anchor=root.createElement('a');anchor.id='pattern-map-open';anchor.textContent='Узоры Тьюринга';anchor.hidden=true;
  root.getElementById('view-mode')?.after(anchor);
  return {sync(project,snapshotId,loading=false){const url=patternMapURL(project,snapshotId);anchor.hidden=!url||loading;const option=root.getElementById('display-provider')?.querySelector('option[value="patterns"]');if(option)option.disabled=!url||loading;if(url)anchor.href=url;else anchor.removeAttribute('href');}};
}
