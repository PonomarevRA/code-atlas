/** Native buttons and the search field use the Harness document instead of a second application shell. */
export function createButton({ label, onClick }) {
  const button = document.createElement('button')
  button.type = 'button'
  button.textContent = label
  button.addEventListener('click', onClick)
  return button
}

/** One labelled input in the card's own shadow root. */
export function createField({ id, type, label, placeholder }) {
  const field = document.createElement('div')
  field.className = 'ag-field'
  const caption = document.createElement('label')
  caption.className = 'ag-field__label'
  caption.htmlFor = id
  caption.textContent = label
  const input = document.createElement('input')
  Object.assign(input, { id, type, placeholder })
  field.append(caption, input)
  return field
}

/** Reconstruct the first page from tool data so opening a transcript never initiates a request. */
export function firstPage(data) {
  const symbols = new Map(data.nodes.map(node => [node.id, node]))
  const node = symbols.get(data.rootId)
  const page = { snapshotId: data.snapshotId, analysisStatus: data.analysisStatus, pageSize: 6, node, starts: [node] }
  for (const side of ['incoming', 'outgoing']) {
    const items = []
    for (const edge of data.edges) {
      const { from, to, count, extracted, inferred, expandable } = edge
      const incoming = side === 'incoming'
      if ((incoming ? to : from) !== node.id) continue
      const other = symbols.get(incoming ? from : to)
      if (other) items.push({ ...other, count, extracted, inferred, expandable })
    }
    const { total, offset } = data.pages[side]
    page[side] = { total, offset, items }
  }
  return page
}

/** Mount the Atlas controller and styles in isolation, keeping keyboard shortcuts inside this card. */
export function mountWorkspace(host, data, rpc, source) {
  const shadow = host.shadowRoot || host.attachShadow({ mode: 'open' })
  const style = document.createElement('style')
  style.textContent = mapStyles
  const frame = document.createElement('div')
  frame.className = 'canvas-wrap'
  // Only the constant section packaged from Atlas index.html is parsed here.
  // User paths, symbol names and RPC results are written through DOM textContent.
  frame.innerHTML = mapMarkup
  shadow.replaceChildren(style, frame)
  const panel = frame.querySelector('#call-map')
  let initial = firstPage(data)
  /** The controller supplies a relative route. Forward only its search and paging parameters. */
  async function request(route, _, { signal }) {
    if (initial) {
      const page = initial
      initial = null
      return page
    }
    const query = new URLSearchParams(route.split('?')[1])
    query.delete('snapshotId')
    const payload = { view: data.viewId, params: Object.fromEntries(query) }
    const reply = await rpc.call('/code-atlas', 'calls', payload, signal)
    if (!reply.ok) throw new Error('Карта недоступна. Повторите atlas_calls для текущей папки.')
    return reply.value
  }
  const map = createCallMap(panel, request, source, shadow)
  map.show(data.projectId, data.snapshotId)
  return () => {
    map.hide()
    shadow.replaceChildren()
  }
}
