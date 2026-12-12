/** Select captured files from exact geometry; proximity is a navigation hypothesis, never a code score. */
export function selectHighlight(data,density,target,mode='small'){
  if(!target)return null;
  const primary=target.fileIndex,project=target.projectIndex??data.files[primary]?.g;
  if(project===undefined)return null;
  const members=new Set(),core=new Set();
  if(target.projectIndex!==undefined||mode==='project'){
    mode='project';for(let i=0;i<data.files.length;i++)if(data.files[i].g===project)members.add(i);
  }else if(mode==='neighbors'){
    members.add(primary);core.add(primary);
    for(const [from,to] of data.edges){if(from===primary)members.add(to);if(to===primary)members.add(from);}
  }else{
    mode='small';const local=density.result.small||density.result,id=local.membership[primary];
    if(id>=0)for(const index of local.groups[id].members)members.add(index);
    else members.add(primary); // Noise is still a selectable file, not a hidden empty selection.
  }
  if(mode!=='neighbors')for(const index of members)core.add(index);
  return {mode,members,core,primary,project,step:density.step};
}

/** Distinguish internal focus links, outgoing context and unrelated background without creating edges. */
export function edgeRole(edge,highlight){
  if(!highlight)return 0;
  const [from,to]=edge,a=highlight.members.has(from),b=highlight.members.has(to);
  if(highlight.mode==='neighbors')return from===highlight.primary||to===highlight.primary?2:a||b?1:0;
  return a&&b?2:a||b?1:0;
}

/** Spend the existing drawing budget on selected links first; paint context below the selected paths. */
export function planEdges(edges,highlight,limit=4000){
  if(!highlight)return {indices:Array.from({length:Math.min(limit,edges.length)},(_,i)=>i),selected:0,totalSelected:0};
  const selected=[],context=[],background=[];let totalSelected=0;
  for(let i=0;i<edges.length;i++){
    const role=edgeRole(edges[i],highlight);
    if(role===2){totalSelected++;if(selected.length<limit)selected.push(i);}
    else if(role===1){if(context.length<limit)context.push(i);}
    else if(background.length<limit)background.push(i);
  }
  const remaining=limit-selected.length,contextCount=Math.min(remaining,context.length);
  return {indices:[...background.slice(0,remaining-contextCount),...context.slice(0,contextCount),...selected],selected:selected.length,totalSelected};
}
