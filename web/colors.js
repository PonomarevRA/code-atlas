/** Нормализует отображаемые имена, чтобы Unicode-эквиваленты давали одинаковый цвет. */
export function normalizeColorName(name) { return String(name ?? '').normalize('NFC').trim().toLowerCase(); }
/** Хеш имени стабилен между загрузками; не зависит от соседей и числовых id сообществ. */
export function nameHash(name) {
  let hash = 2166136261;
  for (const character of normalizeColorName(name)) hash = Math.imul(hash ^ character.codePointAt(0), 16777619);
  return hash >>> 0;
}
/** Keep SVG cards and Canvas particles on the same theme variant. */
export function mapColorMode() {
  return globalThis.document?.documentElement?.getAttribute?.('data-color-mode') === 'dark' ? 'dark' : 'light';
}

/** Convert a palette color to RGB for the Canvas map. */
export function mapColorRgb(hue, saturation, lightness) {
  const s = saturation / 100, l = lightness / 100, chroma = s * Math.min(l, 1 - l);
  return [0, 8, 4].map(offset => {
    const channel = (offset + hue / 30) % 12;
    return Math.round(255 * (l - chroma * Math.max(-1, Math.min(channel - 3, 9 - channel, 1))));
  });
}

const accents = new Map();

/** Adapt lightness to a map surface with constant hue and at least 3.5:1 contrast. */
function accent(hue, saturation, lightness, mode) {
  const key = `${hue}/${saturation}/${lightness}/${mode}`;
  if (accents.has(key)) return accents.get(key);
  const dark = mode === 'dark', background = dark ? .024 : .91;
  const luminance = rgb => {
    const [r, g, b] = rgb.map(channel => {
      const value = channel / 255;
      return value <= .04045 ? value / 12.92 : ((value + .055) / 1.055) ** 2.4;
    });
    return .2126 * r + .7152 * g + .0722 * b;
  };
  let rgb = mapColorRgb(hue, saturation, lightness);
  while (lightness > 12 && lightness < 90) {
    const tone = luminance(rgb);
    if ((Math.max(tone, background) + .05) / (Math.min(tone, background) + .05) >= 3.5) break;
    lightness += dark ? 1 : -1;
    rgb = mapColorRgb(hue, saturation, lightness);
  }
  const result = {stroke: `hsl(${hue} ${saturation}% ${lightness}%)`, rgb};
  if (accents.size >= 2048) accents.delete(accents.keys().next().value);
  accents.set(key, result);
  return result;
}

/** Use a stable, saturated hue for identity and mode-specific tones for readability. */
export function projectColor(name, { unassigned = false, mode = mapColorMode() } = {}) {
  const hue = unassigned ? 210 : nameHash(name) % 360;
  const dark = mode === 'dark', saturation = unassigned ? 9 : 70;
  const lightness = dark ? 68 : 39;
  return { hue, fill: `hsl(${hue} ${unassigned ? 8 : 38}% ${dark ? 19 : 94}%)`,
    text: `hsl(${hue} ${unassigned ? 12 : 48}% ${dark ? 87 : 24}%)`,
    ...accent(hue, saturation, lightness, mode) };
}

/** Resolve the captured owner even when only a window of the graph is loaded. */
export function ownerColor(node, projects = []) {
  const id = String(node.codeProjectId ?? '__unassigned__');
  const project = projects.find(item => String(item.id) === id);
  return projectColor(node.colorProject || project?.label || id, { unassigned: id === '__unassigned__' && !node.colorByFolder });
}
/** Цвет имени узла варьируется в пределах ±18° оттенка его проекта; без владельца — нейтральная гамма. */
export function nodeColor(node, projects = []) {
  if (node.architectureLevel === 'projects' || node.readingKind === 'project') {
    return projectColor(node.colorProject || node.label || node.id,
      { unassigned: node.codeProjectId === '__unassigned__' || node.id === '__unassigned__' }).stroke;
  }
  const base = ownerColor(node, projects);
  if (node.kind === 'file' || node.architectureLevel === 'files' || node.readingKind === 'file') return base.stroke;
  const name = node.label || node.file || node.id || '';
  const hash = nameHash(name);
  const mode = mapColorMode();
  const lightness = (mode === 'dark' ? 62 : 36) + (hash >>> 8) % 12;
  if (!node.colorByFolder && (node.codeProjectId == null || node.codeProjectId === '__unassigned__')) {
    return accent(210, 5 + hash % 8, lightness, mode).stroke;
  }
  const hue = (base.hue + hash % 37 - 18 + 360) % 360;
  return accent(hue, 48 + (hash >>> 16) % 18, lightness, mode).stroke;
}
/** Фрагмент наследует проект и исходное имя группы, а смешанная группа — только своё имя. */
export function groupColor(group, projects = []) {
  if (group.architectureLevel === 'projects' || group.architectureLevel === 'files') return nodeColor(group, projects);
  const label = group.originalCommunityLabel || group.label || 'Группа';
  if (group.codeProjectId && group.codeProjectId !== '__unassigned__') return nodeColor({ ...group, label }, projects);
  return projectColor(label).stroke;
}
