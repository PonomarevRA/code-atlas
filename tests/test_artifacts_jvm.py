"""Small JVM fixtures independent of the installed Java runtime."""

import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import unittest

from atlas.artifacts import jvm, native


def _class(code):
    """Build a minimal class with a static square method and no external files."""
    blob = bytearray(struct.pack(">IHHH", 0xcafebabe, 0, 61, 8))
    for value in (b"Example", b"java/lang/Object", b"square", b"(I)I", b"Code"):
        blob.extend(struct.pack(">BH", 1, len(value)) + value)
    blob.extend(struct.pack(">BHBH", 7, 1, 7, 2))
    blob.extend(struct.pack(">7H", 0x21, 6, 7, 0, 0, 1, 9))
    blob.extend(struct.pack(">4HIHHI", 3, 4, 1, 5, 12 + len(code), 2, 1, len(code)))
    return blob + code + bytes(6)


class ClassTest(unittest.TestCase):
    def setUp(self):
        """Choose a scratch path independent of file extension."""
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.path = Path(scratch.name) / "Example.class"

    def test_opcode_offsets(self):
        """Decode only a requested method and distinguish the fat Mach signature."""
        data = _class(bytes.fromhex("1a1a68ac"))
        self.assertEqual(native.detect(data[:8]), "jvm")
        self.path.write_bytes(data)
        row, = jvm.analyze(self.path)["symbols"]
        self.assertEqual(row["metadata"]["descriptor"], "(I)I")
        self.assertEqual(row["representations"], {})
        row, = jvm.analyze(self.path, symbol_id=row["id"])["symbols"]
        self.assertIn("0002  imul", row["representations"]["bytecode"])
        self.assertEqual(row["metadata"]["endExclusive"], 4)
        self.assertFalse(jvm.analyze(self.path, symbol_id="other")["symbols"])

    def test_invalid_operands(self):
        """Truncated switches, malformed wide and reserved opcodes must not overrun Code."""
        for code in (b"\xaa", b"\xab", b"\xc4\x00", b"\xff", b"\xa7"):
            self.path.write_bytes(_class(code))
            with self.assertRaises(ValueError):
                jvm.analyze(self.path, symbol_id="method:0")

    def test_javac(self):
        """Verify overloads, calls, switches and source coordinates on a real build."""
        compiler = os.environ.get("JAVAC", shutil.which("javac"))
        if not compiler or subprocess.run([compiler, "-version"], capture_output=True, timeout=15).returncode:
            self.skipTest("optional JDK unavailable")
        source = self.path.with_suffix(".java")
        source.write_text("""class Example {
            static int f(int n) { switch(n) {case 1:return 3;case 100:return 5;default:return 0;} }
            static int f() { return f(1); }
        }""")
        subprocess.run([compiler, "-proc:none", "-g", str(source)], check=True, timeout=20)
        result = jvm.analyze(self.path)
        self.assertEqual(result["metadata"]["sourceFile"], "Example.java")
        methods = [row for row in result["symbols"] if row["name"] == "f"]
        self.assertEqual(len(methods), 2)
        details = [jvm.analyze(self.path, symbol_id=row["id"])["symbols"][0] for row in methods]
        self.assertIn("lookupswitch", details[0]["representations"]["bytecode"])
        self.assertIn("Example.f(I)I", details[1]["representations"]["bytecode"])
        self.assertTrue(details[0]["metadata"]["lineNumbers"])
