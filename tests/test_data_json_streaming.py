"""Block boundaries preserve JSON events without retaining a complete journal."""
from decimal import Decimal
from io import BytesIO
import ijson
import pytest
from atlas.data_json import GuardedJSON, json_events, BLOCK_BYTES, EVENT_BYTES
from atlas.data_models import DataError, MAX_RECORD_BYTES


class ShortSource(BytesIO):
    """Record reusable storage while forcing arbitrarily short source reads."""

    def __init__(self, content, width):
        """
        Initialize a bounded-read fixture.

        Args:
            content: Exact immutable source bytes, owned by the fixture.
            width: Maximum bytes returned by each readinto call.
        """
        super().__init__(content)
        self.width = width
        self.buffers = set()
        self.maximum = 0

    def read(self, *args):
        """
        Reject hidden eager byte reads.

        Args:
            args: Any legacy read arguments, which are forbidden for this fixture.
        Raises:
            AssertionError: The implementation stopped using readinto.
        """
        raise AssertionError('Use reusable readinto storage')

    def readinto(self, buffer):
        """
        Fill only the admitted prefix and record its underlying allocation.

        Args:
            buffer: Caller-owned writable bytes or memoryview.
        Returns:
            Actual number of bytes copied, including zero at EOF.
        """
        self.buffers.add(id(buffer.obj if isinstance(buffer, memoryview) else buffer))
        self.maximum = max(self.maximum, len(buffer))
        return super().readinto(memoryview(buffer)[:self.width])


@pytest.mark.parametrize('backend_name', ['python', 'yajl2_c'])
@pytest.mark.parametrize('width', [1, 2, 3, 65536])
def test_boundaries_bom_unicode_escape_and_decimals(monkeypatch, backend_name, width):
    """
    Preserve tokens and exact numbers across every short-read boundary.

    Args:
        monkeypatch: Select one installed ijson backend for this isolated test.
        backend_name: Python or C backend whose feed contract is exercised.
        width: Forced maximum source-read length, including split UTF-8 BOM.
    """
    try:
        backend = ijson.get_backend(backend_name)
    except ImportError:
        pytest.skip('Backend unavailable: ' + backend_name)
    monkeypatch.setattr(ijson, 'basic_parse_coro', backend.basic_parse_coro)
    monkeypatch.setattr(ijson, 'backend', backend_name)
    raw = b'\xef\xbb\xbf' + '[{"text":"Привет\\n\\u263a","n":1.230000000000000000001}]'.encode()
    source = ShortSource(raw, width)
    values = list(json_events(GuardedJSON(source, lambda: False), False))
    assert ('string', 'Привет\n☺') in values
    assert ('number', Decimal('1.230000000000000000001')) in values
    assert len(source.buffers) == 1 and source.maximum <= BLOCK_BYTES


@pytest.mark.parametrize('backend_name', ['python', 'yajl2_c'])
def test_dense_events_are_delivered_in_small_batches(monkeypatch, backend_name):
    """
    Keep pending events bounded independently of a large numeric-array length.

    Args:
        monkeypatch: Replace only the parser's output list with a measured equivalent.
        backend_name: Exercise bounded pending events through each available feed path.
    """
    try:
        backend = ijson.get_backend(backend_name)
    except ImportError:
        pytest.skip('Backend unavailable: ' + backend_name)
    monkeypatch.setattr(ijson, 'basic_parse_coro', backend.basic_parse_coro)
    monkeypatch.setattr(ijson, 'backend', backend_name)
    class Events(list):
        """Record peak queued events while preserving the coroutine send contract."""
        peak = 0

        def send(self, value):
            """
            Append one event and retain only the peak length metric.

            Args:
                value: One event delivered synchronously by the parser.
            """
            self.append(value)
            self.peak = max(self.peak, len(self))

    pending = Events()
    monkeypatch.setattr(ijson, 'sendable_list', lambda: pending)
    source = ShortSource(b'[' + b'0,' * 200000 + b'1]', BLOCK_BYTES)
    assert sum(1 for _ in json_events(GuardedJSON(source, lambda: False), False)) == 200003
    assert pending.peak <= EVENT_BYTES + 2


@pytest.mark.parametrize('raw,code', [
    (b'["' + b'x' * (MAX_RECORD_BYTES + 1) + b'"]', 'TOKEN_LIMIT'),
    (b'[' * 65 + b'0' + b']' * 65, 'DEPTH_LIMIT'),
])
def test_preparse_limits_survive_block_refactor(raw, code):
    """
    Refuse oversized tokens and deep nesting before supplying the offending window.

    Args:
        raw: Invalid or excessive source bytes kept outside parser buffers.
        code: Stable data-import error expected by clients.
    """
    with pytest.raises(DataError) as error:
        list(json_events(GuardedJSON(ShortSource(raw, BLOCK_BYTES), lambda: False), False))
    assert error.value.code == code


def test_cancel_between_buffer_windows():
    """
    A cancellation does not require waiting for another operating-system read.
    """
    cancelled = False
    reader = GuardedJSON(ShortSource(b'[0,1,2]', BLOCK_BYTES), lambda: cancelled)
    reader.read(1)
    cancelled = True
    with pytest.raises(DataError) as error:
        reader.read(1)
    assert error.value.code == 'CANCELLED'


def test_large_journal_is_imported_as_disk_records(tmp_path):
    """
    Import a journal larger than 1 MiB through the real store and query its steps.

    Args:
        tmp_path: Separate source and private state directories for the fixture.
    """
    from atlas.data_store import DataMapStore
    from test_data_maps import build, collections, query
    root = tmp_path / 'source'
    root.mkdir()
    path = root / 'journal.json'
    with path.open('w') as stream:
        stream.write('{"journal":{"steps":[')
        for index in range(12000):
            if index:
                stream.write(',')
            stream.write('{"id":' + str(index) + ',"note":"' + 'x' * 100 + '"}')
        stream.write(']}}')
    assert path.stat().st_size > MAX_RECORD_BYTES
    store = DataMapStore(tmp_path / 'state')
    try:
        overview = build(store, root, ['journal.json'])
        steps = next(item for item in collections(store, overview) if item['count'] == 12000)
        records = query(store, overview, 'records', collectionId=steps['id'])['items']
        assert records[0]['values']['id'] == 0
        assert records[0]['provenance']['pointer'] == '/journal/steps/0'
    finally:
        store.close()
