# Atlas Ghidra v1

Optional local export for trusted, already analysed builds. Atlas never runs this
script, installs Ghidra or launches an input program. The JSON reader works without
Ghidra. The script requires Ghidra's **Jython** support.

1. Open your own analysed image in Ghidra. Optionally select the entry addresses
   of a few functions in the listing.
2. In Script Manager, add this directory and run `AtlasExport.py`. Choose a new
   local JSON file. The script refuses to overwrite an existing file.
3. Import that file into the Atlas artifact catalog. Its SHA-256 identifies the
   export. The source image SHA-256 is reported by Ghidra and remains unverified
   until independently matched. Treat exports as private source material.

The script supports a single byte-addressed image space. It exports up to 4096
functions and 4096 imports within 8 MiB. Check `truncated` and per-function errors.
When truncated, narrow the selection. Each decompilation has a 20 second timeout.
Only instructions and analysis already available in the project are used.
Pseudocode is a decompiler hypothesis. External symbols are names, not proof of
use. An indirect call never implies a confirmed target. Addresses in JSON are
hexadecimal virtual addresses. Catalog offsets are image-relative bytes, ranges
are half-open, and tokens may have no address. Exporting does not establish a
link to a source file, a runtime instance or measured performance.
