"""Нативный выбор локального каталога без HTTP-команд и перезагрузки карты."""

import json
import logging
from secrets import token_hex
from threading import Lock
from urllib.parse import urlsplit

from .native_presentation import origin_key


class ProjectFolderPicker:
    """Соединяет меню и кнопку карты с одним системным диалогом на окно."""

    def __init__(self, window, webview, base_url):
        """Слушает только одноразовые запросы. Выбранный путь не попадает в общее состояние WebView."""
        self.window = window
        self.webview = webview
        self.origin = origin_key(base_url)
        self.lock = Lock()
        self.ticket = None
        self.closed = False
        if hasattr(window, "state"):
            window.state += self._requested
        window.events.loaded += self._loaded

    def close(self):
        """Отключает команды окна и отбрасывает ответ ещё открытого диалога при выходе."""
        self.closed = True
        self.ticket = None
        self.window.events.loaded -= self._loaded
        if hasattr(self.window, "state"):
            self.window.state -= self._requested

    def _on_map(self):
        """Разрешает выбор только на странице карты этого экземпляра Atlas."""
        if self.closed:
            return False
        try:
            url = self.window.get_current_url()
            return origin_key(url) == self.origin and urlsplit(url).path in ("", "/", "/index.html")
        except (TypeError, ValueError, AttributeError):
            return False

    def _send(self, script):
        """Повторяет проверку в документе на случай перехода во время вызова WebView."""
        scheme, host, port = self.origin
        origin = json.dumps(f"{scheme}://{host}:{port}")
        self.window.run_js(f"""(() => {{
          if (window.top !== window || location.origin !== {origin} ||
              !['/', '/index.html'].includes(location.pathname)) return;
          const button = document.getElementById('project-browse');
          if (!button) return;
          {script}
        }})()""")

    def _loaded(self):
        """Показывает кнопку после загрузки доверенного документа с поддержкой событий pywebview."""
        self.ticket = None
        if self._on_map():
            self.ticket = token_hex(16)
            self._send(f"""if (!window.pywebview?.state) return;
                button.dataset.folderTicket = {json.dumps(self.ticket)};
                button.hidden = false;""")

    def _requested(self, event, key, value):
        """Принимает только текущий запрос выбора. Путь и параметры диалога страница не задаёт."""
        if event == "change" and key == "atlasProjectFolder" and isinstance(value, str):
            self.select(value)

    def select(self, request=None):
        """Открывает одну папку по запросу кнопки или меню. Отмена оставляет черновик прежним."""
        if not self.lock.acquire(blocking=False):
            return
        try:
            ticket = self.ticket
            if not ticket or (request is not None and request != ticket) or not self._on_map():
                return
            try:
                self._send(f"""if (button.dataset.folderTicket === {json.dumps(ticket)})
                    button.dispatchEvent(new Event('atlas-folder-open'));""")
                # До системного диалога не читаем защищённые каталоги.
                selected = self.window.create_file_dialog(
                    self.webview.FileDialog.FOLDER, directory="", allow_multiple=False,
                )
                self._finish(ticket, selected[0] if selected else None)
            except Exception:
                self._finish(ticket, None)
                raise
        except Exception:
            logging.getLogger(__name__).exception("Native project folder selection failed")
            try:
                self.window.create_confirmation_dialog(
                    "Code Atlas — выбор папки",
                    "Не удалось выбрать папку проекта. Введите путь вручную или повторите выбор.",
                )
            except Exception:
                logging.getLogger(__name__).warning("Native error dialog unavailable")
        finally:
            self.lock.release()

    def _finish(self, ticket, path):
        """Передаёт ответ только исходной форме. После каждого выбора выдаёт новый запрос."""
        if ticket != self.ticket or not self._on_map():
            return
        next_ticket = token_hex(16)
        self._send(f"""if (button.dataset.folderTicket !== {json.dumps(ticket)}) return;
            button.dataset.folderTicket = {json.dumps(next_ticket)};
            button.dispatchEvent(new CustomEvent('atlas-folder-result', {{detail: {json.dumps(path)}}}));""")
        if self.ticket == ticket:
            self.ticket = next_ticket
