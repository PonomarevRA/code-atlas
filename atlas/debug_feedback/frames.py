"""Recognize bounded stack locations in imported diagnostics without opening files."""

import re

MAX_DETAIL_CHARS = 2048
MAX_FRAMES = 8
_LINE = r"(?P<line>[1-9][0-9]{0,8})"
_COLUMN = r"(?P<column>[1-9][0-9]{0,8})"
_PY_NAME = r"(?P<function>[\w.<>]+)"
_JS_LOCATION = rf"(?P<file>[^()]+?\.[cm]?[jt]sx?):{_LINE}:{_COLUMN}"

# Match whole lines. A bare filename in a source snippet or an assertion message
# is not a stack location. pytest also prints a final location without a function.
_PATTERNS = (
    ("python", re.compile(rf'File "(?P<file>[^"]+\.pyw?)", line {_LINE}(?:, in {_PY_NAME})?')),
    ("pytest", re.compile(rf"(?P<file>\S+\.py):{_LINE}:(?: in {_PY_NAME})?")),
    ("pytest", re.compile(rf"(?P<file>\S+\.py):{_LINE}: (?:[\w.]*(?:Error|Exception)|Failed)(?:: .*)?")),
    ("dotnet", re.compile(
        rf"at (?P<function>[\w.<>+$|,\x60\[\]-]+)\([^()]*\) in (?P<file>.+\.(?:cs|fs|vb)):line {_LINE}"
    )),
    ("jvm", re.compile(
        rf"at (?P<function>[\w.$<>/@-]+)\((?P<file>[^()]+\.(?:java|kt|kts|scala|groovy)):{_LINE}\)"
    )),
    ("javascript", re.compile(rf"at (?:async )?(?P<function>[\w.$<>]+) \({_JS_LOCATION}\)")),
    ("javascript", re.compile(rf"at (?:async )?(?P<file>[^\s()]+\.[cm]?[jt]sx?):{_LINE}:{_COLUMN}")),
)


def _valid_path(file: str) -> bool:
    """
    Allow local and CI paths as inert text, excluding schemes and parent segments.

    Treat both separators as path boundaries even on a non-Windows host.
    """
    if len(file) > 512 or not file.isprintable() or file != file.strip():
        return False
    path = file.replace("\\", "/")
    if re.match(r"^[A-Za-z]:/", path):
        path = path[2:]
    if ":" in path or "//" in path or any(c in path for c in "<>?#%"):
        return False
    return ".." not in path.split("/")


def _frame(text: str) -> dict | None:
    """
    Decode one complete diagnostic line or return None for an unsupported shape.
    """
    for kind, pattern in _PATTERNS:
        match = pattern.fullmatch(text)
        if match is None:
            continue
        if not _valid_path(match["file"]):
            return None
        frame = {"file": match["file"], "line": int(match["line"]), "format": kind}
        fields = match.groupdict()
        if fields.get("function"):
            frame["function"] = fields["function"]
        if fields.get("column"):
            frame["column"] = int(fields["column"])
        return frame
    return None


def extract_frames(details: str) -> list[dict]:
    """
    Return up to eight distinct reported locations in diagnostic order.

    Python prints the exception site last. Preserve its outer caller plus the
    seven nearest locations. The other formats report the innermost site first.
    """
    locations = {}
    innermost_last = False
    if len(details) > MAX_DETAIL_CHARS:
        # A partially retained coordinate might point to a different line.
        details = details[:MAX_DETAIL_CHARS].rpartition("\n")[0]
    for raw in details.split("\n"):
        frame = _frame(raw.removesuffix("\r").strip(" \t"))
        if frame is None:
            continue
        if not locations:
            innermost_last = frame["format"] in {"python", "pytest"}
        key = (frame["file"].replace("\\", "/"), frame["line"], frame.get("column"))
        if innermost_last:
            # Recursion can revisit a location. Keep its final position and
            # retain the function if pytest repeats only the file and line.
            earlier = locations.pop(key, None)
            if earlier and not frame.get("function"):
                frame = earlier
        locations.setdefault(key, frame)
        if not innermost_last and len(locations) == MAX_FRAMES:
            break
    frames = list(locations.values())
    if len(frames) > MAX_FRAMES:
        return frames[:1] + frames[-(MAX_FRAMES - 1):]
    return frames
