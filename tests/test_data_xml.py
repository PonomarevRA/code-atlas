"""Потоковый XML хранит infoset на диске и сохраняет границы формата."""

from hashlib import sha256
import io
import json
import pytest

from atlas import data_xml
from atlas.data_models import DataError
from atlas.data_storage import RecordWriter


def capture(tmp_path, content, *, block_bytes=65536, cancelled=lambda: False):
    """
    Импортирует синтетический XML в настоящий staging SQLite.

    Args:
        tmp_path: Изолированный каталог фикстуры.
        content: Точные исходные байты XML.
        block_bytes: Размер блока для проверки границ парсера.
        cancelled: Предикат отмены записи.
    Returns:
        Открытый writer и исходный path; тест обязан закрыть writer.
    """
    path = tmp_path / 'input.xml'
    path.write_bytes(content)
    file = {'path': 'input.xml', 'sha256': sha256(content).hexdigest()}
    writer = RecordWriter(tmp_path / 'records.sqlite', 'xml-fixture', cancelled, lambda **kwargs: None, [])
    previous = data_xml.BLOCK_BYTES
    data_xml.BLOCK_BYTES = block_bytes
    try:
        data_xml.import_xml(path, file, writer)
    except BaseException:
        writer.close(commit=False)
        raise
    finally:
        data_xml.BLOCK_BYTES = previous
    return writer, path


def rows(writer):
    """
    Возвращает записи тестовой БД в порядке резервирования, не парся исходный XML.

    Args:
        writer: Открытый RecordWriter фикстуры.
    Returns:
        Список ID, значений, координат и родителя.
    """
    return [{'id': row[0], 'values': json.loads(row[1]), 'provenance': json.loads(row[2]), 'parent': row[3]}
            for row in writer.connection.execute('SELECT id,payload,provenance,parent FROM records ORDER BY ordinal')]


def test_namespaces_attributes_siblings_and_mixed_content(tmp_path):
    """
    Сохраняет URI/атрибуты, повторения и порядок текста вместе с разметкой.

    Args:
        tmp_path: Временная SQLite и источник.
    """
    content = b'<?xml version="1.0"?><r xmlns="urn:x" xmlns:p="urn:y">before<p:i p:a="001"/>after<!--note--><?job data?><p:i/>tail</r>'
    writer, path = capture(tmp_path, content, block_bytes=7)
    try:
        stored = rows(writer)
        assert len(writer.collections) == 1
        document, root = stored[:2]
        assert document['values']['kind'] == 'document'
        assert root['values']['name'] == '{urn:x}r'
        assert root['values']['namespaces'] == {'': 'urn:x', 'p': 'urn:y'}
        children = [row for row in stored if row['parent'] == root['id']]
        assert [row['values']['kind'] for row in children] == ['text', 'element', 'text', 'comment', 'processing-instruction', 'element', 'text']
        assert [row['values']['position'] for row in children] == list(range(7))
        first, second = [row for row in children if row['values']['kind'] == 'element']
        assert first['values']['attributes'] == {'{urn:y}a': '001'}
        assert first['values']['namespaceURI'] == 'urn:y'
        assert first['values']['localName'] == 'i'
        assert first['id'] != second['id']
        assert first['provenance']['xmlPath'] == '/*[1]/*[1]'
        assert second['provenance']['xmlPath'] == '/*[1]/*[2]'
        assert all(row['provenance']['sourceHash'] == sha256(content).hexdigest() for row in stored)
        assert all(row['provenance']['locatorAccuracy'] == 'parser-callback-start' for row in stored)
        assert path.read_bytes() == content
    finally:
        writer.close()


@pytest.mark.parametrize('encoding', ['utf-8', 'utf-16'])
def test_xml_encoding_entities_cdata_and_short_blocks(tmp_path, encoding):
    """
    XML-декларация и кодовые точки могут пересекать любой входной блок.

    Args:
        tmp_path: Временные источник и staging БД.
        encoding: Одна из поддерживаемых декларацией кодировок.
    """
    text = '<?xml version="1.0" encoding="' + encoding + '"?><root>привет&amp;<![CDATA[<ещё>]]>🙂</root>'
    writer, _ = capture(tmp_path, text.encode(encoding), block_bytes=1)
    try:
        values = [row['values']['text'] for row in rows(writer) if row['values']['kind'] == 'text']
        assert ''.join(values) == 'привет&<ещё>🙂'
        declaration = next(iter(writer.collections.values()))['xmlDeclaration']
        assert declaration['encoding'].lower() == encoding
    finally:
        writer.close()


