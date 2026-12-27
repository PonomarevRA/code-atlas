"""Offline analyzer report import. No code, external tools or network resources are run."""

from hashlib import sha256

from .compare import compare_reports
from .graphify import read_graph
from .limits import MAX_REPORT_BYTES, ReportError, parse_json
from .sarif import read_sarif

__all__ = ['MAX_REPORT_BYTES', 'ReportError', 'compare_reports', 'parse_report']


def parse_report(data: bytes, *, source_root: str = '') -> dict:
    """
    Import local SARIF 2.1.0 or Graphify graph.json bytes atomically.

    Args:
        data: Original uncompressed UTF-8 report, up to MAX_REPORT_BYTES.
        source_root: Optional absolute checkout prefix for lexical mapping only.
    Returns:
        Report digest, format, metadata, findings and separate graph nodes and edges.
        Text fields are untrusted plain data and require escaping in any renderer.
    Raises:
        ReportError: Unsupported, invalid or oversized input.
    """
    raw = parse_json(data)
    digest = sha256(data).hexdigest()
    if 'runs' in raw and 'nodes' not in raw:
        report = read_sarif(raw, source_root, digest)
    elif 'nodes' in raw and 'runs' not in raw:
        report = read_graph(raw, source_root)
    else:
        raise ReportError("Expected SARIF 2.1.0 or Graphify graph.json")
    report['digest'] = digest
    return report
