"""Small, attributed excerpts from author-maintained root files, captured at build time."""

from hashlib import sha256
import json
from pathlib import Path
import re
import tomllib

from .source_viewer import SourceError, _read_regular_file

# Suppress a whole excerpt on common credential markers; this is a heuristic.
_SENSITIVE = re.compile(
    r'password|passwd|secret|credential|private[ _-]?key|token\b|api[ _-]?key|bearer\s+|'
    r'authorization\s*:|://[^\s/]+@|\b[A-Za-z0-9_+-]{40,}\b', re.I)
_HEADING = re.compile(r'^#{1,6}\s+(.+)$')
_TOPICS = {
    'startup': r'запуск|быстрый старт|quick ?start|getting started|running|run|usage|использование',
    'configuration': r'настройк\w*|конфигураци\w*|configuration|configure|settings|environment',
    'glossary': r'термины|словарь|глоссарий|glossary|terminology',
}
_SECTION = {key: re.compile(r'^(?:' + names + r')\b', re.I) for key, names in _TOPICS.items()}
_NAV = re.compile(r'!?\[[^\]\n]*\]\([^\n)]*\)|https?://\S+|[*_·|•]+')
_LOCALE = re.compile(r'^(?:english|русский|ru|en|中文|日本語|deutsch|français|español)\s*\.?$', re.I)


def _excerpt(kind, path, digest, text, line, end):
    """Keep the original file hash and inclusive line range for a literal quotation."""
    origin = {'kind': kind, 'path': path, 'sourceHash': digest}
    if line:
        origin.update(line=line, endLine=end)
    return {'text': text, 'provenance': [origin]}


def _manifest(root):
    """Prefer explicit package descriptions and locate only unambiguous single-line literals."""
    for name in ('pyproject.toml', 'package.json'):
        try:
            content = _read_regular_file(root, Path(name), 64 * 1024)
            text = content.decode('utf-8-sig')
            if name.endswith('.toml'):
                description = tomllib.loads(text).get('project', {}).get('description')
            else:
                description = json.loads(text).get('description')
        except (SourceError, UnicodeError, ValueError, RecursionError, AttributeError):
            continue
        if not isinstance(description, str) or not description.strip() or _SENSITIVE.search(description):
            continue
        lines = [i for i, s in enumerate(text.splitlines(), 1) if 'description' in s and description in s]
        line = lines[0] if len(lines) == 1 else None
        return _excerpt('snapshot-captured-manifest-description', name, sha256(content).hexdigest(),
                        description.strip()[:800], line, line)


def _purpose(lines, first_heading):
    """Read introductory prose before the first subsection, excluding badges and language menus."""
    for i, raw in enumerate(lines[:first_heading]):
        value = raw.strip()
        if not value or value.startswith(('#', '<', '!', '[', '|', '---', '===', '- ', '* ', '>')):
            continue
        if value.startswith(('```', '~~~')):
            break
        plain = _NAV.sub(' ', value).strip()
        if not plain or _LOCALE.fullmatch(plain) or re.fullmatch(r'[\W_]+', plain):
            continue
        last = i
        while last + 1 < first_heading:
            next_line = lines[last + 1].strip()
            if not next_line or next_line.startswith(('#', '<', '[', '!', '|', '```', '~~~')):
                break
            last += 1
        paragraph = ' '.join(' '.join(lines[i:last + 1]).split())
        if not _SENSITIVE.search(paragraph):
            return paragraph.strip('*_')[:800], i + 1, last + 1
        break


def _headings(lines):
    """Ignore Markdown headings inside code blocks and number lines from zero internally."""
    fence = None
    for index, line in enumerate(lines):
        value = line.strip()
        if value.startswith(('```', '~~~')):
            if not fence:
                fence = value[:3]
            elif value.startswith(fence):
                fence = None
        if not fence and (match := _HEADING.match(value)):
            yield index, match[1]


def _sections(lines, headings, path, digest):
    """Capture one bounded excerpt per known topic; prefer explicit run instructions."""
    notes = {}
    for i, (start, title) in enumerate(headings):
        kind = next((name for name, pattern in _SECTION.items() if pattern.match(title)), None)
        if not kind or (kind in notes and not title.lower().startswith(('запуск', 'run'))):
            continue
        stop = headings[i + 1][0] if i + 1 < len(headings) else len(lines)
        end = min(start + 25, stop)
        excerpt = '\n'.join(lines[start + 1:end]).strip()
        if not excerpt or _SENSITIVE.search(title) or _SENSITIVE.search(excerpt):
            continue
        note = _excerpt('snapshot-captured-readme-section', path, digest, excerpt[:1200], start + 1, end)
        note.update(kind=kind, title=title[:100], truncated=end < stop or len(excerpt) > 1200)
        notes[kind] = note
    return list(notes.values())


def capture_reading(root: Path) -> dict:
    """Capture root documentation without following links, executing examples or reading configs."""
    purpose = _manifest(root)
    notes = []
    for name in ('README.md', 'README.rst', 'README.txt', 'README'):
        try:
            content = _read_regular_file(root, Path(name), 64 * 1024)
            lines = content.decode('utf-8-sig').splitlines()
        except (SourceError, UnicodeError):
            continue
        digest = sha256(content).hexdigest()
        headings = list(_headings(lines))
        if not purpose:
            stop = next((i for i, _ in headings if lines[i].strip().startswith('##')), len(lines))
            if intro := _purpose(lines, stop):
                purpose = _excerpt('snapshot-captured-readme-excerpt', name, digest, *intro)
        notes = _sections(lines, headings, name, digest)
        if purpose or notes:
            break
    if purpose:
        purpose['status'] = 'captured'
    else:
        purpose = {'text': None, 'status': 'unknown', 'provenance': []}
    return {'version': 2, 'purpose': purpose, 'readingNotes': notes}
