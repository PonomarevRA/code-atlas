# Compact position dependencies

Pass `view: "compact"` to `get_position_dependencies` or
`get_checkout_position_dependencies` over MCP, or to the corresponding
`position-dependencies` HTTP route. The default, `"full"`, preserves the
existing response. The compact response identifies itself as
`atlas-position-dependencies/compact-v1`.

Use a one-based line in the saved file and pin `snapshotId`. An optional
`expectedSourceHash` rejects a changed input file with HTTP 409. Graph
publication races also return 409. A successful compact request returns
position, anchor or candidate IDs, source provenance, graph coverage,
truncation and static dependency nodes and edges. It omits detailed AST,
control-flow, and walk metadata. Edges require a captured call-site line.

A compact result publishes dependency nodes and edges only when both
`status="resolved"` and `dependencyFreshness.status="match"`. Atlas verifies
the anchor and retained endpoints against snapshot hashes. It reads up to
four additional files under a combined 1 MiB byte budget. The file attributed
to an edge must agree with the verified source endpoint, when present.
An ambiguous position, changed or missing source, missing trusted hash,
or exceeded verification budget withholds the entire returned subgraph.
Each retained call also requires a matching current lexical occurrence.
Atlas withholds unverified dispatch edges. Even for a matched call site,
`bindingStatus="snapshot-candidate"` identifies the target as a candidate
from the snapshot. Current overload resolution is outside this contract.
Inspect `dependencyFreshness.reason` and rebuild if the source changed.
An empty list does not establish absence of dependencies outside the
reported coverage. This mode provides static evidence and never proves
runtime dispatch.

Gateway forwards the same read-only tool, schema and result under its
configured Atlas backend prefix. Use the Atlas upstream with this version
and refresh the Gateway connection/catalog. Use the existing checkout
session for a local diff; no Gateway projection or additional module is
required. Example arguments for `code-atlas.get_checkout_position_dependencies`:

```json
{"sessionId":"<private session>","snapshotId":"<published snapshot>","file":"src/Sample.cs","line":42,"depth":1,"view":"compact"}
```

## Local editor revisions

The VS Code extension sends `X-Atlas-Editor: vscode` on loopback HTTP requests.
Read `GET /api/projects` with this header to obtain the current editor revision.
After saving an indexed C#, Python, JavaScript or TypeScript file, send
`POST /api/projects/{projectId}/editor-update` with the same header and a JSON body.

```json
{"snapshotId":"<current revision>","file":"src/Sample.cs","expectedSourceHash":"<lowercase SHA-256 of saved bytes>"}
```

Atlas reads the registered file itself and verifies the digest before applying
one Code Tree PUT and before switching revisions. The response includes
`previousSnapshotId`, `snapshotId`, `scope: "editor-session"` and
`status: "updated"` or `"unchanged"`. Identical bytes and a complete return
to the base snapshot require zero PUTs. A structural change can still trigger
global rebinding. Re-read the revision on HTTP 409. For
`editor_rebuild_required`, rebuild the project once with the current Code Tree.
New, renamed, deleted files and project configuration changes require a regular build.

Use the returned ID for compact position queries and C# `trace-value`.
Editor revisions share a project within one server process. The native view
offers static calls with partial coverage. It does not run the full enrichment
pipeline. Node IDs are local to a revision. The regular web and MCP maps stay
pinned to their published snapshot. A new publication or server restart
invalidates the private view. Four changed projects can remain active at once.
If all slots contain changes, another project receives HTTP 429 until a slot
is freed by a rebuild or a full undo.