def test_text_chunk_records_do_not_depend_on_read_boundaries(tmp_path):
    """
    У большого текста сохраняются точные значения и логические смещения при разных блоках.

    Args:
        tmp_path: Изолированные каталоги двух способов чтения.
    """
    content = ('<r>' + 'аб🙂' * 17000 + '<x/>tail</r>').encode()
    results = []
    for number, block in enumerate([257, 65536]):
        folder = tmp_path / str(number)
        folder.mkdir()
        writer, _ = capture(folder, content, block_bytes=block)
        try:
            results.append([(r['id'], r['parent'], r['values'],
                             {key: r['provenance'].get(key) for key in ('pointer', 'xmlPath', 'textRun', 'textOffset', 'textChunkCharacters')})
                            for r in rows(writer)])
        finally:
            writer.close()
    assert results[0] == results[1]
    text_rows = [item for item in results[0] if item[2]['kind'] == 'text']
    assert ''.join(row[2]['text'] for row in text_rows) == 'аб🙂' * 17000 + 'tail'
    assert max(len(row[2]['text']) for row in text_rows) == 16384
    assert [row[3]['textOffset'] for row in text_rows[:4]] == [0, 16384, 32768, 49152]


@pytest.mark.parametrize('content,code', [
    (b'<root>', 'XML_PARSE'),
    (b'<r><x></r>', 'XML_PARSE'),
    (b'<r/><extra/>', 'XML_PARSE'),
    (b'<!DOCTYPE r><r/>', 'XML_FORBIDDEN'),
    (b'<!DOCTYPE r [<!ENTITY x "hello">]><r>&x;</r>', 'XML_FORBIDDEN'),
    (b'<!DOCTYPE r SYSTEM "https://invalid.example/never"><r/>', 'XML_FORBIDDEN'),
    (b'<r>&undefined;</r>', 'XML_PARSE'),
    (b'<?xml version="1.0" encoding="iso-8859-1"?><r/>', 'XML_ENCODING'),
    (b'<r>' * 65 + b'</r>' * 65, 'DEPTH_LIMIT'),
    (b'<r a="' + b'x' * (1048576 + 65536) , 'TOKEN_LIMIT'),
])
def test_invalid_or_forbidden_xml_is_explicit(tmp_path, content, code):
    """
    Повреждения и ограничения не превращаются в успешный частичный импорт.

    Args:
        tmp_path: Изолированный источник отказа.
        content: Синтетический запрещённый/повреждённый XML.
        code: Ожидаемый устойчивый код ошибки.
    """
    with pytest.raises(DataError) as error:
        capture(tmp_path, content)
    assert error.value.code == code


def test_cancellation_between_blocks(tmp_path):
    """
    Отмена проверяется до следующего чтения без дочитывания большого файла.

    Args:
        tmp_path: Изолированные XML и staging БД.
    """
    checks = 0

    def cancelled():
        """
        Требует остановить импорт после нескольких первых операций записи/чтения.

        Returns:
            True после фиксированного количества обращений.
        """
        nonlocal checks
        checks += 1
        return checks >= 6

    with pytest.raises(DataError) as error:
        capture(tmp_path, b'<root>' + b'<item/>' * 10000 + b'</root>', block_bytes=100, cancelled=cancelled)
    assert error.value.code == 'CANCELLED'


def test_unique_names_are_bounded(tmp_path, monkeypatch):
    """
    Уникальные имена не создают растущий вместе с файлом intern-кэш.

    Args:
        tmp_path: Источник с разными именами.
        monkeypatch: Уменьшает квоту имён для короткой проверки.
    """
    monkeypatch.setattr(data_xml, 'MAX_NAMES', 4)
    with pytest.raises(DataError) as error:
        capture(tmp_path, b'<r><a/><b/><c/><d/></r>')
    assert error.value.code == 'SCHEMA_LIMIT'


def test_many_siblings_use_one_collection(tmp_path):
    """
    Завершённые элементы не накапливаются ни в дереве, ни в коллекциях схемы.

    Args:
        tmp_path: Реальная staging БД для повторяющихся записей.
    """
    writer, _ = capture(tmp_path, b'<root>' + b'<item id="001"/>' * 5000 + b'</root>')
    try:
        assert len(writer.collections) == 1
        assert writer.count == 5002
        assert writer.connection.execute('SELECT COUNT(*) FROM records WHERE parent IS NOT NULL').fetchone()[0] == 5001
    finally:
        writer.close()


