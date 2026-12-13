"""Read native symbol tables directly. Never map, link or execute the image."""

from pathlib import Path
from struct import Struct

_MAX_FILE = 64 << 20
_MAX_SYMBOLS = 4096
_MAX_RECORDS = 200_000
_MACH = {
    bytes.fromhex("feedface"): (">", False), bytes.fromhex("cefaedfe"): ("<", False),
    bytes.fromhex("feedfacf"): (">", True), bytes.fromhex("cffaedfe"): ("<", True),
}
_FAT = {
    bytes.fromhex("cafebabe"): (">", False), bytes.fromhex("bebafeca"): ("<", False),
    bytes.fromhex("cafebabf"): (">", True), bytes.fromhex("bfbafeca"): ("<", True),
}


def detect(prefix: bytes) -> str | None:
    """Distinguish a class file's major version from a bounded fat slice count."""
    magic = prefix[:4]
    if magic == b"\x7fELF":
        return "elf"
    if magic[:2] == b"MZ":
        return "pe"
    if magic == bytes.fromhex("cafebabe") and len(prefix) >= 8 and int.from_bytes(prefix[6:8], "big") >= 45:
        return "jvm"
    if magic in _MACH or magic in _FAT:
        return "mach-o"
    return None


class _Reader:
    """All offsets are relative to one image slice."""

    def __init__(self, data: memoryview, order: str):
        """Keep a view to avoid copying fat slices."""
        self.data = data
        self.order = order

    def span(self, offset, size):
        """Fail on truncated data instead of accepting a short Python slice."""
        if offset < 0 or size < 0 or offset + size > len(self.data):
            raise ValueError("Invalid native image range")
        return self.data[offset:offset + size]

    def read(self, offset, fmt):
        """Read a fixed-size record in this slice's byte order."""
        record = Struct(self.order + fmt)
        return record.unpack(self.span(offset, record.size))

    def string(self, base, size, index):
        """Limit each name to 512 bytes and require a terminator in the table."""
        value = bytes(self.span(base, size)[index:index + 513])
        if b"\0" not in value:
            return ""
        return value.split(b"\0", 1)[0].decode("utf-8", "replace")


class _Catalog:
    """Share one scan budget across all slices, including duplicate tables."""

    def __init__(self, symbol_id):
        """Optionally filter to one symbol without changing its local ID."""
        self.target = symbol_id
        self.slices = []
        self.rows = {}
        self.diagnostics = []
        self.remaining = _MAX_RECORDS

    def records(self, count):
        """Stop malformed or exceptionally large tables at a predictable limit."""
        if count > self.remaining:
            raise ValueError("Native symbol scan budget exceeded")
        self.remaining -= count
        return range(count)

    def image(self, arch, base):
        """Record the unslid image base and distinguish repeated architectures."""
        self.slices.append({"index": len(self.slices), "architecture": arch, "imageBase": hex(base)})

    def emit(self, name, space, offset, *, exported=False, size=0, kind="function", prefer=False):
        """Deduplicate aliases by address and never infer function extent from neighbours."""
        image = self.slices[-1]
        if offset < 0 or not name:
            return
        sid = f"{image['index']}:{space}:{offset:x}"
        if self.target and sid != self.target:
            return
        if sid in self.rows:
            row = self.rows[sid]
            if prefer:
                row["name"] = name
            if exported:
                row["metadata"]["exported"] = True
            return
        if len(self.rows) >= _MAX_SYMBOLS:
            if "symbol-limit" not in self.diagnostics:
                self.diagnostics.append("symbol-limit")
            return
        metadata = {**image, "addressSpace": space, "offset": hex(offset), "unit": "byte" if kind != "undefined" else "index",
                    "preparable": False, "exported": exported}
        if size:
            metadata["endExclusive"] = hex(offset + size)
        self.rows[sid] = {"id": sid, "name": name, "kind": kind, "metadata": metadata, "representations": {}}


