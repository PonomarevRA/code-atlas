"""Потоковый XML infoset: записи элементов и содержимого вместо дерева в памяти."""

from xml.parsers import expat

from .data_models import DataError, MAX_INPUT_BYTES, MAX_RECORD_BYTES, require

BLOCK_BYTES = 65536
TEXT_CHUNK_CHARACTERS = 16384
MAX_DEPTH = 64
MAX_NAMES = 5000
MAX_NAMESPACE_URI_BYTES = 4096
_NAMESPACE_SEPARATOR = '\x1f'


def _expanded(name):
    """
    Разделяет имя Expat, не смешивая URI пространства имён с локальным именем.

    Args:
        name: Имя из namespace-aware Expat с запрещённым в XML разделителем.
    Returns:
        Clark-имя, URI либо None и локальное имя; исходный префикс не угадывается.
    """
    uri, separator, local = name.rpartition(_NAMESPACE_SEPARATOR)
    return ('{' + uri + '}' + local, uri, local) if separator else (name, None, name)


class _XMLImport:
    """Владеет одним парсером, стеком открытых элементов и ограниченными именами."""

    def __init__(self, file, writer):
        """
        Создаёт документ и обработчики без DTD, сущностей и внешних ресурсов.

        Args:
            file: Метаданные уже захваченного файла с path и sha256.
            writer: Владелец staging SQLite; публикация остаётся у DataMapStore.
        """
        self.file, self.writer = file, writer
        self.collection = writer.collection(file, 'xml-infoset', file['path'] + ':/')
        writer.collections[self.collection].update(format='xml', mapping='xml-infoset-events-v1')
        self.names, self.name_bytes, self.namespaces = set(), 0, {}
        document = writer.add(self.collection, {'kind': 'document', 'name': file['path']},
                              self._source('', '', (1, 0, 0)))
        self.stack = [self._frame(document, '', '')]
        self.parser = expat.ParserCreate(namespace_separator=_NAMESPACE_SEPARATOR, intern=None)
        self.parser.buffer_text = False
        self.parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
        self.parser.StartDoctypeDeclHandler = self._forbidden
        self.parser.EntityDeclHandler = self._forbidden
        self.parser.ExternalEntityRefHandler = self._forbidden
        self.parser.XmlDeclHandler = self._declaration
        self.parser.StartNamespaceDeclHandler = self._namespace
        self.parser.StartElementHandler = self._start
        self.parser.EndElementHandler = self._end
        self.parser.CharacterDataHandler = self._text
        self.parser.CommentHandler = self._comment
        self.parser.ProcessingInstructionHandler = self._instruction

    def _frame(self, record, pointer, path):
        """
        Сохраняет только открытого владельца; завершённые дочерние записи не удерживаются.

        Args:
            record: ID уже записанного элемента или документа.
            pointer: Путь в извлечённом XML infoset, а не JSON Pointer исходного XML.
            path: Позиционный путь элементов вида /*[1]/*[2].
        Returns:
            Ограниченное состояние позиции и текущего текстового фрагмента.
        """
        return {'record': record, 'pointer': pointer, 'path': path, 'position': 0, 'elements': 0,
                'parts': [], 'characters': 0, 'textRun': 0, 'textOffset': 0, 'anchor': None}

    def _source(self, pointer, path, anchor=None, **extra):
        """
        Связывает запись с захваченным XML без вымышленного полного byte-span элемента.

        Args:
            pointer: Координата записи в отображении xml-infoset.
            path: Позиционный путь XML-элемента.
            anchor: Начало callback парсера либо явно заданное начало файла.
            extra: Точная логическая позиция текста/содержимого, когда применима.
        Returns:
            Исходный хэш и квалифицированные parser-start координаты.
        """
        line, column, offset = anchor or self._anchor()
        return {'file': self.file['path'], 'sourceHash': self.file['sha256'],
                'sourceKind': 'snapshot-captured-source', 'pointer': pointer,
                'pointerKind': 'xml-infoset', 'xmlPath': path, 'line': line, 'column': column,
                'byteOffset': offset, 'locatorAccuracy': 'parser-callback-start', **extra}

    def _anchor(self):
        """
        Возвращает начало текущего события; Unicode/сущности не превращаются в byte-span.

        Returns:
            Строка с единицы, колонка с нуля и исходное byte-смещение callback.
        """
        return self.parser.CurrentLineNumber, self.parser.CurrentColumnNumber, self.parser.CurrentByteIndex

    def _remember_name(self, name):
        """
        Ограничивает удерживаемые имена, включая namespace-префиксы и URI.

        Args:
            name: Каноническое имя либо помеченное имя namespace/PI.
        Raises:
            DataError: SCHEMA_LIMIT при 5000 именах или более 1 МиБ их UTF-8 байтов.
        """
        if name not in self.names:
            size = len(name.encode('utf-8'))
            require(len(self.names) < MAX_NAMES and self.name_bytes + size <= MAX_RECORD_BYTES,
                    'SCHEMA_LIMIT', 'XML содержит слишком много различных имён или пространств имён.')
            self.names.add(name)
            self.name_bytes += size

    def _forbidden(self, *arguments):
        """
        Отказывается от DTD и объявленных/внешних сущностей до их использования.

        Args:
            arguments: Аргументы callback Expat; адреса не разрешаются и не читаются.
        Raises:
            DataError: XML_FORBIDDEN для любого DTD или обработчика сущности.
        """
        raise DataError('XML_FORBIDDEN', 'DTD, объявления сущностей и внешние XML-ресурсы не импортируются.')

    def _declaration(self, version, encoding, standalone):
        """
        Сохраняет объявление XML; UTF-8/UTF-16 декодирует сам Expat между блоками.

        Args:
            version: Версия из декларации XML.
            encoding: Объявленная кодировка либо None.
            standalone: Признак standalone Expat: -1, 0 или 1.
        Raises:
            DataError: XML_ENCODING для явно объявленной кодировки вне UTF-8/UTF-16.
        """
        allowed = {None, 'utf-8', 'utf8', 'utf-16', 'utf-16le', 'utf-16be'}
        require(encoding is None or encoding.casefold() in allowed,
                'XML_ENCODING', 'Потоковый XML поддерживает UTF-8 и UTF-16.')
        self.writer.collections[self.collection]['xmlDeclaration'] = {
            'version': version, 'encoding': encoding, 'standalone': None if standalone < 0 else bool(standalone)}

    def _namespace(self, prefix, uri):
        """
        Удерживает только локальные объявления следующего открывающегося элемента.

        Args:
            prefix: Префикс либо None для default namespace.
            uri: URI либо None при отмене namespace.
        Raises:
            DataError: FIELD_LIMIT/SCHEMA_LIMIT при превышении числа объявлений,
                общего бюджета имён или предела URI пространства имён 4096 UTF-8 байт.
        """
        prefix = prefix or ''
        # Expat expands this URI into qualified attribute names. Refuse an
        # oversized URI at its declaration instead of amplifying it per attribute.
        require(uri is None or len(uri.encode('utf-8')) <= MAX_NAMESPACE_URI_BYTES,
                'SCHEMA_LIMIT', 'URI пространства имён XML превышает 4096 UTF-8 байт.')
        self._remember_name('xmlns-prefix:' + prefix)
        self._remember_name('xmlns-uri:' + (uri or ''))
        require(len(self.namespaces) < 1000, 'FIELD_LIMIT', 'XML-элемент содержит больше 1000 namespace-объявлений.')
        self.namespaces[prefix] = uri

    def _start(self, name, attributes):
        """
        Записывает элемент сразу, оставляя в стеке только его счётчики и текстовый буфер.

        Args:
            name: Namespace-aware имя Expat.
            attributes: Атрибуты Expat; значения сохраняются строками.
        Raises:
            DataError: DEPTH_LIMIT/FIELD_LIMIT/SCHEMA_LIMIT/RECORD_LIMIT либо отмена.
        """
        require(len(self.stack) <= MAX_DEPTH, 'DEPTH_LIMIT', 'Вложенность XML превышает 64 уровня.')
        require(len(attributes) <= 1000, 'FIELD_LIMIT', 'XML-элемент содержит больше 1000 атрибутов.')
        parent = self.stack[-1]
        self._finish_text(parent)
        parent['elements'] += 1
        position = parent['position']
        parent['position'] += 1
        pointer = parent['pointer'] + '/content/' + str(position)
        path = parent['path'] + '/*[' + str(parent['elements']) + ']'
        canonical, uri, local = _expanded(name)
        self._remember_name(canonical)
        expanded_attributes = {}
        for key, value in attributes.items():
            attribute, _, _ = _expanded(key)
            self._remember_name(attribute)
            expanded_attributes[attribute] = value
        values = {'kind': 'element', 'name': canonical, 'namespaceURI': uri, 'localName': local,
                  'position': position, 'attributes': expanded_attributes, 'namespaces': self.namespaces}
        record = self.writer.add(self.collection, values, self._source(pointer, path), parent['record'])
        self.namespaces = {}
        self.stack.append(self._frame(record, pointer, path))

    def _write_content(self, parent, values, anchor=None, **coordinates):
        """
        Добавляет очередное содержимое с явным владельцем и порядком внутри него.

        Args:
            parent: Открытый элемент либо документ.
            values: Одна ограниченная текстовая/comment/PI запись.
            anchor: Начало parser callback, не полный диапазон записи.
            coordinates: Дополнительные координаты логического текстового блока.
        """
        position = parent['position']
        parent['position'] += 1
        pointer = parent['pointer'] + '/content/' + str(position)
        self.writer.add(self.collection, {**values, 'position': position},
                        self._source(pointer, parent['path'], anchor, **coordinates), parent['record'])

    def _flush_text(self, frame):
        """
        Сохраняет до 16384 Unicode-символов, не сохраняя текст всего элемента.

        Args:
            frame: Открытый элемент с непустым ограниченным списком частей текста.
        """
        if frame['characters']:
            text = ''.join(frame['parts'])
            self._write_content(frame, {'kind': 'text', 'text': text}, frame['anchor'],
                                textRun=frame['textRun'], textOffset=frame['textOffset'],
                                textOffsetBasis='decoded-codepoints-in-text-run', textChunkCharacters=len(text))
            frame['textOffset'] += len(text)
            frame['parts'], frame['characters'] = [], 0

    def _finish_text(self, frame):
        """
        Завершает логический текстовый участок перед дочерним элементом или разметкой.

        Args:
            frame: Текущий открытый владелец, чьи части уже сохранены либо ожидают flush.
        """
        self._flush_text(frame)
        frame['anchor'], frame['textOffset'] = None, 0

    def _text(self, value):
        """
        Делит декодированный текст детерминированно, независимо от размеров входных блоков.

        Args:
            value: Очередной Unicode-фрагмент Expat, в том числе после раскрытия &amp;.
        """
        if len(self.stack) == 1:
            return  # XML не включает пробелы вне document element в его содержимое.
        frame = self.stack[-1]
        if frame['anchor'] is None:
            frame['anchor'] = self._anchor()
            frame['textRun'] += 1
        offset = 0
        while offset < len(value):
            count = min(TEXT_CHUNK_CHARACTERS - frame['characters'], len(value) - offset)
            frame['parts'].append(value[offset:offset + count])
            frame['characters'] += count
            offset += count
            if frame['characters'] == TEXT_CHUNK_CHARACTERS:
                self._flush_text(frame)

    def _end(self, name):
        """
        Завершает элемент; его дочерние данные уже находятся в SQLite.

        Args:
            name: Имя закрывающего элемента, соответствие проверено Expat.
        """
        self._finish_text(self.stack[-1])
        self.stack.pop()

    def _comment(self, value):
        """
        Сохраняет комментарий на его месте относительно текста и дочерних элементов.

        Args:
            value: Декодированное содержимое XML-комментария без ограничителей.
        """
        frame = self.stack[-1]
        self._finish_text(frame)
        self._write_content(frame, {'kind': 'comment', 'text': value})

    def _instruction(self, target, value):
        """
        Сохраняет processing instruction как данные и ничего не выполняет.

        Args:
            target: Имя инструкции.
            value: Строка её данных, не адрес исполняемого обработчика.
        """
        self._remember_name('pi:' + target)
        frame = self.stack[-1]
        self._finish_text(frame)
        self._write_content(frame, {'kind': 'processing-instruction', 'name': target, 'text': value})

    def feed(self, block, total):
        """
        Передаёт блок Expat и ограничивает ещё незавершённый tag/comment токен.

        Args:
            block: Представление переиспользуемого входного буфера.
            total: Суммарное число уже переданных исходных байтов.
        Raises:
            DataError: TOKEN_LIMIT для незавершённого токена больше 1 МиБ.
            expat.ExpatError: Синтаксическая ошибка XML; преобразуется import_xml.
        """
        self.parser.Parse(block, False)
        pending = total - max(0, self.parser.CurrentByteIndex)
        if pending > MAX_RECORD_BYTES:
            # Deferral сохраняется по умолчанию. Одна принудительная попытка у
            # границы отличает готовый большой tag от незавершённого токена;
            # повторного сканирования растущего файла после отказа не будет.
            switch = getattr(self.parser, 'SetReparseDeferralEnabled', None)
            if switch is not None:
                previous = self.parser.GetReparseDeferralEnabled()
                switch(False)
                try:
                    self.parser.Parse(b'', False)
                finally:
                    switch(previous)
            require(total - max(0, self.parser.CurrentByteIndex) <= MAX_RECORD_BYTES,
                    'TOKEN_LIMIT', 'Незавершённый XML-токен превышает 1 MiB.')


