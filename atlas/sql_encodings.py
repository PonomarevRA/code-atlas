"""Recover explicitly named legacy SQL scripts only after strict UTF-8 failed."""

import os
from pathlib import Path
import subprocess


# Never dispatch a codec supplied by the checkout. A complete filename token is
# a convention used by encoding test suites, not a general charset detector.
_CODECS = {
    'big5': 'big5', 'euc_cn': 'gb2312', 'euc_jp': 'euc_jp', 'euc_kr': 'euc_kr',
    'euc_tw': 'euc_tw', 'gb18030': 'gb18030', 'gbk': 'gbk',
    'shift_jis': 'shift_jis', 'sjis': 'shift_jis', 'win1252': 'cp1252', 'cp1252': 'cp1252',
}
_MAX_LEGACY_BYTES = 1 << 20


def _iconv(data: bytes, source: str, target: str) -> bytes:
    """Use a fixed system converter for EUC-TW, which lacks a standard Python codec."""
    if os.name != 'posix':
        raise OSError('No trusted system iconv path on this platform')
    return subprocess.run(['/usr/bin/iconv', '-f', source, '-t', target], input=data,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          cwd='/', env={'LC_ALL': 'C'}, timeout=2, check=True).stdout


def decode_legacy_sql(path: Path, raw: bytes) -> tuple[str, str] | None:
    """Require a named SQL file, strict round-trip and no embedded binary controls."""
    if path.suffix.lower() != '.sql' or len(raw) > _MAX_LEGACY_BYTES:
        return None
    token = path.stem.lower().rsplit('.', 1)[-1].replace('-', '_')
    codec = _CODECS.get(token)
    if not codec or any(byte < 32 and byte not in b'\t\r\n\f' for byte in raw):
        return None
    try:
        if codec == 'euc_tw':
            utf8 = _iconv(raw, 'EUC-TW', 'UTF-8')
            text = utf8.decode('utf-8')
            restored = _iconv(utf8, 'UTF-8', 'EUC-TW')
        else:
            text = raw.decode(codec)
            restored = text.encode(codec)
    except (UnicodeError, LookupError, OSError, subprocess.SubprocessError):
        return None
    if restored != raw or '\x00' in text:
        return None
    return text, codec
