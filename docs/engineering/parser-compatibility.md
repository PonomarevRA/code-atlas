# Bounded parser compatibility views

Atlas parses original files first. Narrow grammar gaps in the pinned
tree-sitter providers can trigger a bounded retry in memory.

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

The dispatcher and report use `atlas-parser-views-v11`. Swift policies are
`swift-optional-cast-coalescing-v3` and `swift-effect-condition-v2`.
C supports `c11-atomic-scalar-v1` and `c-conditional-initializer-v1` alongside the iteration policy below. C# uses `csharp-contextual-syntax-v1`. V8 uses `v8-cpp-declaration-annotations-v1`
and `v8-cpp-header-grammar-v1`. Existing v5–v10 chunk reports remain readable.
Older incompatible cached views must be re-extracted. Existing saved maps need a
rebuild to pick up the new policies.

The first 256 issues are available as diagnostic nodes. Aggregate failure counts cover the full inventory. The member pass can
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

## Parser views added in v11

- `c-pg-list-iteration-v1` recognizes specific list macros in translation units
  including `postgres.h`. A missing terminator at a known macro call is eligible
  only with matching arity, iterator names and a following statement. A
  byte-aligned loop keyword allows the parser to see the body. This models the
  structure for navigation and does not expand macros or evaluate conditions.
- `scala-lambda-argument-v1` moves a lambda arrow into existing indentation
  before a try expression when a trailing string argument is misparsed.
- `tsx-text-ampersand-v1` handles literal ampersands followed by horizontal
  whitespace in JSX text. The retry requires matching tag names and verifies
  that every adjusted byte belongs to text. Attributes and code stay intact.

Graphify resolves only successfully extracted sources. The worker separately
records ordered `parseErrorIndices` into its hash-verified file inventory.
After resolution Atlas can recover complete top-level C function subtrees
from failed files. Search exposes `declarationOnly` and
`sourceKind=partial-c-definition`. A definition can be inside a conditional
branch. Its existence does not establish that a build includes or calls it.
The file remains failed. Inspect `coverage.partialCDefinitions` for the number
of affected files, recovered definitions and budget truncation. The pass
reads at most 4,096 files and 128 MiB, limits individual files to 1 MiB,
and retains at most 32,768 definitions.

## Templates and discovery

EJS extraction parses JavaScript insertions as one static program, keeps the
original line locations and reports lexical names. Static markup can yield
only a file node. Maven Java templates under `archetype-resources` with a
literal `package ${package};` directive contribute labelled class and method
names. Neither extractor executes the template or resolves its helper calls.
File symlinks are excluded at discovery. Replacing an admitted path with a
symlink during extraction invalidates the build.

## Regression corpus

Use a clean checkout of each revision and a separate output directory for
each `atlas.graphify_adapter.build_graph` call. Install the locked dependencies
first. Counts cover detected Graphify inputs, including tests and fixtures.
They describe extraction only. Rebuild existing maps to pick up these changes.

| Repository | Revision | Baseline | Verified result |
| --- | --- | --- | --- |
| nats-io/nats-server | 1d46c4915de5 | 274/274 | 274/274 |
| rabbitmq/rabbitmq-server | db0b44e6f363 | 2373/2450 with Erlang and HCL | 2450/2450 |
| apache/kafka | 26d2ece734c3 | 7173/7185 | 7178/7185, seven Gradle files still fail |
| microsoft/vscode | 2de9b7417d58 | 17218/17274 with the symlink omitted | 17219/17274 on the original tree before the TSX retry. A separate replay of all 255 TSX files recovered 13 more, leaving two TSX failures. |
| postgres/postgres | 16951c4ef81f | 2290/3479 | 2432/3479, plus 13,037 isolated definitions in 550 failed files |
