/** Описывает только навигационные контейнеры, не приписывая им бизнес-роль. */
export function codeBlockSummary(node) {
  const summary = node?.groupSummary;
  if (summary?.navigation !== 'files') return null;
  const files = Number(summary.files) || 0;
  const references = Number(summary.references) || 0;
  const invalid = Number(summary.invalidPaths) || 0;
  let kindLabel = 'Файл исходников';
  if (summary.scope === 'project') {
    kindLabel = node.codeProjectId === '__unassigned__'
      ? files ? 'Принадлежность не определена' : 'Узлы без исходника'
      : node.projectKind === 'build-project' ? 'Проект сборки' : 'Логическая область';
  } else if (node.isDirectory) kindLabel = 'Папка исходников';
  else if (!node.targetFile) kindLabel = 'Узлы без исходника';
  const details = [];
  if (node.sourceSubtitle) details.push(node.sourceSubtitle);
  if (references) details.push(`Без файла: ${references}`);
  if (invalid) details.push(`Неподдерживаемые пути: ${invalid}`);
  if (!details.length && summary.sampleFiles?.length) details.push(...summary.sampleFiles.slice(0, 2));
  return { kindLabel, countLine: `Файлы: ${files} · Узлы: ${Number(node.nodeCount) || 0}`,
    details, enterText: summary.scope === 'project' ? 'Папки и файлы →' : node.isDirectory ? 'Открыть папку →' : 'Символы →' };
}
