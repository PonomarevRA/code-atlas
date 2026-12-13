"""Static fixture checks for image-relative coordinates, slices and Ghidra export."""

import json
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import unittest

from atlas.artifacts import catalog, ghidra, native, worker


def _pe():
    """Build a PE32+ export directory with one named code symbol, no machine code."""
    blob = bytearray(1024)
    blob[:2] = b"MZ"
    struct.pack_into("<I", blob, 60, 64)
    struct.pack_into("<4sHHIIIHH", blob, 64, b"PE\0\0", 0x8664, 1, 0, 0, 0, 240, 0)
    struct.pack_into("<H", blob, 88, 0x20b)
    struct.pack_into("<Q", blob, 112, 0x140000000)
    struct.pack_into("<III", blob, 196, 16, 0x1000, 100)
    struct.pack_into("<IIII12xI", blob, 336, 512, 0x1000, 512, 512, 0x20000000)
    struct.pack_into("<IIIII", blob, 532, 1, 1, 0x1040, 0x1044, 0x1048)
    struct.pack_into("<IIH", blob, 576, 0x1100, 0x1050, 0)
    blob[592:599] = b"square\0"
    return blob


def _export():
    """Keep the original image hash separate from the export's own revision."""
    return dict(schema="atlas-ghidra-v1", imageSha256="a"*64, addressSpace="ram", sliceId="0",
                language="x86:LE:64:default", compilerSpec="gcc", ghidraVersion="test", imageBase="0x1000",
                functions=[
                    {"entry": "0x1040", "name": "add", "ranges": [["0x1040", "0x1043"]],
                     "listing": [{"address": "0x1040", "text": "add eax, eax"}],
                     "pcode": [{"address": "0x1040", "text": "INT_ADD"}],
                     "blocks": [{"range": ["0x1040", "0x1043"], "successors": []}],
                     "calls": [{"address": "0x1041", "kind": "indirect"}],
                     "tokens": [{"text": "("}, {"text": "a", "address": "0x1040"}],
                     "pseudocode": "return a+a;"},
                    {"entry": "0x1100", "name": "other", "error": "timeout"},
                    {"entry": "0x1101", "name": "bad", "ranges": [["0x1102", "0x1101"]]}])


class NativeTest(unittest.TestCase):
    def setUp(self):
        """Use a private scratch directory for each generated fixture."""
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.path = Path(scratch.name) / "target"

    def test_native_export(self):
        """Use PE RVAs, prevent CLI misrouting and tolerate absent exports."""
        blob = _pe()
        self.path.write_bytes(blob)
        symbol, = native.analyze(self.path)["symbols"]
        self.assertEqual(symbol["name"], "square")
        self.assertEqual(symbol["id"], "0:rva:1100")
        self.assertFalse(symbol["metadata"]["preparable"])
        struct.pack_into("<I", blob, 200, 0)
        self.path.write_bytes(blob)
        self.assertIn("no-supported-symbols", native.analyze(self.path)["diagnostics"])
        struct.pack_into("<I", blob, 312, 0x1000)
        self.path.write_bytes(blob)
        with self.assertRaises(ValueError):
            native.analyze(self.path)
        self.path.write_bytes(blob[:200])
        with self.assertRaises(ValueError):
            native.analyze(self.path)

    @unittest.skipUnless(shutil.which("clang"), "optional clang cross compilation")
    def test_clang_objects(self):
        """Compile arithmetic for three targets, without ever running any object."""
        objects = []
        for triple in ("x86_64-unknown-linux-gnu", "arm64-apple-macos11", "x86_64-apple-macos11"):
            subprocess.run(["clang", "-target", triple, "-x", "c", "-c", "-", "-o", str(self.path)],
                           input=b"int square(int x) { return x * x; }", check=True, timeout=15)
            result = native.analyze(self.path)
            self.assertEqual(result["architecture"], triple.split("-")[0])
            self.assertIn("square", {s["name"].lstrip("_") for s in result["symbols"]})
            objects.append(self.path.read_bytes())
        _, arm, x86 = objects
        header = struct.pack(">II", 0xcafebabe, 2)
        header += struct.pack(">IIIII", 0x100000c, 0, 48, len(arm), 0)
        header += struct.pack(">IIIII", 0x1000007, 0, 48 + len(arm), len(x86), 0)
        self.path.write_bytes(header + arm + x86)
        result = native.analyze(self.path)
        self.assertEqual(result["architecture"], "universal")
        ids = [row["id"] for row in result["symbols"] if row["name"] == "_square"]
        self.assertEqual(len(set(ids)), 2)
        match, = native.analyze(self.path, symbol_id=ids[1])["symbols"]
        self.assertEqual(match["metadata"]["architecture"], "x86_64")

    def test_truncated_images(self):
        """Reject signatures without their complete headers."""
        for prefix in (b"MZ", b"\x7fELF", bytes.fromhex("cafebabe"), bytes.fromhex("feedface")):
            self.path.write_bytes(prefix)
            with self.assertRaises(ValueError):
                native.analyze(self.path)

    def test_ghidra_representations(self):
        """Retain unresolved calls, token gaps and an individual timeout."""
        self.path.write_text(json.dumps(_export()))
        result = ghidra.analyze(self.path)
        self.assertFalse(result["metadata"]["imageHashVerified"])
        self.assertEqual(result["diagnostics"], ["function-1-decompilation-incomplete", "function-2-invalid"])
        self.assertEqual(len(result["symbols"]), 2)
        self.assertFalse(result["symbols"][0]["representations"])
        row, = ghidra.analyze(self.path, symbol_id="0:ram:0x40")["symbols"]
        self.assertEqual(set(row["representations"]), {"listing", "blocks", "pcode", "pseudocode"})
        self.assertEqual(row["metadata"]["ranges"], [["0x40", "0x43"]])
        self.assertIsNone(row["metadata"]["tokens"][0]["offset"])
        self.assertIsNone(row["metadata"]["calls"][0]["target"])

    def test_ghidra_catalog_roundtrip(self):
        """Keep large import lists searchable without inflating the image summary."""
        export = _export()
        export["imports"] = ["lib::square-" + "x" * 100 + str(i) for i in range(512)]
        image = json.dumps(export).encode()
        rev = catalog.digest(image)
        self.path.write_bytes(image)
        summary = {}
        with catalog.connect(self.path.parent / "index") as db:
            catalog.publish(db, rev, worker.parse(self.path, None), summary, image, None, "test", None)
            self.assertEqual(summary["metadata"]["importCount"], 512)
            self.assertTrue(catalog.search(db, "scope", rev, "square")["nextCursor"])
            row, = catalog.search(db, "scope", rev, "add")["symbols"]
            self.assertTrue(row["preparable"])
            detail = worker.parse(self.path, row["id"])
            catalog.publish(db, rev, detail, summary, image, None, "test", row["id"])
            saved, = catalog.search(db, "scope", rev, "add")["symbols"]
            self.assertFalse(saved["preparable"])
            self.assertIn("pseudocode", saved["representations"])

    def test_ghidra_schema(self):
        """Unexpected schemas and missing artifact hashes cannot become evidence."""
        for change in (dict(schema="other"), dict(imageSha256="bad")):
            self.path.write_text(json.dumps({**_export(), **change}))
            with self.assertRaises(ValueError):
                ghidra.analyze(self.path)