def test_reader_reuses_buffer_and_stops_at_input_budget(tmp_path, monkeypatch):
    """
    Чтение ограничено одним буфером; превышение входа обнаруживается на лишнем байте.

    Args:
        tmp_path: Временная настоящая SQLite.
        monkeypatch: Уменьшает входной лимит без создания гигабайтного файла.
    """
    content = b'<root>' + b'<item/>' * 10000 + b'</root>'
    buffers, amounts = set(), []

    class Source:
        """Тестовый captured источник без метода eager-read."""

        def open(self, mode):
            """
            Открывает только ограниченный readinto поток.

            Args:
                mode: Ожидаемый бинарный режим rb.
            Returns:
                Новый BytesIO с учётом размеров и идентичности буфера.
            """
            assert mode == 'rb'

            class Reader(io.BytesIO):
                """Отмечает чтения в единственный исходный bytearray."""

                def readinto(self, buffer):
                    """
                    Сохраняет идентичность backing buffer и число прочитанных байтов.

                    Args:
                        buffer: View того же переиспользуемого bytearray.
                    Returns:
                        Реальное число прочитанных байтов.
                    """
                    buffers.add(id(buffer.obj))
                    count = super().readinto(buffer)
                    amounts.append(count)
                    return count

                def read(self, *arguments):
                    """
                    Запрещает незаметный переход к чтению всего источника.

                    Args:
                        arguments: Незапрашиваемые параметры обычного read.
                    Raises:
                        AssertionError: Если importer вызвал read вместо readinto.
                    """
                    raise AssertionError('Use bounded readinto')

            return Reader(content)

    monkeypatch.setattr(data_xml, 'MAX_INPUT_BYTES', 65536 + 10)
    writer = RecordWriter(tmp_path / 'budget.sqlite', 'xml-fixture', lambda: False, lambda **kwargs: None, [])
    try:
        with pytest.raises(DataError) as error:
            data_xml.import_xml(Source(), {'path': 'input.xml', 'sha256': sha256(content).hexdigest()}, writer)
        assert error.value.code == 'INPUT_LIMIT'
        assert sum(amounts) == data_xml.MAX_INPUT_BYTES + 1
        assert len(buffers) == 1
        assert max(amounts) <= 65536
    finally:
        writer.close(commit=False)


def test_oversized_attributes_stay_explicit_record_failure(tmp_path):
    """
    XML не обходит ограничение одной сохранённой записи.

    Args:
        tmp_path: Изолированные источник и staging SQLite.
    """
    # One completed token can reach the callback inside the final bounded block;
    # the writer must still reject its escaped record instead of truncating it.
    with pytest.raises(DataError) as error:
        capture(tmp_path, b'<r a="' + b'x' * 1048576 + b'"/>')
    assert error.value.code == 'RECORD_LIMIT'


def test_many_attributes_keep_field_limit(tmp_path):
    """
    Частичный импорт большого элемента не скрывает превышение лимита его полей.

    Args:
        tmp_path: Изолированный источник с большим открывающим тегом.
    """
    attributes = b' '.join(('a' + str(number) + '="x"').encode() for number in range(1001))
    with pytest.raises(DataError) as error:
        capture(tmp_path, b'<r ' + attributes + b'/>')
    assert error.value.code == 'FIELD_LIMIT'


@pytest.mark.parametrize('size,attributes', [(4097, 0), (20000, 1000)])
def test_namespace_uri_cannot_amplify_every_attribute(tmp_path, size, attributes):
    """
    Отказывается от крупного URI на декларации до записи квалифицированных атрибутов.

    Args:
        tmp_path: Временные XML и staging БД.
        size: Число ASCII-байтов URI сверх допустимых 4096.
        attributes: Количество атрибутов с общим длинным namespace.
    """
    uri = 'u' * size
    values = ' '.join('p:a' + str(number) + '="x"' for number in range(attributes))
    content = ('<r xmlns:p="' + uri + '" ' + values + '/>').encode()
    with pytest.raises(DataError) as error:
        capture(tmp_path, content)
    assert error.value.code == 'SCHEMA_LIMIT'
