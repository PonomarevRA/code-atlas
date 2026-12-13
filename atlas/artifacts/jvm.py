"""Small class-file reader for method navigation. No class loading or verification."""

from pathlib import Path
import struct

# Indexed by opcode. Reserved and implementation-dependent opcodes are rejected.
_OPS = """
nop aconst_null iconst_m1 iconst_0 iconst_1 iconst_2 iconst_3 iconst_4 iconst_5 lconst_0 lconst_1
fconst_0 fconst_1 fconst_2 dconst_0 dconst_1 bipush sipush ldc ldc_w ldc2_w
iload lload fload dload aload iload_0 iload_1 iload_2 iload_3 lload_0 lload_1 lload_2 lload_3
fload_0 fload_1 fload_2 fload_3 dload_0 dload_1 dload_2 dload_3 aload_0 aload_1 aload_2 aload_3
iaload laload faload daload aaload baload caload saload istore lstore fstore dstore astore
istore_0 istore_1 istore_2 istore_3 lstore_0 lstore_1 lstore_2 lstore_3 fstore_0 fstore_1 fstore_2 fstore_3
dstore_0 dstore_1 dstore_2 dstore_3 astore_0 astore_1 astore_2 astore_3
iastore lastore fastore dastore aastore bastore castore sastore pop pop2 dup dup_x1 dup_x2 dup2 dup2_x1 dup2_x2 swap
iadd ladd fadd dadd isub lsub fsub dsub imul lmul fmul dmul idiv ldiv fdiv ddiv irem lrem frem drem
ineg lneg fneg dneg ishl lshl ishr lshr iushr lushr iand land ior lor ixor lxor iinc
i2l i2f i2d l2i l2f l2d f2i f2l f2d d2i d2l d2f i2b i2c i2s lcmp fcmpl fcmpg dcmpl dcmpg
ifeq ifne iflt ifge ifgt ifle if_icmpeq if_icmpne if_icmplt if_icmpge if_icmpgt if_icmple
if_acmpeq if_acmpne goto jsr ret tableswitch lookupswitch ireturn lreturn freturn dreturn areturn return
getstatic putstatic getfield putfield invokevirtual invokespecial invokestatic invokeinterface invokedynamic
new newarray anewarray arraylength athrow checkcast instanceof monitorenter monitorexit wide multianewarray
ifnull ifnonnull goto_w jsr_w
""".split()
_WIDTH = {
    **dict.fromkeys([16, 18, *range(21, 26), *range(54, 59), 169, 188], 1),
    **dict.fromkeys([17, 19, 20, 132, *range(153, 169), *range(178, 185), 187, 189, 192, 193, 198, 199], 2),
    197: 3, 185: 4, 186: 4, 200: 4, 201: 4,
}


class _Reader:
    """Cursor limited to the current class, attribute or method body."""

    def __init__(self, data):
        """Keep all child readers inside the parent view."""
        self.data = memoryview(data)
        self.pos = 0

    def take(self, n):
        """Consume exactly n bytes."""
        if n < 0 or self.pos + n > len(self.data):
            raise ValueError("Truncated JVM class")
        self.pos += n
        return self.data[self.pos - n:self.pos]

    def uint(self, width=2):
        """Read a JVM unsigned big-endian field."""
        return int.from_bytes(self.take(width), "big")

    def end(self):
        """Reject trailing data where the layout is defined."""
        if self.pos != len(self.data):
            raise ValueError("Unexpected JVM attribute or class length")


class _Pool:
    """Resolve symbolic references while leaving unrelated string constants untouched."""

    def __init__(self, reader):
        """Reserve the second slot occupied by long and double constants."""
        self.entries = {}
        index = 1
        count = reader.uint()
        while index < count:
            tag = reader.uint(1)
            if tag == 1:
                value = reader.take(reader.uint())
            elif tag in (7, 8, 16, 19, 20):
                value = reader.uint()
            elif tag in (9, 10, 11, 12, 17, 18):
                value = (reader.uint(), reader.uint())
            elif tag in (3, 4, 5, 6, 15):
                value = reader.take({3: 4, 4: 4, 5: 8, 6: 8, 15: 3}[tag])
            else:
                raise ValueError("Unknown JVM constant tag")
            self.entries[index] = (tag, value)
            index += 2 if tag in (5, 6) else 1
        if index != count:
            raise ValueError("Invalid JVM constant pool size")

    def get(self, index, *tags):
        """Check the referenced constant's kind before following it."""
        entry = self.entries.get(index)
        if not entry or entry[0] not in tags:
            raise ValueError("Invalid JVM symbolic reference")
        return entry[1]

    def text(self, index):
        """Decode modified UTF-8, including supplementary UTF-16 surrogate pairs."""
        value = self.get(index, 1)
        if len(value) > 2048:
            raise ValueError("JVM identifier exceeds limit")
        raw = bytes(value).replace(b"\xc0\x80", b"\0")
        decoded = raw.decode("utf-8", "surrogatepass")
        return decoded.encode("utf-16", "surrogatepass").decode("utf-16")

    def owner(self, index):
        """Return the internal class name exactly as recorded."""
        return self.text(self.get(index, 7))

    def reference(self, opcode, index):
        """Return a declared member reference, never a resolved runtime target."""
        if opcode == 186:
            _, signature = self.get(index, 18)
            prefix = "dynamic"
        else:
            owner, signature = self.get(index, 9) if opcode < 182 else self.get(index, 10, 11)
            prefix = self.owner(owner)
        name, descriptor = self.get(signature, 12)
        return f"{prefix}.{self.text(name)}{self.text(descriptor)}"


