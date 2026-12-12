import { readSourceLocation, SourceEvidenceMismatch } from './source-location.js';
import { appendSourceTokens } from './source-reading.js';
import { sourceWindow } from './source-view.js';

/** Enable the pilot only on an explicitly assigned page. Other routes retain their usual reader. */
export function architectureSourcePanelEnabled(search) {
  return new URLSearchParams(search).get('sourceView') === 'panel';
}

/** Present one bounded, verified excerpt without taking ownership of the map or its focus history. */
export class ArchitectureSourcePanel {
  constructor(root, {fetcher} = {}) {
    this.root = root;
    this.fetcher = fetcher;
    this.find = name => root.querySelector(`[data-evidence-source="${name}"]`);
    this.find('close').addEventListener('click', () => this.close(true));
    root.addEventListener('keydown', event => {
      if (event.key !== 'Escape' || event.defaultPrevented) return;
      event.preventDefault();
      event.stopPropagation();
      this.close(true);
    });
  }

  /** Bind the load to one evidence selection and hide all old source bytes before replacing it. */
  async open(context, {relation, trigger, resolveFocus, isCurrent, signature}) {
    this.close();
    const reading = {controller:new AbortController(), trigger, resolveFocus, isCurrent};
    this.reading = reading;
    this.find('title').textContent = `${context.expectedFile}:${context.line}`;
    this.find('relation').textContent = relation;
    this.find('snapshot').textContent = `Снимок ${context.snapshotId}`;
    this.setStatus('loading', 'Сверяем локальный файл со снимком…');
    this.root.hidden = false;
    this.find('close').focus();
    try {
      const data = await readSourceLocation(context, {signal:reading.controller.signal, fetcher:this.fetcher});
      if (!this.hasCurrentReading(reading)) return;
      const excerpt = typeof data.text === 'string' ? sourceWindow(data.text, context.line, {context:6}) : null;
      if (!excerpt?.lines.some(line => line.highlight)) {
        throw new SourceEvidenceMismatch('Строка свидетельства недоступна в полученном файле.');
      }
      this.renderCode(data, excerpt.lines, signature);
      this.setStatus('verified', 'Исходник совпадает со свидетельством снимка.');
    } catch (error) {
      if (!this.hasCurrentReading(reading)) return;
      const stale = error instanceof SourceEvidenceMismatch || error.status === 409;
      this.setStatus(stale ? 'stale' : 'unavailable', error.message);
    }
  }

  /** Ignore obsolete replies even if transport cancellation races with JSON decoding. */
  hasCurrentReading(reading) {
    if (this.reading !== reading) return false;
    if (reading.isCurrent()) return true;
    this.close();
    return false;
  }

  /** Render source as text and retain a real line-number anchor in the bounded excerpt. */
  renderCode(data, lines, signature) {
    const owner = this.root.ownerDocument;
    const code = this.find('code');
    const signatureRow = this.find('signature');
    signatureRow.textContent = typeof signature === 'string' ? signature : '';
    signatureRow.hidden = !signatureRow.textContent;
    const rows = [];
    for (const line of lines) {
      const row = owner.createElement('div');
      row.className = line.highlight ? 'source-line source-line-selected' : 'source-line';
      row.dataset.line = String(line.number);
      const number = owner.createElement('span');
      number.className = 'source-line-number';
      number.textContent = String(line.number);
      const content = owner.createElement('code');
      appendSourceTokens(content, data, line);
      row.append(number, content);
      rows.push(row);
    }
    code.replaceChildren(...rows);
    code.hidden = false;
    code.scrollTop = Math.max(0, code.querySelector('.source-line-selected').offsetTop - code.clientHeight / 2);
  }

  setStatus(state, message) {
    const status = this.find('status');
    status.dataset.state = state;
    status.textContent = message;
  }

  /** Discard the pending request and restore focus only for an explicit return from this panel. */
  close(restoreFocus = false) {
    const reading = this.reading;
    if (!reading) return;
    this.reading = null;
    reading.controller.abort();
    this.root.hidden = true;
    for (const name of ['title','relation','snapshot','signature','status','code']) this.find(name).replaceChildren();
    delete this.find('status').dataset.state;
    this.find('signature').hidden = true;
    this.find('code').hidden = true;
    if (!restoreFocus || !reading.isCurrent()) return;
    for (const target of [reading.trigger, reading.resolveFocus()]) {
      if (!target?.isConnected || target.disabled || target.closest('[hidden],[inert],[aria-hidden="true"]')) continue;
      target.focus();
      if (this.root.ownerDocument.activeElement === target) break;
    }
  }
}
