"""Legacy SQL transport must not change snapshot provenance or relax other inputs."""
from hashlib import sha256
from io import BytesIO
from pathlib import Path

import pytest

from atlas.code_tree_adapter import _send_files
from atlas.prepared_sources import SourceCapture
from atlas.source_viewer import SourceError, read_node_source
from atlas.sql_encodings import decode_legacy_sql


@pytest.mark.parametrize('token,codec,name', [
    ('euc_jp', 'euc_jp', '東京'), ('big5', 'big5', '中文'), ('sjis', 'shift_jis', '東京'),
    ('euc_cn', 'gb2312', '中文'), ('euc_kr', 'euc_kr', '한국'), ('gb18030', 'gb18030', '中文'),
    ('report.win1252', 'cp1252', 'français'),
])
def test_raw_hash_capture_and_line_anchors(tmp_path, token, codec, name):
    """The worker sees UTF-8, but saved evidence and the viewer agree on the original bytes."""
    path = tmp_path / f'{token}.sql'
    text = f'-- table\r\ncreate table {name} (x int);\r\n'
    raw = text.encode(codec)
    path.write_bytes(raw)
    stream = BytesIO()
    capture = SourceCapture()
    inventory = dict(files=[path.name], truncated=False)
    records, diag = _send_files(stream, tmp_path, inventory, capture=capture)
    assert diag['sourceScan']['transcodedSql'] == {path.name: codec}
    assert stream.getvalue().endswith(text.encode() + b'END\n')
    assert capture.snapshot.files == ((path.name, raw),)
    source = read_node_source(tmp_path, dict(file=path.name, line=2), 'r', include_syntax=False)
    assert source['text'] == text and source['line'] == 2
    assert records[path.name].digest == source['sourceByteHash'] == sha256(raw).hexdigest()
    _, unchanged = _send_files(BytesIO(), tmp_path, inventory, records)
    assert unchanged['transfer']['put'] == 0
    path.write_bytes(text.encode())
    _, changed = _send_files(BytesIO(), tmp_path, inventory, records)
    assert changed['transfer']['put'] == 1 and 'transcodedSql' not in changed['sourceScan']


@pytest.mark.parametrize('file,raw', [('big5.py', b'\xff'), ('data.sql', b'\x80'),
                                     ('almostwin1252.sql', b'\x80'), ('win1252.sql', b'\x80\0x'),
                                     ('big5.sql', b'\x81')])
def test_undeclared_and_malformed_bytes_stay_visible(tmp_path, file, raw):
    """A failure is neither silently replaced nor treated as an empty successful source."""
    (tmp_path / file).write_bytes(raw)
    records, diag = _send_files(BytesIO(), tmp_path, dict(files=[file], truncated=False))
    assert not records and diag['issues'][0]['reason'] == 'INVALID_ENCODING'
    with pytest.raises(SourceError):
        read_node_source(tmp_path, dict(file=file), 'snap', include_syntax=False)


def test_euc_tw_requires_reversible_system_converter(monkeypatch):
    """An absent converter or lossy conversion must not manufacture a decoded source."""
    import atlas.sql_encodings as sql

    def missing(*args):
        raise FileNotFoundError

    path = Path('euc_tw.sql')
    monkeypatch.setattr(sql, '_iconv', missing)
    assert decode_legacy_sql(path, b'\xa1\xa1') is None
    monkeypatch.setattr(sql, '_iconv', lambda *_: b'?')
    assert decode_legacy_sql(path, b'\xa1\xa1') is None
