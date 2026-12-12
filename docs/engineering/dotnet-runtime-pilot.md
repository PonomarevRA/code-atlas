# .NET Runtime analysis in Atlas

## Observations on 2026-12-12

The local archive was labelled `dotnet/runtime` revision
`4d058c24a8d5b7fcf4321b519ef6bdb10095a340`. The experiment used the
standalone offline worker with Graphify 0.9.85. It replayed the completed
output through Atlas enrichment, grouping and storage in isolation.
The watchdog was tested separately with a virtual clock and live workers.

| Phase | Observed time | Scope |
| --- | ---: | --- |
| Batch processing | 672.6 s | 1,439 batches, 32 files or 2 MiB per ordinary batch |
| Global pass | 294.0 s | Cached extraction, uncached inputs and cross-file resolution |
| Entire worker | 1,073.4 s | Includes both rows above plus discovery, verification and export |
| Snapshot write | 39.1 s | Enriched graph in ordered pages |
| Snapshot read | 22.9 s | Whole storage projection restored |
| Indexed overview | 50 ms | Local SQLite read and decoding |
| Indexed group page | 4 ms | 50 rows, warm index |

These are individual measurements. Timings for the index exclude HTTP and
rendering. The storage verification process peaked at about 8.5 GiB RSS.
It compared SHA-256 over the full header and ordered sequences of 1,024
records before and after the round trip. All 650,452 nodes and 1,848,254
links survived. The projected payload was 2,276,331,288 bytes. Of the original
Graphify edges, 715,437 connected two different source batches with known owners.

The map is partial. Graphify selected 44,819 files and Atlas recorded 40,539
successful inputs and 4,280 failures. The report retains 256 issue examples.
The source set included 33,283 C# files, 5,399 project files and native code.
Some projects and sources use unusual syntax deliberately.

## Parser comparison

Use the ordered `.cs` entries of `atlas-chunks.json` and check source hashes.
Read all 460,140,578 input bytes sequentially. In one process parse each file
with the C# Tree-sitter grammar used by Graphify. In another use the Roslyn
assemblies from SDK 10.0.102, `SourceText.From(stream)`, preview language
version and `CSharpSyntaxTree.ParseText(...).GetRoot()`. Repeat once.
The runs shared a machine with ongoing work. No project build, restore,
generator execution or reference binding was involved.

| Syntax only | First run | Repeat | Files reporting syntax errors |
| --- | ---: | ---: | ---: |
| Tree-sitter | 79.1 s | 76.5 s | 1,424 |
| Roslyn | 71.3 s | 63.4 s | 72 |

The error predicates differ. Tree-sitter reports a root with errors, while
Roslyn reports error diagnostics for the active preprocessor branches. The
two sets overlap on 54 files. In the retained Atlas diagnostics, 23 of 32
C# files parsed cleanly with Roslyn, containing 926 method declarations.
This sample follows file order and cannot estimate repository-wide recall.
Atlas already retries some grammar gaps. A clean parse does not establish
which conditional code is compiled or which overload a call targets.

## Roslyn first in ProjectStore builds

With the C# mod active, discovery passes the selected C# inputs and their
hashes to the host. A trusted Roslyn bridge receives bounded text batches.
A batch accepts up to 256 source variants and a 4 MiB JSON request. Small
projects bind calls in the same project and framework. Shared sources,
loose files and large cohorts (over 256 variants or a 2 MiB estimate) use
syntax extraction. Project references can constrain inferred calls.
An inferred match remains a hypothesis, even if a single overload matches.

The planner reads literal project properties, references, target frameworks,
compile items and preprocessor symbols. It never evaluates MSBuild, restores
packages or runs code from the checkout. See the counts under
`metadata.chunkAnalysis.roslyn.contextLimitations` for unresolved conditions,
missing targets and ambiguous ownership. Compiler-selected edges are local
to the captured compilation. Dynamic dispatch, generated code and the real
deployment configuration still require independent verification.

The job publishes temporary declaration search before global resolution.
An unpinned search during a build can return `state=building`,
`provisional=true` and `declarations` with source coordinates. Check the job
and repeat after publication for graph IDs and links. Requests pinned to a
snapshot never substitute these provisional rows. Graphify handles remaining
files, including C# fallback, and performs global resolution for the whole
mixed-language corpus. No second C# extraction runs for accepted files.

A per-repository SQLite cache (256 MiB budget) identifies results by content,
engine fingerprint, compilation contexts and referenced project membership.
A changed bound project invalidates its cohort and affected dependents.
Syntax-only inputs can reuse results independently of unrelated peer edits.
A cached empty declaration set still routes that file through Graphify.

### Observations from isolated builds

| Input | Observation |
| --- | --- |
| 1,080 C# service files | Roslyn accepted 1,068 and routed 12 empty inputs to Graphify. The map completed with zero file errors. |
| Repeat of the service | Compiler stage 6.39 s cold and 0.88 s warm with zero submitted files. Total time stayed near 48 s. |
| Runtime | 32,823 of 33,283 C# files accepted, 20,464 syntax only. The other 460 went to Graphify. |
| Runtime first stage | 833,386 declarations and 148,044 batch-local calls, index published after 290 s of Roslyn work. |
| Runtime entire build | 1,339 s, peak RSS 10.1 GiB. Published 938,074 nodes and 1,081,560 links. 3,030 files still failed out of 44,819. |

The old worker timing above excludes downstream processing. It cannot
establish an end-to-end speedup. Edge counts differ substantially between
pipelines. Fewer errors do not establish equal call recall. In particular,
strict receiver and arity matching may miss optional or variadic arguments.
Use `tests/test_roslyn_build.py` for the small cold, warm, edited,
configuration-only and missing-compiler scenarios.

## Similarity navigation

In Search choose **Похожие**, or pass `explore=true` and the current
`snapshotId` to `search_nodes` or `search_checkout_nodes`. Start with a
project name. Pass its returned `codeProjectId` with a filename query, then
also pass the returned `file` with a symbol query. Choose paths carefully
when labels repeat. The UI confirms the raw ID and file on the target page.
The ordinary search contract is unchanged.

This is lexical retrieval with binary character trigrams. HNSW selects a
shortlist for catalogs of at least 512 projects or files, with exact-label
candidates preserved. Smaller scopes and symbols use exhaustive scoring.
The result includes the algorithm and any scope truncation. One catalog
covers up to 10,000 rows and four million label characters. The three
most recently used catalogs share a process-local cache. No vector service
or new installations are required. Similarity does not establish a dependency.

On the 7,558 Runtime labels, 200 probes (167 distinct) gave 99.05% recall@10
against exhaustive scoring of the same features. Index-only p95 measured
0.64 ms versus 5.42 ms for exhaustive scoring. This excludes refinement,
SQLite and transport. A service probe with 40 warm calls at concurrency eight
improved from 104 ms p95 to 7 ms after moving metadata before the large
SQLite overview. The schema remains readable in both column orders.

The signed macOS candidate needed 996 ms for the first project lookup,
545 ms for a cold 4,065-file scope and 50 ms for its first symbol query.
Two sets of 40 warm stdio MCP calls at concurrency eight measured 16 and
49 ms p95. The captured owner for the shared library was labelled
`externals` under `src/libraries`. The chosen file was
`System.Private.CoreLib/src/System/String.Manipulation.cs`. The first
`Substring` overload opened at line 2486 on the matching 48-node page.
These timings are local samples. Recheck ownership and file locations
when changing revisions.
