/** Register one self-contained client module with Harness's own React instance. */
export function loadClient(loader, drawLanes, branches) {
  // Harness loads the web half through its own React runtime. Never fetch data from a transcript.
  loader.load({
    id: 'dsh-code-atlas',
    factory(require) {
      const { createElement: h, useLayoutEffect, useRef } = require('react')
      let rpc
      const keys = ['atlas_status', 'atlas_search', 'atlas_calls', 'atlas_dependencies', 'atlas_path']
      const russian = globalThis.navigator?.language?.startsWith('ru')
      const text = (ru, en) => russian ? ru : en
      const line = '1px solid color-mix(in srgb,currentColor 13%,transparent)'
      const muted = 'color-mix(in srgb,currentColor 77%,transparent)'
      const accent = 'var(--ag-accent)'
      const layout = { display: 'flex', alignItems: 'center', flexWrap: 'wrap', gap: '.5em' }
      const button = { color: 'inherit', border: 0, font: 'inherit', background: 'transparent',
        padding: 0, minHeight: 24, maxWidth: '100%', cursor: 'pointer', textAlign: 'start' }
      const palette = {
        '--ag-accent': 'light-dark(#176b58,#80d9bb)', '--ag-surface': 'light-dark(#fff,#1b222c)',
        '--cm-lane-0': 'light-dark(#407fca,#79aaff)', '--cm-lane-1': 'light-dark(#9662d4,#c397ff)',
        '--cm-lane-2': 'light-dark(#29887c,#69dfbf)', '--cm-lane-3': 'light-dark(#bc751a,#f6bc73)',
        '--cm-lane-4': 'light-dark(#c55089,#f293bc)', '--cm-lane-5': 'light-dark(#3687ab,#92d4ed)',
      }

      /** Re-check addresses on replay. Only the host can open a workspace source location. */
      function location(node) {
        const { file, line } = node
        if (typeof file !== 'string' || !Number.isSafeInteger(line) || line < 1 || /[:\\%?#\x00-\x1f]/.test(file)) return
        if (file.split('/').some(part => !part || part.startsWith('.') || /[ .]$/.test(part))) return
        return file + ':' + line + (Number.isSafeInteger(node.column) ? ':' + node.column : '')
      }

      /** One line of evidence beside the symbol. Repeated calls remain a single branch. */
      function detail(item) {
        const { edge, node, parent } = item
        if (!edge) return ''
        const pieces = []
        if (node.id === parent.node.id) pieces.push(text('рекурсия', 'recursive'))
        if (edge.count > 1) pieces.push('×' + edge.count)
        if (edge.label !== 'calls' && edge.label !== 'вызов') pieces.push(edge.label)
        if (edge.inferred || edge.evidence?.some(rel => rel.candidate || rel.confidence === 'INFERRED')) {
          pieces.push(text('кандидат', 'inferred'))
        }
        if (edge.extracted) pieces.push(text('извлечено ', 'extracted ') + edge.extracted)
        if (item.level > 1) pieces.push(text('через ', 'via ') + parent.node.label)
        return pieces.join(' · ')
      }

      /** Preserve the filename and line on narrow screens. The complete location remains in the title. */
      function hit(item, openFile) {
        const { node, level, index } = item
        const focus = level === 0
        const where = location(node)
        const split = where?.lastIndexOf('/') ?? -1
        const title = [node.label, where].filter(Boolean).join(' · ')
        const enabled = where && typeof openFile === 'function'
        const action = enabled ? { type: 'button', onClick: () => openFile(node.file, { line: node.line }) } : {}
        const style = { display: 'block', width: '100%', padding: '.45em .65em .45em var(--rail)',
          boxSizing: 'border-box', borderBottom: line, overflowWrap: 'anywhere', position: 'relative',
          cursor: enabled ? 'pointer' : 'default', minWidth: 0, lineHeight: 1.35,
          background: focus ? 'color-mix(in srgb,var(--ag-accent) 11%,transparent)' : 'transparent' }
        const meta = detail(item)
        return h(enabled ? 'button' : 'div', { key: index, title, 'aria-label': title, 'data-row': index,
          style: { ...button, ...style }, ...action },
          focus && h('small', { style: { color: accent, fontWeight: 600 } }, text('В центре', 'In focus')),
          h('span', { style: layout },
            h('bdi', { style: { font: '600 1em/1.45 ui-monospace, monospace', minWidth: 0 } }, node.label),
            meta && h('small', { style: { color: muted, minWidth: 0 } }, meta)),
          h('span', { style: { display: 'flex', fontSize: '.89em', color: muted, gap: '.45em', alignItems: 'baseline' } },
            h('bdi', { style: { flex: '0 0 auto', maxWidth: '100%' } }, where?.slice(split + 1) ?? node.kind),
            split > 0 && h('bdi', { style: { minWidth: 0, textOverflow: 'ellipsis', overflow: 'hidden',
              whiteSpace: 'nowrap' } }, where.slice(0, split))))
      }

      /** Map the measured chat rows to the very same SVG renderer as Atlas As Git. */
      function Tree({ data, openFile, variable }) {
        const ref = useRef(null)
        const model = branches(data)
        useLayoutEffect(() => {
          const rows = ref.current
          if (!rows || !model) return
          const elements = new Map()
          for (const row of rows.querySelectorAll('[data-row]')) elements.set(Number(row.dataset.row), row)
          const edges = model.edges.map(item => ({
            anchor: elements.get(item.parent.index), row: elements.get(item.index),
            lane: item.lane, child: item.level > 1,
          }))
          const paint = () => drawLanes(rows, elements.get(0), edges, model.lanes)
          paint()
          const observer = new ResizeObserver(paint)
          observer.observe(rows)
          for (const element of elements.values()) observer.observe(element)
          return () => observer.disconnect()
        }, [model])
        if (!model) return data.nodes.map((node, index) => hit({ node, index }, openFile))

        /** Always separate callers from callees, including a page with zero visible neighbors. */
        function group(side, label) {
          const items = model[side]
          const count = data.pages?.[side]?.total
          const summary = Number.isSafeInteger(count) && count > items.length
            ? items.length + ' / ' + count : items.length
          return h('div', null, h('div', { style: { ...layout, borderBottom: line, fontSize: '.92em',
            paddingBlock: '.5em', paddingInlineStart: 'var(--rail)' } },
          h('strong', null, '↓ ', label), h('span', { style: { color: muted } }, summary)),
          items.map(item => hit(item, openFile)))
        }
        const before = variable ? text('Откуда значение', 'Value sources') : text('Кто вызывает', 'Callers')
        const after = variable ? text('Куда передаётся', 'Value uses') : text('Что вызывает', 'Callees')
        const incoming = data.found ? text('Обратный путь', 'Incoming path') : before
        const outgoing = data.found ? text('Прямой путь', 'Outgoing path') : after
        const svgStyle = { position: 'absolute', inset: '0 auto 0 0', width: 'var(--rail)', height: '100%',
          pointerEvents: 'none', zIndex: 1 }
        return h('div', { style: { maxHeight: '42em', overflowY: 'auto', position: 'relative' } },
          h('div', { style: { position: 'relative' } },
            h('svg', { style: svgStyle, 'aria-hidden': true }),
            h('div', { ref },
              (!data.found || model.incoming.length > 0) && group('incoming', incoming),
              hit(model.root, openFile),
              (!data.found || model.outgoing.length > 0) && group('outgoing', outgoing))))
      }

      /** Keep an exact textual alternative for keyboard and screen reader navigation. */
      function links(nodes, edges) {
        const labels = new Map(nodes.map(node => [node.id, node.label]))
        return h('details', null, h('summary', { style: { cursor: 'pointer' } }, text('Связи · ', 'Edges · ') + edges.length),
          edges.map((edge, i) => h('div', { key: i, style: { marginTop: '.35em' } },
            labels.get(edge.from), ' → ', labels.get(edge.to), ' · ', edge.label,
            edge.inferred ? ' · inferred ' + edge.inferred : '',
            edge.evidence?.map((item, j) => h('span', { key: j }, ' · ', item.confidence,
              item.locations?.map((loc, k) => h('span', { key: k }, ' ', location(loc))))))))
      }

      /** Refuse malformed nested evidence rather than passing objects to React as children. */
      function validEdge(edge) {
        if (typeof edge?.label !== 'string' || typeof edge.from !== 'string' || typeof edge.to !== 'string') return false
        if (edge.inferred !== undefined && !Number.isSafeInteger(edge.inferred)) return false
        if (edge.evidence === undefined) return true
        if (!Array.isArray(edge.evidence) || edge.evidence.length > 64) return false
        for (const item of edge.evidence) {
          if (!item || typeof item.confidence !== 'string') return false
          if (item.locations === undefined) continue
          if (!Array.isArray(item.locations) || item.locations.length > 2) return false
          for (const loc of item.locations) if (!loc || !location(loc)) return false
        }
        return true
      }

      /** Check replayed records before interpreting them as a graph or browser action. */
      function valid(data) {
        const string = value => typeof value === 'string'
        if (!data || (data.status !== undefined && !string(data.status))) return false
        if (data.nodeCount !== undefined && (!Number.isSafeInteger(data.nodeCount) || !Number.isSafeInteger(data.edgeCount))) return false
        return string(data.snapshotId) && string(data.title) && string(data.url) &&
          string(data.analysisStatus) && Array.isArray(data.warnings) && data.warnings.every(string) &&
          Array.isArray(data.nodes) && data.nodes.length <= 32 &&
          data.nodes.every(n => string(n?.label) && string(n.id) && (!n.kind || string(n.kind))) &&
          Array.isArray(data.edges) && data.edges.length <= 60 && data.edges.every(validEdge)
      }

      /** Bind actions to the current call. Only explicit user interaction requests more rows. */
      function Workspace({ data, openFile }) {
        const ref = useRef(null)
        const open = useRef(openFile)
        open.current = openFile
        useLayoutEffect(() => mountWorkspace(ref.current, data, rpc, node => {
          if (location(node)) open.current(node.file, { line: node.line })
        }), [data.viewId, data.snapshotId])
        return h('div', { ref })
      }

      /** Only use a live workspace for a well-formed, pinned, focused page. */
      function interactive(data, openFile) {
        if (!rpc?.call || typeof openFile !== 'function' || typeof data.viewId !== 'string') return false
        if (!data.nodes.every(node => typeof node.file === 'string' && (node.file || node.kind))) return false
        for (const edge of data.edges) {
          if (!Number.isSafeInteger(edge.count) || !Number.isSafeInteger(edge.extracted)) return false
        }
        if (!data.nodes.some(node => node.id === data.rootId && Number.isSafeInteger(node.ord))) return false
        for (const key of ['incoming', 'outgoing']) {
          const group = data.pages?.[key]
          if (!Number.isSafeInteger(group?.total) || !Number.isSafeInteger(group.offset)) return false
        }
        return true
      }

      /** A historical tool result remains usable when its interactive metadata is absent. */
      function row({ phase, toolName, block, openFile, inspect }) {
        const data = block?.meta?.atlas
        const heading = 'Code Atlas · ' + toolName.slice(6)
        if (phase !== 'result') return h('span', null, heading, ' …')
        if (block?.isError || !valid(data)) {
          const content = Array.isArray(block?.content) ? block.content : []
          const value = content.find(item => item?.type === 'text' && typeof item.text === 'string')?.text
          return h('details', { open: !!block?.isError }, h('summary', null, heading),
            h('div', { style: { overflowWrap: 'anywhere' } }, value ?? text('Нет данных', 'No data')))
        }
        const map = /^http:\/\/127\.0\.0\.1:\d{1,5}\/\?repo=[a-f0-9]{16}$/.test(data.url)
        const graph = !!data.rootId
        const live = toolName === 'atlas_calls' && interactive(data, openFile)
        const variable = toolName === 'atlas_dependencies' && data.nodes.some(node => Number.isSafeInteger(node.column))
        const bar = { ...layout, padding: '.65em .85em' }
        const partial = data.analysisStatus !== 'complete'
        const footer = text('Снимок ', 'Snapshot ') + data.snapshotId.slice(0, 8)
        return h('section', { 'aria-label': heading, style: { ...palette, '--rail': graph ? 'clamp(64px,17%,108px)' : '.85em',
          minWidth: 0, maxWidth: '100%', boxSizing: 'border-box', overflowWrap: 'anywhere', background: 'var(--ag-surface)',
          color: 'light-dark(#202d3b,#e6edf5)', border: line, borderRadius: '.7em', overflow: 'hidden', marginBlock: '.6em' } },
          h('header', { style: { ...bar, borderBottom: line } },
            h('strong', null, graph ? 'Code Atlas · As Git' : heading),
            partial && h('span', { style: { fontSize: '.86em', color: 'var(--cm-lane-3)' } }, text('Неполная карта', 'Partial map')),
            map && h('a', { style: { marginInlineStart: 'auto', color: accent, textDecoration: 'underline' },
              href: data.url + (graph ? '&view=asgit&overview=closed' : ''), target: '_blank', rel: 'noopener noreferrer' },
              text('Открыть в Atlas ↗', 'Open in Atlas ↗'))),
          data.nodeCount !== undefined && h('div', { style: bar }, data.title, ' · ', data.nodeCount, ' nodes · ', data.edgeCount, ' edges'),
          live ? h(Workspace, { data, openFile })
            : data.nodes.length ? h(Tree, { data, openFile, variable })
            : data.nodeCount === undefined && h('div', { style: bar }, data.status ?? text('Ничего не найдено', 'No matches')),
          h('footer', { style: { ...bar, fontSize: '.9em', color: muted, columnGap: '1em' } },
            !live && data.edges.length > 0 && links(data.nodes, data.edges),
            data.warnings.length > 0 && h('details', null,
              h('summary', { style: { cursor: 'pointer' } }, text('Ограничения', 'Limitations')),
              data.warnings.map((warning, i) => h('div', { key: i }, warning))),
            inspect ? h('button', { type: 'button', onClick: inspect, style: { ...button, marginInlineStart: 'auto' } }, footer)
              : h('span', null, footer)))
      }

      return {
        inject: ['slots', 'locale', 'connection'],
        apply(ctx) {
          rpc = ctx.connection?.rpc
          ctx.effect(() => ctx.locale.register('codeAtlas', { en: { title: 'Code Atlas' }, zh: { title: 'Code Atlas' } }))
          ctx.slots.inject('tool.call.toolview', function* () {
            for (const key of keys) yield ctx.slots.register({ name: 'tool.call.toolview', key, locale: 'codeAtlas' }, row)
          })
        },
      }
    },
  })
}
