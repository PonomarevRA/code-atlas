import { copyFile, mkdir, readFile, writeFile } from 'node:fs/promises'
import { action, drawLanes, fileCaption, locationOf, pager, renderTree } from '../../web/call-map-tree.js'
import { createCallMap } from '../../web/call-map.js'
import { el } from '../../web/dom.js'
import { branches } from './client/branches.js'
import { loadClient } from './client/render.js'
import { createButton, createField, firstPage, mountWorkspace } from './client/workspace.js'

// В архиве остаётся только общий переводчик графов, без зависимости от установки VS Code.
await mkdir('shared', { recursive: true })
await copyFile('../atlas-vscode/src/atlas-graph.js', 'shared/atlas-graph.cjs')
await copyFile('../../LICENSE', 'LICENSE')

// Harness загружает один классический скрипт. Включаем только модуль карты и его
// зависимости из этого checkout. Клиенту не нужны сборщик и загрузка кода по сети.
const html = await readFile('../../web/index.html', 'utf8')
const panel = html.match(/<section id="call-map"[^>]*>[\s\S]*?<\/section>/)?.[0]
if (!panel || /<(?:script|iframe)|\son\w+=/i.test(panel)) throw new Error('Check the Atlas map template.')
const styles = await readFile('../../web/call-map.css', 'utf8') + '\n' + await readFile('client/workspace.css', 'utf8')
const modules = [el, createButton, createField, action, locationOf, fileCaption, pager, drawLanes,
  renderTree, createCallMap, firstPage, mountWorkspace, branches, loadClient]
const script = ['(() => {', 'const mapMarkup = ' + JSON.stringify(panel),
  'const mapStyles = ' + JSON.stringify(styles), ...modules.map(fn => fn.toString()),
  'loadClient(window.__ModuleLoader__, drawLanes, branches)', '})()', '']
await writeFile('client.js', script.join('\n'))