def _switch(reader, op, pc):
    """Align switch operands relative to the beginning of the method."""
    reader.take((-reader.pos) % 4)
    default = int.from_bytes(reader.take(4), "big", signed=True)
    if op == 170:
        lo, hi = struct.unpack(">ii", reader.take(8))
        if hi < lo:
            raise ValueError("Invalid tableswitch bounds")
        reader.take((hi - lo + 1) * 4)
        return f"{lo}..{hi}, default={pc + default}"
    count = reader.uint(4)
    reader.take(count * 8)
    return f"{count} pairs, default={pc + default}"


def _listing(code, pool):
    """Disassemble one body on demand, retaining exact byte offsets and raw operands."""
    reader = _Reader(code)
    lines = []
    remaining = 128 << 10
    while reader.pos < len(code):
        pc = reader.pos
        op = reader.uint(1)
        if op >= len(_OPS):
            raise ValueError("Reserved JVM opcode")
        if op in (170, 171):
            args = _switch(reader, op, pc)
        elif op == 196:
            nested = reader.uint(1)
            if nested not in (*range(21, 26), *range(54, 59), 132, 169):
                raise ValueError("Invalid wide opcode")
            args = _OPS[nested] + " " + reader.take(4 if nested == 132 else 2).hex(" ")
        else:
            raw = reader.take(_WIDTH.get(op, 0))
            args = raw.hex(" ")
            if 178 <= op <= 186:
                args += "  " + pool.reference(op, int.from_bytes(raw[:2], "big"))
            elif 153 <= op <= 168 or 198 <= op <= 201:
                args += f"  -> {pc + int.from_bytes(raw, 'big', signed=True)}"
        line = f"{pc:04x}  {_OPS[op]} {args}".rstrip()
        remaining -= len(line.encode("utf8")) + 1
        if remaining < 0:
            lines.append("... bytecode truncated ...")
            return "\n".join(lines), ["bytecode-limit"]
        lines.append(line)
    return "\n".join(lines), []


def _attributes(reader, pool):
    """Skip unknown attributes without materialising their contents."""
    for _ in range(reader.uint()):
        name = pool.text(reader.uint())
        yield name, _Reader(reader.take(reader.uint(4)))


def _code(body, pool, metadata, detail):
    """Retain code length and optional source coordinates. Abstract methods have no body."""
    metadata["maxStack"] = body.uint()
    metadata["maxLocals"] = body.uint()
    length = body.uint(4)
    if not 0 < length < 65536:
        raise ValueError("Invalid JVM method size")
    code = body.take(length)
    metadata.update(addressSpace="bytecode", unit="byte", offset=0, endExclusive=length)
    body.take(8 * body.uint())
    for name, attr in _attributes(body, pool):
        if name == "LineNumberTable" and detail:
            rows = attr.uint()
            metadata["lineNumbers"] = [{"offset": attr.uint(), "line": attr.uint()} for _ in range(min(rows, 512))]
            if rows > 512:
                metadata["lineNumbersTruncated"] = True
    body.end()
    return _listing(code, pool) if detail else ("", [])


def analyze(path: Path, *, symbol_id=None) -> dict:
    """Catalogue declared JVM methods and decode only the requested bytecode."""
    with path.open("rb") as stream:
        raw = stream.read((8 << 20) + 1)
    reader = _Reader(raw)
    if len(raw) > (8 << 20) or reader.uint(4) != 0xcafebabe:
        raise ValueError("Invalid or oversized class")
    minor, major = reader.uint(), reader.uint()
    if major < 45:
        raise ValueError("Invalid class version")
    pool = _Pool(reader)
    reader.uint()
    owner = pool.owner(reader.uint())
    reader.uint()
    reader.take(2 * reader.uint())
    for _ in range(reader.uint()):
        reader.take(6)
        for _ in _attributes(reader, pool):
            pass
    symbols = []
    diagnostics = []
    count = reader.uint()
    if count > 4096:
        raise ValueError("JVM method count exceeds limit")
    catalog_budget = 2 << 20
    for i in range(count):
        sid = f"method:{i}"
        flags, name, desc = reader.uint(), pool.text(reader.uint()), pool.text(reader.uint())
        catalog_budget -= len(name.encode()) + len(desc.encode())
        if catalog_budget < 0:
            raise ValueError("JVM catalog exceeds limit")
        metadata = {"descriptor": desc, "accessFlags": flags, "preparable": False}
        representations = {}
        for attr_name, attr in _attributes(reader, pool):
            if attr_name == "Code":
                metadata["preparable"] = True
                text, notes = _code(attr, pool, metadata, sid == symbol_id)
                diagnostics.extend(notes)
                if text:
                    representations["bytecode"] = text
        if not symbol_id or sid == symbol_id:
            symbols.append({"id": sid, "name": name, "kind": "method", "metadata": metadata,
                            "representations": representations})
    info = {"className": owner, "major": major, "minor": minor}
    for key, attr in _attributes(reader, pool):
        if key == "SourceFile":
            info["sourceFile"] = pool.text(attr.uint())
            attr.end()
    reader.end()
    if symbol_id and not symbols:
        diagnostics.append("symbol-not-found")
    return {"format": "jvm", "architecture": "jvm", "symbols": symbols, "metadata": info, "diagnostics": diagnostics}
