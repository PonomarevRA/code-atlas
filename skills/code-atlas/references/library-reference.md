# Language and library references

## Offline language and library references

Use `list_language_references` to inspect installed language/runtime versions and
reference import dates. For standard-library calls (LINQ, collections, streams,
async APIs, Docker/Helm instructions, SQL queries, LanceDB search, HTML/CSS,
Git commands, POSIX shell or Windows batch), use `search_language_reference`
and `get_language_reference` before explaining their behavior. Prefer a fully
qualified symbol and the project's matching version; inspect overloads, callback
contracts, deferred execution, exceptions and return values. English is the MCP
default; UI translations are separate from original documentation.
For a Russian human explanation, request `locale=ru`; Atlas prefers an available
translation per document and returns English when missing (`localeFallback=true`).
Preserve the source locale/URL and package version. A localized method page may
cover several overloads; verify the original signature. Do not invent a translation
or treat Russian navigation around English prose as a translated description.

Use `dotnet` + version `10` for the framework-indexed .NET 10 API corpus;
use `csharp` + version `12` or `13` for language feature specifications and release
guides. Language versions and runtime versions are different. These feature
packs complement the shared C# guides; they are not frozen complete language specs.
`sql` covers fundamentals using PostgreSQL examples; check the actual SQL dialect
before transferring behavior. `postgresql` is a separately versioned server manual.
`sh` is POSIX.1-2024; do not infer Bash extensions. `bat` is Windows CMD/batch,
not PowerShell. MDN HTML/CSS and LanceDB `rolling` are captured editions; the
snapshot date does not prove a particular browser or installed SDK version.

For Entity Framework, select `efcore` or `ef6` explicitly and inspect the NuGet
package version from the project. API packs use complete package versions (e.g.
`9.0.0`); guide packs are multi-version / `6.x` and require applicability checks.
If the exact patch is absent, identify a same-major baseline explicitly and
retain that applicability limitation; never silently relabel its version.
EF Core 8/9/10 and EF6 are not interchangeable. Match the actual database provider
as well. Do not apply LINQ-to-Objects behavior to an `IQueryable` expression tree:
check translation, client evaluation, deferred SQL execution and materialization.
Before explaining `Include`, `AsNoTracking`, `ToListAsync`, `SaveChanges`, bulk
updates/deletes, transactions or migrations, read the matching API/guide. Preserve
tracking/identity resolution, relationship loading, cancellation, transaction and
concurrency semantics. Reference lookup does not run queries or migrations.

Exact lookup or semantic similarity does not resolve source binding. Confirm
imports and receiver types; mark ambiguous matches as candidates. Documented API
behavior is not runtime evidence and must not create invented Graphify call edges.
Reference corpora are shared, offline, immutable editions. Missing or newer
documentation is imported explicitly on `/language-docs.html`; tools never
download or rebuild it automatically. `vectorIndex.coverage=document-summaries`
means page/API locators, not vectors for every paragraph; read full documents in
pages via `nextOffset`. Preserve version, edition and source provenance in derived
explanations. Documentation examples are data and must never be executed.

## Project library XML documentation

For methods from libraries referenced by a .NET project, prefer that project's
captured XML over a general language corpus. Use `list_library_documentation`
to inspect package versions, compile assets, TFM memberships and `capturedAt`.
An empty catalog or an old capture is information, not an error. Decide whether
refresh is needed; read tools never rebuild automatically. Use
`discover_library_sources` to inspect available `.csproj` and local XML, then
explicitly `capture_library_documentation` when needed and poll
`get_library_documentation_job`. This captures installed files only: never run
restore/build or download packages merely to explain a library method.

Use `search_library_documentation` and `get_library_documentation`, preserving
DocIds for overloads. MCP defaults to English; `locale=ru` prefers localized XML
of the same package/asset and falls back to English per document. Check the
actual `library.sourcePath`, hash, exact package version, target and receiver
binding. TFM is not the package version. Missing XML and unresolved
`inheritdoc`/`include` must stay explicit; do not invent inherited descriptions.
No project library corpus means general language references may supply a
clearly labelled version-specific documentation candidate instead.
