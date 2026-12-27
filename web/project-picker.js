import { $ } from './dom.js';

/** Сохраняет черновик локальной папки независимо от запрошенной и уже открытой карты. */
export class LocalProjectPicker {
  /** Привязывает ручной ввод и необязательную кнопку, которую показывает только настольное окно. */
  constructor({ projects, reveal, report }) {
    this.projects = projects;
    this.reveal = reveal;
    this.report = report;
    this.revision = 0;
    this.dirty = false;
    this.excelEdited = false;
    this.pending = null;
    this.path = $('project-path');
    this.excel = $('project-excel');
    const browse = $('project-browse');
    this.path.addEventListener('input', () => this.editPath());
    this.excel.addEventListener('change', () => {
      this.excelEdited = true;
      this.dirty = true;
      this.revision++;
    });
    $('source-mode').addEventListener('change', () => this.revision++);
    browse.addEventListener('click', event => this.requestFolder(event));
    browse.addEventListener('atlas-folder-open', () => {
      this.pending ??= this.revision; // Меню macOS открывает тот же диалог без клика по форме.
      this.restoreFocus = document.activeElement === browse;
      browse.disabled = true;
    });
    browse.addEventListener('atlas-folder-result', event => {
      browse.disabled = false;
      const current = this.pending === this.revision;
      this.pending = null;
      if (!current) return;
      if (!this.choose(event.detail) && this.restoreFocus) browse.focus();
    });
  }

  /** Запрашивает системный диалог только по действию пользователя в текущем документе. */
  requestFolder(event) {
    const ticket = event.currentTarget.dataset.folderTicket;
    if (!event.isTrusted || !ticket || this.pending !== null) return;
    this.pending = this.revision;
    try {
      // В общее состояние WebView попадает только одноразовый запрос, путь остаётся в форме.
      window.pywebview.state.atlasProjectFolder = ticket;
    } catch {
      this.pending = null;
      this.report('Не удалось открыть диалог. Введите путь к папке вручную.');
    }
  }

  /** Однострочное поле удаляет CR и LF, что может подменить папку до отправки формы. */
  acceptsPath(path) {
    if (!/[\r\n]/.test(path)) return true;
    this.report('Путь содержит перенос строки. Выберите другую папку.');
    return false;
  }

  /** При смене папки применяет её сохранённую опцию до первого явного изменения флажка. */
  editPath() {
    this.revision++;
    this.dirty = true;
    if (!this.excelEdited) {
      // В POSIX завершающий пробел может отличать две папки с разными настройками.
      const path = this.path.value;
      const saved = this.projects().find(project => project.path === path);
      this.excel.checked = saved?.includeExcel === true;
    }
  }

  /** Показывает папку без отправки формы. Возвращает false при отмене или неподдерживаемом пути. */
  choose(path) {
    if (typeof path !== 'string' || !path || !this.acceptsPath(path)) return false;
    this.reveal();
    $('repository-add').open = true;
    const mode = $('source-mode');
    if (mode.value !== 'local') {
      mode.value = 'local';
      mode.dispatchEvent(new Event('change'));
    }
    this.path.value = path;
    this.editPath();
    this.path.focus();
    this.path.scrollIntoView({ block: 'nearest' });
    return true;
  }

  /** Обновляет только нетронутую форму, когда принята карта или завершено фоновое обновление. */
  sync(project) {
    if (this.dirty || this.pending !== null) return;
    const path = project?.path || '';
    this.path.value = this.acceptsPath(path) ? path : '';
    this.excel.checked = Boolean(this.path.value) && project?.includeExcel === true;
  }

  /** Освобождает отправленный черновик только после публикации и при отсутствии более новых правок. */
  published(revision, project) {
    if (revision !== this.revision || this.pending !== null) return;
    this.dirty = false;
    this.excelEdited = false;
    this.sync(project);
    $('repository-add').open = false;
  }
}
