/** Accessible DOM counterpart to the canvas symbols; all captured source text remains plain text. */
export class PatternDetails {
  /** Callbacks select a visible file/raw node or request a bounded page; no callback runs source code. */
  constructor(root,{file,node,page}){this.root=root;this.actions={file,node,page};this.pages=[];}
  /** Render only the loader's current bounded sector, retaining selection outside this list. */
  render(pages){
    this.pages=pages;const fragment=document.createDocumentFragment();
    for(const file of pages){
      const section=document.createElement('details');section.className='pattern-file';section.open=fragment.childNodes.length===0;
      const summary=document.createElement('summary');summary.textContent=file.label||file.file;section.append(summary);
      section.append(this.button('Показать файл на карте',()=>this.actions.file(file.id)));
      const range=document.createElement('p');range.className='pattern-muted';
      range.textContent=`Символы ${file.nodes.length?file.offset+1:0}–${file.offset+file.nodes.length} из ${file.total}`;section.append(range);
      const list=document.createElement('div');list.className='pattern-symbol-list';
      for(const node of file.nodes)list.append(this.button(`${node.label||node.id} · ${node.kind||'символ'}`,()=>this.actions.node(node,file.id)));
      section.append(list);
      if(file.offset>0)section.append(this.button('Предыдущие символы',()=>this.actions.page(file.id,Math.max(0,file.offset-12))));
      if(file.nextOffset!==null)section.append(this.button('Следующие символы',()=>this.actions.page(file.id,file.nextOffset)));
      fragment.append(section);
    }
    this.root.replaceChildren(fragment);
  }
  /** Native buttons provide activation/focus semantics and never interpret labels as markup. */
  button(label,action){const button=document.createElement('button');button.type='button';button.textContent=String(label);button.addEventListener('click',action);return button;}
}
