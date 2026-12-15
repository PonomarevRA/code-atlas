# Atlas Health for CI

[Русский](README.md)

Atlas Health compares two exact Git revisions and reports local metrics for methods affected by the diff. The pilot supports C#, Python, Java, JavaScript, TypeScript, Go, and Rust. Reports include readability R, nesting, size, documentation, analysis coverage, and findings with file and line locations. Graph-dependent H, O, and T are unavailable in the pilot. Reports omit source text and diff excerpts.

## Read the summary

Check coverage and skipped files first. A run can be `partial` even with all files analyzed, for example when method identities are ambiguous. Each file revision allows up to 512 declarations and 1 MiB. A run considers up to 256 supported files and 16 MiB across both revisions. A diff with no supported files has a dedicated message.

Each metric counts only pairs with scores on both sides. Set `min-score-drop` to a string from `'1'` to `'100'`. Changes of at least five points count as improvements or regressions by default. Other finding rules are independent. For example, R 100 → 76 triggers a regression at `'24'` and stays in the detailed data at `'25'`.

The summary lists up to ten largest drops at HEAD declaration lines. Findings target changed lines. A deleted method stays in JSON without an inline annotation. A change in declaration identity can appear as a removal and an addition.

The pilot is advisory. Findings do not fail the scan. Execution errors remain visible and are tolerated by the example jobs. Leave the GitHub job out of required branch protection checks.

## New architecture violations in MRs and PRs

Add `architecture-rules.json` to the root of the base branch. GitLab and GitHub use the existing scan step. The policy from the diff base applies to both Git trees. A waiver added in the current PR will take effect on subsequent comparisons after merge. Findings remain advisory.

This example prevents the domain module from importing the web layer. Only the legacy adapter can import the specified contracts file.

```json
{
  "version": "atlas-architecture-v1",
  "pythonRoot": "src",
  "layers": [
    {"id": "domain", "paths": ["src/domain/*.py"]},
    {"id": "web", "paths": ["src/web/*.py"]}
  ],
  "rules": [{
    "id": "domain-no-web",
    "kind": "forbidden",
    "layers": ["domain"],
    "target": ["web"],
    "relations": ["python-import"],
    "exceptions": [{
      "source": "src/domain/legacy.py",
      "target": "src/web/contracts.py",
      "relation": "python-import",
      "reason": "Temporary adapter until contracts move to the domain package"
    }]
  }]
}
```

- Each exception requires two exact repository-relative paths, a relation and a reason. Only layer selectors accept wildcards. An exception applies to one direction in one rule. To check cycles use `"kind": "cycles"` and `"layers": ["domain", "web"]` without `target`.
- Select Python files for static `python-import` rules with an explicit `pythonRoot`. Select `.csproj`, `.fsproj` or `.vbproj` manifests for `project-reference`. The scanner runs neither MSBuild nor project code. Project IDs and `code-dependency` require a snapshot and remain unconfirmed in CI.
- Inspect `architecture.new` in `atlas-health.json` for new file pairs and changed cyclic components with up to 16 witness edges each. Moving a line preserves the dependency identity. Inline annotations require a witness on an added HEAD line.
- `unknownRules` lists rules that could not be fully compared. These produce no claims of new violations. An invalid policy reports `unknown`. Missing configuration reports `not-configured`. Each revision permits up to 20,000 paths and 16 MiB of selected source with a 1 MiB per-file limit. Base configuration is limited to 256 KiB.

## GitLab

### One repository

