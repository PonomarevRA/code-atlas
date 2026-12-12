# Bounded parser compatibility views

Atlas parses original files first. Narrow grammar gaps in the pinned
tree-sitter Swift, C, C++, C# and Java providers have an optional in-memory retry:

- Swift plain `as? Type ?? fallback`: insert parentheses around the cast,
  without deleting original whitespace. Effect expressions (`try`, `await`),
  nested casts, unsupported types and overlapping edits remain explicit failures.
- C11 `_Atomic(builtin scalar)`: use the equivalent qualifier spelling in a
  parser view. The whole base type must be inside the original operand; malformed
  combinations such as `_Atomic(int) unsigned value` remain failures.
- Swift `if try await qualifiedCall(simpleArguments) { … }`: group the entire
  boolean condition when the grammar mistakes the body for a trailing closure.
  The whole `try await` remains inside the condition; the cast adapter's separate
  effect-scope restriction still applies. Unsupported headers remain failures.

- C# contextual `async` identifiers and terminal `allows ref struct` constraints
  use a byte-preserving parser view. The C# worker verifies that each temporary
  identifier is a complete identifier token in the clean AST and restores the
  original name in extracted facts before caching and cross-file resolution.
- Java flexible constructors retain the original constructor invocation and
  source coordinates through a bounded parser view.
- V8 C++ headers with confirmed upstream path and copyright markers can retry
  the C++ grammar with identical source bytes if the default extractor fails.
  The C++ worker can also rewrite allowlisted declaration annotations in place
  when the parser identifies an exact token before a declarator. Local macro
  redefinitions prevent that retry. The resulting tree must parse cleanly.

The adapters require a clean reparse within bounded input and edit budgets. They do not execute or edit repository files. Native compiler parse and
Swift effect-scope typecheck regressions validate representative original/view
pairs; compiler availability is not a runtime dependency.

Swift insertions change byte offsets. `atlas/parser_node_view.py` maps member AST
byte offsets, UTF-8 byte columns and text back to the original source. Line breaks
are preserved. The Graphify generic extractor consumes source-line coordinates;
its facts are bound to the original captured hash. C, C# and V8 C++ views preserve byte positions.

`metadata.parserAdaptations` records original/view hashes, policy, edits and
insertions, capped at 256 file records with explicit truncation. Member capture
records its own adaptation metadata. Requested chunk reports validate adaptation
identity against the captured file inventory. Warm cache records require current
policy/version and the original source hash.

The dispatcher and report use `atlas-parser-views-v8`. Swift policies are
`swift-optional-cast-coalescing-v3` and `swift-effect-condition-v2`.
The C and C# policies are `c11-atomic-scalar-v1` and
`csharp-contextual-syntax-v1`. V8 uses `v8-cpp-declaration-annotations-v1`
and `v8-cpp-header-grammar-v1`. Existing v5–v7 chunk reports remain readable.
Older incompatible cached views must be re-extracted. Existing saved maps need a
rebuild to pick up the new policies.

Files with unsupported syntax keep a diagnostic node. The member pass can
retain declarations it identified in clean C++ subtrees. Coverage exposes
`filesWithRecoveredMembers` alongside the count of files whose full extraction
failed. Macro expansion and configuration-specific preprocessor branches can
still leave the graph partial. Healthy files continue to build.
A parser error can reflect a grammar limitation and does not establish that the
original program is invalid. The adapters are structural extraction support,
not complete language semantics or runtime verification.

## Declarations from a C or C++ build configuration

For files that Graphify cannot fully parse, a local build tool can export
callable name locations from a configured translation unit. Atlas reads
`.atlas/c-family-build` at the analyzed root when rebuilding the map.
This opt-in document contains `schemaVersion: "atlas-c-family-build-v1"`,
`build` with a short `name` and `configurationHash` (SHA-256), and `files`.
Each file record contains a repository-relative `file`, `language` (`c` or
`cpp`), `sourceHash` (SHA-256), and `declarations` with `name`, `line` and
`column`. Positions are one-based, with UTF-8 byte columns. Export only
identifiers spelled at those positions in the original file.

Run the compiler or language server with the real local build configuration
before exporting. In CPython this includes the `pyconfig.h` produced by
`configure`. For V8, generated headers and the selected GN feature flags must
match. Keep the configuration and compiler revision with the export and renew
it when flags, includes, generated headers or source bytes change.

Atlas checks the source hash against the snapshot inventory and the current
regular file, then verifies each name at the exported position. A missing,
stale, ambiguous or oversized export leaves the parse diagnostic in place.
The map records the export and configuration hashes. MCP returns
`compilerDeclaration` on an affected node and `compilerDeclarationCoverage`
with the extraction diagnostics. The import records declarations for one
configuration. It adds no call edges and leaves complete-parser coverage and
inactive branches explicit. Atlas executes no compiler or build command at
map construction time for this import.
