import { appendFlowCard } from './flow-card.js';
import { codeBlockSummary } from './code-block-summary.js';
import { sequenceSurfaceOptions } from './sequence-card-layout.js';

/** Объясняет состав и следующий шаг вместо безымянной карточки с одним количеством узлов. */
export function appendGroupOverviewCard(group, item, surface) {
  const summary = item.groupSummary;
  const block = codeBlockSummary(item);
  const scale = Math.max(1, Math.min(3, Number(surface.textScale) || 1));
  const context = block ? [block.kindLabel, block.countLine, ...block.details].join('\n') : summary.scope === 'project'
    ? `${summary.groups} групп · ${summary.files} файлов\n${item.nodeCount} символов\nОткройте группы этого проекта`
    : `${summary.files} файлов · ${item.nodeCount} символов\n${(summary.sampleFiles || []).map(file => file.split(/[\\/]/).pop()).join('\n') || 'Исходные файлы не определены'}`;
  const style = sequenceSurfaceOptions({ h: surface.height / scale, canExpand: true });
  for (const key of ['titleFontSize', 'titleLineHeight', 'headerHeight', 'contextY', 'contextFontSize', 'footerHeight']) style[key] *= scale;
  const action = summary.navigation === 'files' ? 'Открыть папки →' : summary.scope === 'project' ? 'Открыть группы →' : 'Открыть файлы →';
  appendFlowCard(group, { ...surface, ...style, title: item.displayLabel || item.label,
    titleColumns: Math.max(8, Math.floor((surface.width - 24 * scale) / (14 * scale * .62))), titleLines: 2, titleY: 18 * scale,
    context, contextLines: 4, contextLineHeight: 17 * scale,
    // Full code views already render separate footer actions; keep their labels unobstructed.
    showSemantics: false, showCounts: false, note: surface.startOverview ? action : '', noteY: surface.height - 14 * scale, noteFontSize: 12 * scale });
  group.setAttribute('data-reading-design', 'entry-path');
  group.setAttribute('data-group-summary', summary.scope);
  const title = document.createElementNS('http://www.w3.org/2000/svg', 'title');
  title.textContent = block ? `${item.label}\n${block.kindLabel}\n${block.countLine}\n${block.details.join('\n')}`
    : `${item.label}\n${(summary.sampleFiles || []).join('\n')}\n${summary.algorithmLabel ? `Метка алгоритма: ${summary.algorithmLabel}\n` : ''}Группы выделены алгоритмом; локальные подписи и примеры взяты из файлов проекта.`;
  group.append(title);
}
