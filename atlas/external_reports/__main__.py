"""Offline, opt-in CI comparison of two SARIF reports."""

import argparse
import json
import os
from pathlib import Path
import stat
import sys

from . import MAX_REPORT_BYTES, ReportError, compare_reports, parse_report
from .limits import parse_json


def _read(path: Path) -> bytes:
    """
    Read a bounded regular file selected by the caller, never a report-provided URL.
    """
    if not path.is_file():
        raise ReportError("Expected a regular local file")
    with path.open('rb') as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_REPORT_BYTES:
            raise ReportError("Expected a regular file of at most 32 MiB")
        return source.read(MAX_REPORT_BYTES + 1)


def main(argv: list[str] | None = None) -> int:
    """
    Emit a privacy-preserving JSON comparison and apply only explicit CI policy.

    Args:
        argv: Optional command arguments, defaulting to the current process.
    Returns:
        Return 2 on invalid input. For a valid comparison, return 3 on requested
        incomparability, then 1 on requested new findings, otherwise zero.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('before', type=Path)
    parser.add_argument('after', type=Path)
    parser.add_argument('--source-root', default='', help='Lexical root for absolute source URIs')
    parser.add_argument('--history', type=Path, action='append', default=[], help='Earlier SARIF, repeatable')
    parser.add_argument('--before-coverage', type=Path, help='Trusted baseline coverage JSON')
    parser.add_argument('--after-coverage', type=Path, help='Trusted current coverage JSON')
    parser.add_argument('--fail-on-new', action='store_true', help='Exit 1 for new or returned diagnostics')
    parser.add_argument('--fail-on-incomparable', action='store_true',
                        help='Exit 3 for incomparable findings, taking precedence over --fail-on-new')
    args = parser.parse_args(argv)
    try:
        before = parse_report(_read(args.before), source_root=args.source_root)
        after = parse_report(_read(args.after), source_root=args.source_root)
        if args.before_coverage:
            before['coverage'] = parse_json(_read(args.before_coverage))
        if args.after_coverage:
            after['coverage'] = parse_json(_read(args.after_coverage))
        previous = (parse_report(_read(path), source_root=args.source_root) for path in args.history)
        result = compare_reports(before, after, history=previous)
    except (ReportError, OSError):
        print('Invalid, unsupported or unreadable SARIF or coverage input', file=sys.stderr)
        return 2
    json.dump(result, sys.stdout, separators=(',', ':'))
    print()
    if args.fail_on_incomparable and result['counts']['incomparable']:
        return 3
    return 1 if args.fail_on_new and result['newCount'] else 0


if __name__ == '__main__':
    sys.exit(main())
