# Code Atlas

[Atlas 0.1.25](https://github.com/PonomarevRA/code-atlas/releases/tag/v0.1.25) · [Analyzer reports and Git co-changes](docs/report-layers.md) · [Full Map routes](docs/full-map-journeys.md)

[Русский](README.md) · **English**

**Local code intelligence for developers and AI agents.** Explore call graphs, dependency maps and source code in a desktop app, browser or MCP client.

Atlas helps you understand an unfamiliar project: locate an operation's entrypoint, follow calls, read source, inspect tests/data and explore dependencies. The same interface opens in a browser or an optional desktop window. Local agents such as Codex and Cursor access facts through MCP.

![Code Atlas symbol graph for a sample project](readme-overview.en.png)

[Install](docs/install.en.md) · [Install with an agent](INSTALL_AGENT.md#english) · [Language support and examples](#language-support-and-examples) · [Use the map](#using-atlas) · [Architecture](#how-it-works) · [Documentation](#documentation)

The [VS Code extension](extensions/atlas-vscode/README.md#english) shows callers, callees and variable dependencies next to the editor.

[Inspect As Git search strategy and timings](docs/call-search.md#english)

**VS Code 1.91+** · [Download extension 0.1.3 (.vsix)](https://github.com/PonomarevRA/code-atlas/releases/download/v0.1.25/code-atlas-dependencies-0.1.3.vsix). Run **Extensions: Install from VSIX…** in the Command Palette, select the file and open your project. To explore calls in Atlas itself, choose **As Git**.

**DeepSeek Harness** · [Install the Code Atlas plugin](extensions/deepseek-harness/README.md#english) to search symbols, inspect callers and callees, find paths and trace C# values in Agent mode.

For unfamiliar code, use the [isolated launcher](docs/analysis-sandbox.md#english).
macOS can run it without Docker. Regular application maps run with your user permissions.

## Graph providers and compatibility

| Distribution | Default graph provider |
| --- | --- |
| Standalone macOS and Linux builds from this branch | [Code Tree 0.1.7 / CTI021](https://github.com/PonomarevRA/code-tree/tree/b6dd90cb4ad60211c7433ef3dd0772dd8b9de1a1), with the CLI and C ABI 1 library bundled. |
| Windows | Run the Linux version in WSL to index code. |
| Python source checkout | Use the [Code Tree setup](docs/engineering/code-tree-pilot.md#запуск) to enable a locally built engine. |

Existing maps remain readable. Updating a map publishes a snapshot from the selected provider. Atlas adds project structure, enabled language and framework facts, graph views, and MCP search. Check the coverage summary when interpreting a map.

On macOS and Linux, stop Atlas and run `CodeAtlas --install-code-tree DIR` with a trusted, unpacked Code Tree 0.1.x CLI and matching library (ABI 1, CTI021). Atlas runs both files to verify extraction and incremental updates. Use the same `--data-dir` as your server. Check the active pair with `--code-tree-status` or restore the default with `--reset-code-tree`. From source, use `python -m atlas.cli` in place of `CodeAtlas`. The next startup rebuilds registered code maps one at a time when the engine bytes change or a snapshot has no fingerprint yet. Previous snapshots remain available until publication.

## Language support and examples

| Language or format | What to inspect in Atlas | Example input and expected facts |
| --- | --- | --- |
| C# / .NET | Overloads, inheritance, interface implementations, possible dispatch targets and xUnit tests. Optional Roslyn enrichment reports coverage per snapshot. | [Two overloads](https://github.com/PonomarevRA/code-tree/blob/main/docs/gallery/csharp-overloads/README.en.md) · `Run` calls `Format(string)` and `Format(int)`. |
| TypeScript / JavaScript | Imports and cross-file calls. TypeScript adds interfaces, inheritance and possible dispatch targets. | [Interface call](https://github.com/PonomarevRA/code-tree/blob/main/docs/gallery/typescript/README.en.md) · `Channel.send` and candidate `Email.send`. |
| Python | Definitions, imports, cross-file calls, module initialization and declared pytest cases and fixtures. | [Module initialization](https://github.com/PonomarevRA/code-tree/blob/main/docs/gallery/python-startup/README.en.md) · `app.py → settings.configure`. |
| Java | Classes, methods, inheritance, field access and declared JUnit cases. | [Field access](https://github.com/PonomarevRA/code-tree/blob/main/docs/gallery/java/README.en.md) · `increment` reads and writes `value`. |
| Go | Packages, imports, functions and calls on known receiver types. | [Go call example](https://github.com/PonomarevRA/code-tree/blob/main/docs/gallery/go/README.en.md) · the native call `parseName → token`. |
| C / C++ | Header and call relations. C++ adds inheritance and selected virtual dispatch candidates. | [Header include](https://github.com/PonomarevRA/code-tree/blob/main/docs/gallery/c/README.en.md) · [C++ method call](https://github.com/PonomarevRA/code-tree/blob/main/docs/gallery/cpp/README.en.md). |
| Rust, Kotlin, Swift, Lua / Luau, 1C BSL | Declarations and selected calls, with language-specific module relations where recognized. | [Rust call](https://github.com/PonomarevRA/code-tree/blob/main/docs/gallery/rust/README.en.md) · [Luau module](https://github.com/PonomarevRA/code-tree/blob/main/docs/gallery/luau/README.en.md) · [BSL call](https://github.com/PonomarevRA/code-tree/blob/main/docs/gallery/bsl/README.en.md). |
| SQL and embedded fragments | SQL objects in recognized statements and supported strings. Fragment language can be probed independently of a rebuild. | [SQL reads and writes](https://github.com/PonomarevRA/code-tree/blob/main/docs/gallery/sql/README.en.md) · [SQL in Python](https://github.com/PonomarevRA/code-tree/blob/main/docs/gallery/embedded-sql/README.en.md). |
| Markdown, YAML, Helm | Use the document workspace for headings, keys, template structure and source navigation. | [Documents and logs](#documents-and-logs). |

The [full Code Tree language matrix](https://github.com/PonomarevRA/code-tree/blob/main/docs/language-support.md) covers parser facts for more formats, including Objective-C/Metal, Lisp, hardware and smart contracts. Atlas enrichment and the presentation of specific facts depend on the available sources, build context and enabled mods. See the [reproducible graph gallery](https://github.com/PonomarevRA/code-tree/tree/main/docs/gallery).

### Example · follow a Python call through MCP

In a Code Tree checkout, add the directory `docs/gallery/python-startup/src` as an Atlas project and wait for a snapshot. In the [connected Atlas MCP client](#local-mcp-agents), call `list_projects`, then `search_nodes` with `query="configure"` and that `projectId`. Pass the returned node ID and snapshot ID to `get_neighbors` with the same project. The incoming `calls` come from the module `app.py` and the function `start`. Use `describe_node` to inspect a saved declaration and its source location.

## What you can do

| Task | Atlas capability |
| --- | --- |
| Explore an unfamiliar service | Project/folder/file/symbol hierarchy and entrypoint catalog |
| Understand an operation | Paths from entrypoints, method expansion, conditions/loops and source navigation |
| Find external dependencies | Static HTTP, Kafka, RabbitMQ, database and table facts where identifiable |
| Inspect tests | Annotations, declared inputs and data providers through framework mods |
| Assess changes | Complexity, code health, documentation, file/folder structure and change planning |
| Read documents | Trees for Markdown, YAML, Helm, DOCX, XLSX, PPTX, PDF and logs |
| Work with an agent | Symbol search, code/document facts, change assessment and saved explanatory maps through MCP |
| Customize the view | Light/dark themes, card styles, actions and grouping through mods |

The map comes from **static analysis**, not a trace of a running system. Unknown facts and truncation are explicit; a missing arrow does not prove a dependency is absent.

## Quick start

The [complete installation guide](docs/install.en.md) covers prerequisites, first-map verification, MCP, data, updates and troubleshooting. Copy the current repository URL from GitHub's **Code** menu and substitute it in `git clone "<repository-url>" code-atlas`, or extract the supplied source ZIP. Open a terminal in the source directory.

Use **64-bit Python 3.12 or 3.13**; use ARM64 Python on Apple Silicon. Initial dependency installation needs network access or a compatible prepared wheelhouse.

**macOS / Linux:**

```sh
python3 --version
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.lock
.venv/bin/python -m pip check
.venv/bin/python -m atlas.cli --open
```

**Windows PowerShell** (existing snapshots only). For new builds use Linux under WSL with Code Tree.

```powershell
python --version
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.lock
.\.venv\Scripts\python.exe -m pip check
.\.venv\Scripts\python.exe -m atlas.cli --open
```

Open **http://127.0.0.1:8765**; check `/api/health` and keep the terminal open. Stop with `Ctrl+C`. For subsequent launches, run only the last command. On macOS/Linux `sh start.sh --open` wraps the existing `.venv` without installing packages. `.venv/`, `wheelhouse/` and `dist/` are not supplied by a Git checkout.

To ask a local agent to perform and verify the installation, use the [copyable English task](INSTALL_AGENT.md#english). It preserves other MCP servers, data and existing installations, and separates actual verification from setup.

### Optional desktop window and native packages

Install `packaging/requirements-desktop.txt` in the prepared environment and run its Python with `-m atlas.cli --desktop`. macOS uses WKWebView, Windows needs WebView2 Runtime, and Linux needs QtWebEngine, system GUI libraries and a graphical session. Browser mode avoids that optional GUI stack. [Desktop/build requirements](packaging/README.md).

Open this repository’s **Releases** tab and choose the installer for your OS and CPU. The package includes its Python runtime and base parsers. If your target has no installer, use the source instructions above. [Native target boundaries](packaging/BUILD-TARGETS.md) · [Native installation/update](packaging/UPDATING.md).

## Using Atlas

### First five minutes

1. Select an authorized local repository by its absolute path and choose **«Построить карту»** (build map). Remote cloning is a separate network action.
2. Wait for the snapshot. Health and available search indexes may continue updating in background jobs.
3. Start with an HTTP operation, MCP tool, message handler or test in the entrypoint catalog; otherwise search for a method/file by name.
4. Double-click a card to open its path. Expand calls and inspect source to verify details.
5. Inspect the selected card and health on the right. **Ctrl/Cmd+F** opens map search; Back/Forward restore previous context.
6. After source changes choose **«Обновить индекс»** (update index). A saved snapshot does not update itself.

For an HTTP service, follow `handler → service → data loader → result`. For tests, start with a test, its annotations and data provider. Values declared in a test do not mean the test ran.

[Explore code](docs/wiki/Explore-Code.md) · [Test/data walkthrough](docs/wiki/Walkthrough-Tests.md). Some detailed reference pages are currently in Russian.

### Documents and logs

Open **«Документы»** (Documents), choose a directory or registered project, select files and build a map. The left tree, central structure/tables and right content pane share source coordinates. Agents read saved trees and table windows without reparsing originals.

Readers support `.md`, `.yaml`/`.yml`, static Helm charts, `.docx`, `.xlsx`, `.pptx`, text-based PDF and log profiles. **No OCR**; Excel formulas are not recalculated and Helm templates are not executed. [Formats and limits](docs/document-maps.md).

### Local MCP agents

Ready skills for Codex, Cursor, Claude Code, DeepSeek Harness and other clients
are listed in [skills/README.md](skills/README.md). Use `code-atlas` for code/data
exploration and `code-atlas-engines` for engine verification and setup.
[AGENTS.md](AGENTS.md) explains when an agent should offer installation.
Follow the [client setup steps](skills/README.md) to install the complete skill folders in your chosen project.

Keep Atlas running on the same computer as the MCP process. Use **«Для агентов · Cursor / MCP»** or `/api/agent-setup/config` to generate the real executable, port and project scope. Merge only the Atlas entry into the client's settings, reconnect MCP and start a new chat. Verify `list_projects`, then `search_nodes`/`describe_node` against the returned snapshot scope. HTTP setup URLs are not HTTP MCP transport endpoints.

[Step-by-step MCP setup](docs/install.en.md#4-connect-a-local-agent-through-mcp) · [MCP reference](docs/wiki/Agents-and-MCP.md).

Example requests:

> Find this HTTP handler, explain its path to the database and save a small map.
>
> Show tests using this data provider and the values declared in source.
>
> Before editing, capture health for the selected files, plan changes and compare the result afterward.

MCP supplies facts/tools; the agent composes the explanation. The external AI client's configuration determines where retrieved source context is sent.

### Mods, search and fact collection

In **«Моды»** enable language/framework rules, presentation and workflows. User mods live under `<data-dir>/mods`; active rules affect new snapshots, so rebuild after changes.

Language adapters cover C#, Python, Java, JavaScript/TypeScript, Go, C++, Kotlin, PHP, Rust and Swift with different levels of construct coverage. JUnit, TestNG, xUnit, NUnit, MSTest, Allure, Gradle and HTML/project rules use separate mods.

Additional semantic engines are optional. Distinguish local discovery, compatibility and actual application to a snapshot; installation alone does not prove enrichment. Semantic search needs a separately prepared local embedding model; the code map and name search work without it. `langgraph-guide` collects facts and `automatic-documentation` formats Markdown; **those mods currently have no connected LLM**.

[Atlas mods](docs/mods-and-graphify.md) · [Semantic search](docs/semantic-search.md) · [LangGraph workflows](docs/mods-langgraph.md) · [Code health](docs/code-health.md).

[Atlas Health in CI](plugins/atlas-health/README.en.md) compares readability and documentation scores for edited methods and flags lines for review. The check is advisory. [GitHub Actions](plugins/atlas-health/github/atlas-health.example.yml) · [GitLab CI](plugins/atlas-health/gitlab/local.example.yml)

## How it works

Atlas is a Python service with a local HTTP API, shared web interface and MCP access. Code Tree extracts symbols and relations on macOS and Linux. Atlas queues older registered maps with available sources for a sequential Code Tree rebuild on startup. The last snapshot stays available until the next one is published. Use `trace_value` on CTI021 for C# value flow. Atlas then enriches and publishes the snapshot. Document parsers create separate structured trees. API/UI/MCP consume these saved facts; health/search may run as background work. Current-source reads have separate provenance and may differ from the snapshot.

| Directory | Responsibility |
| --- | --- |
| [`atlas/`](atlas/) | CLI, API, storage, analysis, MCP, health and search |
| [`atlas/code_tree_adapter.py`](atlas/code_tree_adapter.py) | Native stream and C API |
| [`atlas/flow_languages/`](atlas/flow_languages/) | Language adapters for method flow |
| [`atlas/documents/`](atlas/documents/) | Document parsing/storage |
| [`atlas/research/`](atlas/research/) | LangGraph fact-collection workflows |
| [`web/`](web/) | Maps, cards, source panes and pages |
| [`mods/`](mods/) | Language/library/document/presentation mods |
| [`packaging/`](packaging/) | Native builds/installers/update scripts |
| [`tests/`](tests/), [`docs/`](docs/) | Checks, guides and examples |

[Architecture and request walkthrough](docs/architecture.md).

## Dependencies

Code Tree extracts code. FastAPI/Uvicorn serve local HTTP; the MCP Python SDK exposes agent tools; Tree-sitter/Pygments parse/highlight. NetworkX, local PyGraphistry/igraph provide graph analysis without a Graphistry account or GPU. FastEmbed/LanceDB provide optional semantic indexing; LangGraph manages fact-collection stages. Document libraries include python-docx, python-pptx, pypdf/pdfplumber and openpyxl. Drain3/lnav support logs. Cython/PyInstaller support native distribution; pywebview provides the optional window.

[Direct dependencies and native components](docs/third-party.md). Exact source versions: [requirements.lock](requirements.lock); desktop/build extras: [packaging/](packaging/). The official openpyxl upstream is [Heptapod](https://foss.heptapod.net/openpyxl/openpyxl).

## Data, updates and offline use

User data is separate from the application: macOS `~/Library/Application Support/Code Atlas`, Windows `%LOCALAPPDATA%\Code Atlas`, Linux `${XDG_DATA_HOME:-~/.local/share}/code-atlas`. An existing installation locator can select another directory; use the startup output as the actual path. Override with `--data-dir` or `ATLAS_DATA_DIR`, outside analyzed repositories. Managed clones/backups are adjacent `<data-dir>-repositories` / `<data-dir>-backups`.

Once dependencies are prepared, normal analysis/map reads are local. Git clones, dependency preparation, models and reference acquisition may need explicit network access. Executable JS/Python mods are trusted code with your account's permissions. Dynamic dispatch/reflection/computed resource names can remain unresolved; health is advice for review, not proof of correctness.

Native replacement uses a temporary copy of the previous application while verifying installation. After success, an inactive copy without protected data may be removed; a permanent rollback copy is not guaranteed. This is separate from user-data backups.

[Source updates, backups and offline preparation](docs/install.en.md#6-data-and-updates) · [Data/storage reference](docs/project-storage.md) · [Native update workflow](packaging/UPDATING.md).

## Development and checks

```sh
.venv/bin/python -m pytest -q
node tests/test_project_wiki.mjs
```

On Windows use `.venv\Scripts\python.exe`. JavaScript checks and wiki rebuilding need Node.js; CI uses Node 22. Rebuild the bundled wiki after editing `docs/wiki/` with `node scripts/build_project_wiki.mjs`. Native packaging additionally needs its toolchain/build dependencies and real executable/desktop checks; unit tests do not replace running the built application. [Build requirements](packaging/README.md) · [Target boundaries](packaging/BUILD-TARGETS.md).

## Documentation

- [Install manually](docs/install.en.md) or [with a local agent](INSTALL_AGENT.md#english).
- [Prepare a public source package](docs/publication.md).
- [User wiki](docs/wiki/Home.md), [code map](docs/wiki/Explore-Code.md), [tests/data](docs/wiki/Walkthrough-Tests.md).
- [MCP agents](docs/wiki/Agents-and-MCP.md), [health/planning](docs/code-health.md).
- [Documents/logs](docs/document-maps.md), [semantic search](docs/semantic-search.md).
- [Mods](docs/mods-and-graphify.md), [analysis rules](docs/analysis-mods.md), [third-party components](docs/third-party.md).
- [Native updates](packaging/UPDATING.md), [shutdown contract](docs/engineering/standalone-shutdown.md).

The app's wiki entry opens the bundled guide; its source pages live in `docs/wiki/`. Some technical references are currently available only in Russian.