def _elf(data, catalog):
    """Read ELF32/64 STT_FUNC entries. Relocatable coordinates stay section-scoped."""
    if len(data) < 16 or data[4] not in (1, 2) or data[5] not in (1, 2):
        raise ValueError("Invalid ELF identity")
    wide = data[4] == 2
    r = _Reader(data, "<" if data[5] == 1 else ">")
    kind, machine, _, _, ph, sh, _, _, ps, pn, ss, sn, _ = r.read(16, "HHIQQQIHHHHHH" if wide else "HHIIIIIHHHHHH")
    if (pn and ps < (56 if wide else 32)) or (sn and ss < (64 if wide else 40)) or max(sn, pn) > 8192:
        raise ValueError("Invalid ELF table geometry")
    loads = []
    for i in range(pn):
        header = r.read(ph + i * ps, "IIQQQQQQ" if wide else "IIIIIIII")
        if header[0] == 1:
            loads.append(header[3 if wide else 2])
    base = min(loads, default=0)
    arch = {3: "x86", 40: "arm", 62: "x86_64", 183: "arm64", 243: "riscv"}.get(machine, f"elf-{machine}")
    catalog.image(arch, base)
    sections = [r.read(sh + i * ss, "IIQQQQIIQQ" if wide else "IIIIIIIIII") for i in range(sn)]
    for table, section in enumerate(sections):
        _, typ, _, _, pos, size, link, _, _, stride = section
        if typ not in (2, 11):
            continue
        if link >= sn or sections[link][1] != 3 or stride < (24 if wide else 16) or size % stride:
            raise ValueError("Invalid ELF symbol table")
        r.span(pos, size)
        names, length = sections[link][4:6]
        for i in catalog.records(size // stride):
            if wide:
                index, info, visibility, sec, value, extent = r.read(pos + i * stride, "IBBHQQ")
            else:
                index, value, extent, info, visibility, sec = r.read(pos + i * stride, "IIIBBH")
            if info & 15 != 2 or sec >= sn:
                continue
            name = r.string(names, length, index)
            if sec == 0:
                catalog.emit(name, f"undefined-{table}", i, kind="undefined")
            elif sections[sec][2] & 4:
                exported = typ == 11 and info >> 4 in (1, 2) and visibility & 3 in (0, 3)
                space = f"section-{sec}" if kind == 1 else "rva"
                catalog.emit(name, space, value if kind == 1 else value - base, size=extent, exported=exported)


def _mach_slice(data, catalog):
    """Only treat defined nlist symbols in instruction sections as code labels."""
    magic = bytes(data[:4])
    if magic not in _MACH:
        raise ValueError("Invalid Mach-O slice")
    order, wide = _MACH[magic]
    r = _Reader(data, order)
    cpu, _, kind, count, size, _ = r.read(4, "IIIIII")
    pos = 32 if wide else 28
    stop = pos + size
    r.span(pos, size)
    table = None
    bases = []
    code = {}
    sections = 0
    for _ in catalog.records(count):
        cmd, length = r.read(pos, "II")
        if length < 8 or pos + length > stop:
            raise ValueError("Invalid Mach-O command")
        if cmd == 2 and length >= 24:
            table = r.read(pos + 8, "IIII")
        elif cmd == (25 if wide else 1):
            segment, stride = (72, 80) if wide else (56, 68)
            name, address, _, _, _, _, _, n, _ = r.read(pos + 8, "16sQQQQIIII" if wide else "16sIIIIIIII")
            if segment + n * stride > length or sections + n > 8192:
                raise ValueError("Invalid Mach-O section count")
            if name.rstrip(b"\0") != b"__PAGEZERO":
                bases.append(address)
            for i in range(n):
                sections += 1
                entry = pos + segment + i * stride
                flags, = r.read(entry + (64 if wide else 56), "I")
                if flags & 0x80000400:
                    code[sections], = r.read(entry + 32, "Q" if wide else "I")
        pos += length
    base = min(bases, default=0)
    arch = {7: "x86", 12: "arm", 0x1000007: "x86_64", 0x100000c: "arm64"}.get(cpu, f"mach-{cpu}")
    catalog.image(arch, base)
    if not table:
        return
    offset, count, names, size = table
    for i in catalog.records(count):
        index, flags, sec, _, value = r.read(offset + i * (16 if wide else 12), "IBBHQ" if wide else "IBBHI")
        if flags & 0xe0:
            continue
        name = r.string(names, size, index)
        if flags & 0xf == 1 and not value:
            catalog.emit(name, "undefined", i, kind="undefined")
        elif flags & 14 == 14 and sec in code:
            space = f"section-{sec}" if kind == 1 else "rva"
            offset_in_space = value - (code[sec] if kind == 1 else base)
            catalog.emit(name, space, offset_in_space, kind="code-label",
                         exported=kind != 1 and flags & 17 == 1, prefer=bool(flags & 1))


def _mach(data, catalog):
    """Restrict every load command and table to its selected fat slice."""
    magic = bytes(data[:4])
    if magic not in _FAT:
        _mach_slice(data, catalog)
        return
    order, wide = _FAT[magic]
    r = _Reader(data, order)
    count, = r.read(4, "I")
    if not 1 <= count <= 32:
        raise ValueError("Invalid Mach-O slice count")
    for i in range(count):
        pos = 8 + i * (32 if wide else 20)
        offset, size = r.read(pos + 8, "QQ" if wide else "II")
        _mach_slice(r.span(offset, size), catalog)


def _pe(data, catalog):
    """Index named native exports without following forwarders or loading DLLs."""
    r = _Reader(data, "<")
    pe, = r.read(60, "I")
    sig, machine, count, _, _, _, size, _ = r.read(pe, "4sHHIIIHH")
    opt = pe + 24
    magic, = r.read(opt, "H")
    if sig != b"PE\0\0" or count > 512 or magic not in (0x10b, 0x20b):
        raise ValueError("Invalid PE image")
    wide = magic == 0x20b
    start = 112 if wide else 96
    if size < start:
        raise ValueError("Missing PE optional header")
    base, = r.read(opt + (24 if wide else 28), "Q" if wide else "I")
    entries, = r.read(opt + start - 4, "I")
    if start + entries * 8 > size:
        raise ValueError("Invalid PE directory count")
    if entries > 14 and r.read(opt + start + 112, "I")[0]:
        raise ValueError("Managed PE requires the .NET adapter")
    arch = {0x14c: "x86", 0x8664: "x86_64", 0xaa64: "arm64"}.get(machine, f"pe-{machine}")
    catalog.image(arch, base)
    sections = [r.read(opt + size + 40 * i + 8, "IIII12xI") for i in range(count)]

    def locate(rva, length):
        """Translate an RVA only when the complete span has backing file bytes."""
        for _, va, raw_size, file_offset, _ in sections:
            if va <= rva and rva + length <= va + raw_size:
                pos = file_offset + rva - va
                r.span(pos, length)
                return pos
        raise ValueError("Unmapped PE RVA")

    if entries == 0:
        return
    directory, size = r.read(opt + start, "II")
    if not directory or not size:
        return
    nfunc, nname, funcs, names, ordinals = r.read(locate(directory, 40) + 20, "IIIII")
    funcs = locate(funcs, nfunc * 4)
    if not nname:
        return
    names, ordinals = locate(names, nname * 4), locate(ordinals, nname * 2)
    for i in catalog.records(nname):
        ordinal, = r.read(ordinals + 2 * i, "H")
        if ordinal >= nfunc:
            raise ValueError("Invalid PE ordinal")
        rva, = r.read(funcs + ordinal * 4, "I")
        if not rva or directory <= rva < directory + size:
            continue
        name_rva, = r.read(names + i * 4, "I")
        name = r.string(0, len(data), locate(name_rva, 1))
        executable = any(va <= rva < va + max(vs, rs) and flags & 0x20000000 for vs, va, rs, _, flags in sections)
        catalog.emit(name, "rva", rva, exported=True, kind="code-label" if executable else "data")


def analyze(path: Path, *, symbol_id=None) -> dict:
    """Return a static catalogue scoped by the caller's artifact hash."""
    with path.open("rb") as stream:
        data = memoryview(stream.read(_MAX_FILE + 1))
    fmt = detect(bytes(data[:8]))
    if len(data) > _MAX_FILE or fmt not in ("elf", "mach-o", "pe"):
        raise ValueError("Invalid or oversized native artifact")
    catalog = _Catalog(symbol_id)
    {"elf": _elf, "mach-o": _mach, "pe": _pe}[fmt](data, catalog)
    if not catalog.rows:
        catalog.diagnostics.append("symbol-not-found" if symbol_id else "no-supported-symbols")
    architecture = catalog.slices[0]["architecture"] if len(catalog.slices) == 1 else "universal"
    return {"format": fmt, "architecture": architecture, "symbols": list(catalog.rows.values()),
            "diagnostics": catalog.diagnostics, "metadata": {"slices": catalog.slices, "scope": "symbol-table", "preparable": False}}
