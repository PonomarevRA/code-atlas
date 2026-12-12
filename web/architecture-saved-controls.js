import { $ } from './dom.js';
import {architectureSavedHtml, appendSavedSourceControls} from './architecture-saved-reader.js';
import {decodeArchitectureSavedView, getSavedArchitecture, MAX_ARCHITECTURE_FILE_BYTES} from './architecture-saved-model.js';

/** Browser storage may be disabled; importing and exporting portable files still work. */
export function architectureStorage() {
  try { return globalThis.localStorage; }
  catch { return null; }
}

/** Bind the dialog to the active view without letting an imported file modify the live map. */
export class ArchitectureSavedControls {
  constructor(system) {
    this.system = system;
    this.dialog = $('architecture-saved-dialog');
    this.openButton = $('architecture-open-view');
    this.saveButton = $('architecture-save-view');
    this.storage = architectureStorage();
    if (!this.dialog?.showModal) return;
    this.openButton.addEventListener('click', () => this.open());
    this.saveButton.addEventListener('click', () => this.save());
    $('architecture-saved-close').addEventListener('click', () => this.dialog.close());
    $('architecture-import-view').addEventListener('change', event => void this.importFile(event.currentTarget));
    $('architecture-download-view').addEventListener('click', () => this.download('json'));
    $('architecture-download-html').addEventListener('click', () => this.download('html'));
    this.dialog.addEventListener('close', () => this.close());
  }

  /** Report local save/mismatch states where the owning map remains visible. */
  notice(message) {
    const status = $('architecture-saved-status');
    if (status) status.textContent = message;
  }

  /** Persist the current live scene and show the resulting reader on explicit request. */
  save() {
    let content;
    try { content = this.system.captureCurrentArchitecture(); }
    catch (error) { this.notice(error.message); return; }
    let storageNotice = '';
    try {
      this.system.saveCurrentArchitecture(content);
      this.notice('Схема сохранена в этом браузере.');
    } catch (error) {
      storageNotice = error.message;
      this.notice(storageNotice);
    }
    this.open(content.view, this.saveButton);
    if (storageNotice) $('architecture-saved-dialog-status').textContent = storageNotice;
  }

  /** Open a saved local slot or an unsaved capture; preserve focus for return to the map. */
  open(view = null, invoker = this.openButton) {
    const id = this.system.state.project?.id;
    const stored = id && getSavedArchitecture(this.storage, id);
    this.opener = invoker;
    this.request = (this.request || 0) + 1;
    if (!this.dialog.open) this.dialog.showModal();
    if (!view && !stored) {
      try { view = this.system.captureCurrentArchitecture().view; }
      catch { /* Import remains available before the architecture map loads. */ }
    }
    this.show(view || stored?.view || null);
  }

  /** Avoid delivering results after this dialog or its file selection has changed. */
  async importFile(input) {
    const [file] = input.files || [];
    input.value = '';
    if (!file) return;
    const request = ++this.request;
    try {
      if (file.size > MAX_ARCHITECTURE_FILE_BYTES) throw new Error('Файл схемы превышает 4 МиБ.');
      const view = decodeArchitectureSavedView(await file.text());
      if (request === this.request && this.dialog.open) this.show(view);
    } catch (error) {
      if (request === this.request && this.dialog.open) $('architecture-saved-dialog-status').textContent = error.message;
    }
  }

  /** Show only previously validated archive fields in the sandboxed reader. */
  show(view) {
    this.active = view;
    const status = $('architecture-saved-dialog-status');
    const frame = $('architecture-saved-reader');
    const ready = Boolean(view);
    $('architecture-download-html').disabled = !ready;
    $('architecture-download-view').disabled = !ready;
    frame.hidden = !ready;
    const sources = $('architecture-saved-sources');
    sources.replaceChildren();
    if (!view) {
      frame.removeAttribute('srcdoc');
      status.textContent = 'Откройте файл Atlas JSON для просмотра.';
      return;
    }
    const graph = view.graph;
    const active = graph.projectId === this.system.state.project?.id && graph.snapshotId === this.system.state.graph.metadata?.snapshotId;
    status.textContent = active ? 'Схема открыта для чтения из сохранённого снимка.'
      : 'Активного снимка этой схемы нет. Открыт архив для чтения.';
    frame.srcdoc = architectureSavedHtml(view);
    appendSavedSourceControls(sources, view, (edge, evidence, savedGraph) => {
      if (!this.system.savedSourceTarget(edge, evidence, savedGraph)) return null;
      return () => {
        const target = this.system.savedSourceTarget(edge, evidence, savedGraph);
        if (!target) return;
        this.opener = null;
        this.dialog.close();
        this.system.openEvidenceSource(target, savedGraph.snapshotId);
      };
    });
  }

  /** Export the approved copy, never the unchecked file supplied through the picker. */
  download(format) {
    if (!this.active) return;
    const json = format === 'json';
    const content = json ? JSON.stringify(this.active, null, 2) + '\n' : architectureSavedHtml(this.active);
    const blob = new Blob([content], {type:json ? 'application/json' : 'text/html;charset=utf-8'});
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement('a');
    anchor.href = url; anchor.download = 'atlas-architecture-view.' + format;
    this.dialog.append(anchor);
    try { anchor.click(); }
    finally { anchor.remove(); setTimeout(() => URL.revokeObjectURL(url), 30_000); }
  }

  /** Retire the read-only iframe and return focus to the invoker. */
  close() {
    this.request++;
    $('architecture-saved-reader').removeAttribute('srcdoc');
    this.opener?.focus?.({preventScroll:true});
  }
}