def import_xml(path, file, writer):
    """
    Импортирует захваченный XML блоками, не строя DOM или список всех записей.

    Args:
        path: Обычный captured файл; UTF-8/UTF-16 определяет XML parser.
        file: Метаданные path/sha256 для координат захваченного снимка.
        writer: Владелец staging SQLite; при отказе он не публикует эти записи.
    Raises:
        DataError: XML_PARSE для повреждённого XML; ограничения/отмена сохраняют свои коды.
        OSError: Захваченный файл невозможно прочитать.
    """
    importer = _XMLImport(file, writer)
    buffer = bytearray(BLOCK_BYTES)
    view = memoryview(buffer)
    total = 0
    try:
        with path.open('rb') as stream:
            while True:
                require(not writer.cancelled(), 'CANCELLED', 'Импорт отменён.', 409)
                count = stream.readinto(view[:min(BLOCK_BYTES, MAX_INPUT_BYTES - total + 1)])
                if not count:
                    break
                total += count
                require(total <= MAX_INPUT_BYTES, 'INPUT_LIMIT', 'XML превышает общий лимит входа 1 ГБ.')
                importer.feed(view[:count], total)
        importer.parser.Parse(b'', True)
    except expat.ExpatError as error:
        raise DataError('XML_PARSE', 'Повреждённый или незавершённый XML.') from error
    finally:
        # Bound methods are parser callbacks. Break that ownership cycle even
        # after cancellation or invalid XML instead of waiting for cyclic GC.
        importer.parser = None
