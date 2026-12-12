/** Debounced, cancellable and bounded metadata reads for the current visible file sector. */
export class SectorLoader {
  /**
   * request follows requestJson; callbacks receive only this scope's current pages/error/loading state.
   * Cache at most 32 pages and 4 MiB of JSON metadata; no file bodies or descriptions are prefetched.
   */
  constructor(request,{changed=()=>{},failed=()=>{},busy=()=>{}}={}){
    this.request=request;this.changed=changed;this.failed=failed;this.busy=busy;this.generation=0;this.cache=new Map();this.bytes=0;this.pages=[];this.currentKey='';
  }
  /** Replace the scene identity; an obsolete response cannot populate the new scene's cache. */
  reset(scope){this.cancel();this.scope=scope;this.cache.clear();this.bytes=0;this.pages=[];this.currentKey='';}
  /** Abort timer/network work without implying a backend rollback. */
  cancel(){this.generation++;clearTimeout(this.timer);this.controller?.abort();this.controller=null;this.busy(false);}
  /** Forget active-sector details on zoom-out while preserving the bounded same-scene metadata cache. */
  hide(){this.cancel();this.currentKey='';this.pages=[];this.changed(this.pages);}
  /** Request metadata only for the supplied visible IDs; repeated unchanged sectors issue no request. */
  select(fileIds,{offset=0,immediate=false}={}){
    const ids=Array.from(new Set(fileIds)).slice(0,12),key=JSON.stringify([ids,offset]);
    if(!ids.length){this.hide();return;}
    if(key===this.currentKey)return;
    this.cancel();this.currentKey=key;const generation=this.generation;
    this.pages=[];const missing=[];
    for(const id of ids){const cached=this.cache.get(id+':'+offset);if(cached){this.cache.delete(id+':'+offset);this.cache.set(id+':'+offset,cached);this.pages.push(cached.page);}else missing.push(id);}
    this.changed(this.pages);
    if(!missing.length)return;
    this.busy(true);this.timer=setTimeout(()=>this.load(missing,offset,generation),immediate?0:180);
  }
  /** Validate and commit one bounded batch after both network and JSON complete for the same generation. */
  async load(ids,offset,generation){
    const scope=this.scope,controller=new AbortController();this.controller=controller;
    try{
      const data=await this.request(`/api/projects/${encodeURIComponent(scope.projectId)}/pattern-sector`,{method:'POST',headers:{'Content-Type':'application/json'},signal:controller.signal,body:JSON.stringify({snapshotId:scope.snapshotId,sceneToken:scope.sceneToken,fileIds:ids,offset})});
      if(generation!==this.generation||controller.signal.aborted||scope!==this.scope)return;
      if(data?.snapshotId!==scope.snapshotId||data.sceneToken!==scope.sceneToken||!Array.isArray(data.files)||data.files.length>12)throw Error('Сектор не соответствует текущему снимку.');
      const requested=new Set(ids),received=new Set();
      for(const page of data.files){
        if(!requested.has(page.id)||received.has(page.id)||page.offset!==offset||!Array.isArray(page.nodes)||page.nodes.length>12||!Number.isSafeInteger(page.total)||page.total<0||page.nodes.some(node=>typeof node?.id!=='string'||typeof node?.file!=='string'))throw Error('Сервер вернул неполные детали сектора.');
        received.add(page.id);
      }
      if(received.size!==requested.size)throw Error('Сервер пропустил файл сектора.');
      for(const page of data.files){
        const key=page.id+':'+offset,size=new TextEncoder().encode(JSON.stringify(page)).byteLength,previous=this.cache.get(key);
        if(previous)this.bytes-=previous.bytes;this.cache.delete(key);this.cache.set(key,{page,bytes:size});this.bytes+=size;
        while(this.cache.size>32||this.bytes>4*1024*1024){const first=this.cache.keys().next().value;this.bytes-=this.cache.get(first).bytes;this.cache.delete(first);}
      }
      this.pages=[...this.pages,...data.files];this.changed(this.pages);
    }catch(error){if(generation===this.generation&&!controller.signal.aborted){this.currentKey='';this.failed(error);}}
    finally{if(generation===this.generation){this.controller=null;this.busy(false);}}
  }
  /** Explicit page/retry reads stay bounded and use the same cancellation/snapshot fence. */
  readFile(fileId,offset=0){this.currentKey='';this.select([fileId],{offset,immediate:true});}
  /** Release all in-memory and network ownership when leaving the map. */
  dispose(){this.cancel();this.cache.clear();this.pages=[];this.bytes=0;this.scope=null;}
}
