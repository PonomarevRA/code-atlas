import { normalizedSourcePath } from './folder-overview.js';

/** Lists the repository-relative directories between a project and its selected file/folder. */
export function codeFolderTrail(navigation, projectPath = '.') {
  const project = normalizedSourcePath(projectPath);
  const base = project ? project + '/' : '';
  const path = normalizedSourcePath(navigation.file);
  if (!path || !path.startsWith(base)) return [];
  const directory = navigation.level === 'files' ? path : path.slice(0, path.lastIndexOf('/') + 1);
  const parts = directory.slice(base.length).split('/').filter(Boolean);
  const trail = [];
  let prefix = base;
  for (const label of parts) {
    prefix += label + '/';
    trail.push({ label, file: prefix });
  }
  return trail;
}

/** Back visits the containing directory, then project root, then the project overview. */
export function parentCodeNavigation(navigation, projectPath = '.') {
  const trail = codeFolderTrail(navigation, projectPath);
  if (navigation.level === 'symbols') {
    return { ...navigation, level: 'files', file: trail.at(-1)?.file || null, page: 0 };
  }
  if (navigation.level === 'files' && trail.length) {
    return { ...navigation, file: trail.at(-2)?.file || null, page: 0 };
  }
  return { ...navigation, level: 'projects', projectId: null, file: null, page: 0 };
}