1. Copy the [template](gitlab/templates/atlas-health.yml) to the target project's `.gitlab/atlas-health.yml`. Merge the [local include](gitlab/local.example.yml) into the existing `include` list in the root `.gitlab-ci.yml`. No component registry is required.
2. Replace `REPLACE_WITH_ATLAS_COMMIT_SHA` with the full 40-character lowercase hex SHA of a published Atlas commit containing this plugin version. Choose an existing stage. For a mirror, add its HTTPS URL as `inputs.atlas-repository`. The runner needs access to the repository and Python wheels. GitLab must support [include:inputs](https://docs.gitlab.com/ci/yaml/#includeinputs).
3. Enable MR pipelines in the root pipeline rules. Run the default branch pipeline, open an MR and check the `atlas-health` job.

### Shared template for several projects

1. Choose a published full Code Atlas commit SHA containing this directory and the `atlas.ci_health` module. The runner needs read access to the Atlas repository over HTTPS and a Python wheel source. Set the `atlas-repository` input if you use an Atlas mirror.
2. Copy the [component template](gitlab/templates/atlas-health.yml) to `templates/atlas-health.yml` in a component project on the same GitLab instance and commit it. To include by a Catalog version, release the component to the GitLab CI/CD Catalog. The template and Atlas commits can differ.
3. Add the following include to the consumer project's `.gitlab-ci.yml`. Replace the project path and both placeholders. Ensure `test` exists in the consumer pipeline stages. The [include:project example](gitlab/include.example.yml) uses the same template without requiring Catalog registration.

```yaml
include:
  - component: $CI_SERVER_FQDN/platform/code-atlas-components/atlas-health@REPLACE_WITH_COMPONENT_COMMIT_SHA
    inputs:
      stage: test
      atlas-sha: REPLACE_WITH_ATLAS_COMMIT_SHA
```

The consumer configuration must enable `merge_request_event` pipelines. If it uses `workflow: rules`, check that those rules admit the event. Add `tags` to the `atlas-health` job in the consumer configuration if its runners require tags.

Use a Linux container runner with Git and Python 3.12. The job fetches Git objects into a separate bare repository using GitLab's normal read access. It uses `CI_COMMIT_SHA` for detached MR pipelines and `CI_MERGE_REQUEST_SOURCE_BRANCH_SHA` for merged-results and merge-train pipelines. The comparison base is `CI_MERGE_REQUEST_DIFF_BASE_SHA`. When the exact objects are unavailable, the job reports an error.

Open the `atlas-health` job artifacts or the MR **Code Quality** report. GitLab looks for a baseline pipeline report when comparing findings. The default-branch job publishes an empty Code Quality baseline because Atlas findings describe an MR diff. For other target branches or older bases without a baseline report, use the job artifacts. Inline diff markers depend on the GitLab version and tier. [CI/CD components](https://docs.gitlab.com/ci/components/) · [Code Quality](https://docs.gitlab.com/ci/testing/code_quality/) · [Baseline pipeline selection](https://docs.gitlab.com/ci/testing/#baseline-pipeline-selection)

## GitHub Actions

The [Atlas self-check](../../.github/workflows/atlas-health.yml) extracts the scanner from the exact PR base tip. Scanner changes take effect for subsequent PRs after merge. Other projects should use the external action pinned to a published commit containing this plugin version.

1. Copy the [workflow example](github/atlas-health.example.yml) to `.github/workflows/atlas-health.yml` in the consumer repository.
2. Replace `REPLACE_WITH_ATLAS_COMMIT_SHA` with a published full Atlas commit SHA containing the [composite action](github/action.yml). For a private mirror, grant the consumer repository access to the action using GitHub settings.
3. Open a PR and inspect **Checks**, the job summary, and the `atlas-health` artifact.

The workflow uses `pull_request` with `contents: read`. Checkout supplies Git objects. The job does not run code from the PR. The action computes the merge base from the event's exact SHAs and emits up to ten file and line annotations. Paths that differ between PR HEAD and the check revision remain in the full artifact with PR HEAD coordinates. Keep `fetch-depth: 0` so the common ancestor is available. The example targets GitHub.com with `actions/upload-artifact` v4. Check uploader compatibility if you use GitHub Enterprise Server. [Composite actions](https://docs.github.com/en/actions/reference/workflows-and-actions/metadata-syntax) · [Annotations and summaries](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-commands)

## Reproduce locally

From a trusted Atlas checkout, use Git and Python 3.12. Supply the exact MR or PR commit SHAs. The fifth argument selects a new temporary virtual environment.

```sh
work=$(mktemp -d)
ATLAS_HEALTH_MIN_SCORE_DROP=5 sh plugins/atlas-health/run.sh /absolute/path/to/repo BASE_SHA HEAD_SHA "$work/report" "$work/venv"
```

The output directory contains `atlas-health.json`, `atlas-health.md`, and `gl-code-quality-report.json`. Check the summary for assessed files and methods. Match the two SHAs and analyzer version when comparing runs.
