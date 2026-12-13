"""Read Atlas Ghidra v1 JSON as static data, without loading a project or plugin."""

import hashlib
import json
from pathlib import Path
import re


def _text(value, limit=512):
    """Reject malformed text and bounded fields instead of clipping identifiers."""
    if not isinstance(value, str) or len(value) > limit or "\x00" in value:
        raise ValueError("Invalid Ghidra text")
    value.encode("utf-8")
    return value


def _array(value, limit):
    """Bound record counts independently of the export byte budget."""
    if not isinstance(value, list) or len(value) > limit:
        raise ValueError("Invalid Ghidra list")
    return value


def _address(value):
    """Require a 64-bit unsigned hexadecimal address to preserve JSON precision."""
    if not isinstance(value, str) or not re.fullmatch(r"0x[0-9a-fA-F]{1,16}", value):
        raise ValueError("Invalid Ghidra address")
    return int(value, 16)


def _relative(value, base):
    """Convert only in the export's declared address space."""
    address = _address(value)
    if address < base:
        raise ValueError("Address precedes Ghidra image base")
    return hex(address - base)


def _range(value, base):
    """Retain the original half-open interval as image-relative offsets."""
    if not isinstance(value, list) or len(value) != 2 or _address(value[1]) <= _address(value[0]):
        raise ValueError("Invalid Ghidra range")
    return [_relative(point, base) for point in value]


def _detail(row, base, metadata):
    """Keep instructions, CFG, P-code and unaddressed C tokens distinct."""
    representations = {}
    for key in ("listing", "pcode"):
        lines = []
        for record in _array(row.get(key, []), 32768):
            offset = _relative(record["address"], base)
            lines.append(f"{offset}  {_text(record['text'], 4096)}")
        if lines:
            representations[key] = "\n".join(lines)
    blocks = []
    for block in _array(row.get("blocks", []), 4096):
        start, end = _range(block["range"], base)
        outgoing = [_relative(point, base) for point in _array(block["successors"], 4096)]
        blocks.append({"start": start, "endExclusive": end, "successors": outgoing})
    if blocks:
        metadata["blocks"] = blocks
        representations["blocks"] = "\n".join(
            f"[{block['start']}, {block['endExclusive']}) -> {', '.join(block['successors'])}" for block in blocks)
    if row.get("pseudocode"):
        representations["pseudocode"] = _text(row["pseudocode"], 512 << 10)
    calls = []
    for call in _array(row.get("calls", []), 8192):
        if call["kind"] not in ("direct", "indirect"):
            raise ValueError("Invalid call kind")
        target = call.get("target")
        if call["kind"] == "indirect" and target is not None:
            raise ValueError("Indirect target is not direct evidence")
        calls.append({"offset": _relative(call["address"], base), "kind": call["kind"],
                      "target": _relative(target, base) if target is not None else None})
    metadata["calls"] = calls
    tokens = []
    for token in _array(row.get("tokens", []), 32768):
        address = token.get("address")
        tokens.append({"text": _text(token["text"], 4096),
                       "offset": _relative(address, base) if address is not None else None})
    if tokens:
        metadata["tokens"] = tokens
    # Large evidence lists do not fit inline in a symbol search response.
    for key in ("tokens", "calls", "blocks"):
        records = metadata.get(key, [])
        if len(json.dumps(records)) > 2048:
            representations[key + "Json"] = json.dumps(records, ensure_ascii=False)
            metadata[key + "Count"] = len(metadata.pop(key))
    return representations


def _function(row, info, base, target):
    """Scope entry offsets to one declared image revision, slice and address space."""
    offset = _relative(row["entry"], base)
    sid = f"{info['sliceId']}:{info['addressSpace']}:{offset}"
    if target and sid != target:
        return None
    metadata = {"offset": offset, "addressSpace": info["addressSpace"], "unit": "byte",
                "ranges": [_range(pair, base) for pair in _array(row.get("ranges", []), 128)],
                "exported": row.get("exported") is True,
                "preparable": any(row.get(k) for k in ("listing", "pseudocode", "blocks", "pcode"))}
    if row.get("error"):
        metadata["decompilationError"] = _text(row["error"])
    name = _text(row["name"])
    if not name:
        raise ValueError("Unnamed Ghidra function")
    return {"id": sid, "name": name, "kind": "function", "metadata": metadata,
            "representations": _detail(row, base, metadata) if target else {}}


def analyze(path: Path, *, symbol_id=None) -> dict:
    """Parse an offline export. Its image hash is declared, not independently verified."""
    with path.open("rb") as stream:
        raw = stream.read((8 << 20) + 1)
    if len(raw) > 8 << 20:
        raise ValueError("Ghidra export exceeds limit")
    doc = json.loads(raw)
    if not isinstance(doc, dict) or doc.get("schema") != "atlas-ghidra-v1":
        raise ValueError("Unsupported Ghidra schema")
    keys = ("language", "compilerSpec", "ghidraVersion", "sliceId", "addressSpace", "imageSha256")
    info = {key: _text(doc.get(key), 128) for key in keys}
    if not re.fullmatch("[0-9a-fA-F]{64}", info["imageSha256"]):
        raise ValueError("Invalid exported image hash")
    for key in ("sliceId", "addressSpace"):
        if not re.fullmatch("[a-zA-Z0-9._-]{1,64}", info[key]):
            raise ValueError("Invalid Ghidra namespace")
    base = _address(doc.get("imageBase"))
    info.update(imageBase=hex(base), imageHashVerified=False, exportSha256=hashlib.sha256(raw).hexdigest(),
                analysis=_text(doc.get("analysis", ""), 1024), schema=doc["schema"])
    imports = _array(doc.get("imports", []), 4096)
    info["importCount"] = len(imports)
    symbols = {}
    for i, name in enumerate(imports):
        sid = f"import:{i}"
        if not symbol_id or sid == symbol_id:
            symbols[sid] = {"id": sid, "name": _text(name), "kind": "import",
                            "metadata": {"preparable": False}, "representations": {}}
    diagnostics = ["export-truncated"] if doc.get("truncated") else []
    for i, row in enumerate(_array(doc.get("functions"), 4096)):
        try:
            symbol = _function(row, info, base, symbol_id)
            if symbol is None:
                continue
            if symbol["id"] in symbols:
                raise ValueError("Duplicate Ghidra entry")
            if "decompilationError" in symbol["metadata"]:
                diagnostics.append(f"function-{i}-decompilation-incomplete")
            symbols[symbol["id"]] = symbol
        except (KeyError, TypeError, ValueError, AttributeError):
            diagnostics.append(f"function-{i}-invalid")
    if symbol_id and not symbols:
        diagnostics.append("symbol-not-found")
    return {"format": "ghidra", "architecture": info["language"], "metadata": info,
            "symbols": list(symbols.values()), "diagnostics": diagnostics}
