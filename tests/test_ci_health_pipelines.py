"""Contracts for the self-scan, reusable GitHub action and GitLab component."""
from pathlib import Path
import re
import shutil
import subprocess

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins/atlas-health"


def _workflow(path):
    """Keep GitHub's literal on key, which YAML 1.1 otherwise treats as true."""
    return yaml.load(path.read_text(), Loader=yaml.BaseLoader)


def test_actions_pin_scanner_and_read_only_workflow():
    """Both workflows accept PRs only and expose the reports without requiring write access."""
    own = _workflow(ROOT / ".github/workflows/atlas-health.yml")
    example = _workflow(PLUGIN / "github/atlas-health.example.yml")
    for workflow in (own, example):
        assert list(workflow["on"]) == ["pull_request"]
        assert workflow["permissions"] == {"contents": "read"}
        job = workflow["jobs"]["atlas-health"]
        assert job["continue-on-error"] == "true"
        steps = job["steps"]
        assert steps[0]["with"] == {"fetch-depth": "0", "persist-credentials": "false"}
        for step in steps:
            if step.get("uses", "").startswith("actions/"):
                assert re.fullmatch(r"actions/[\w-]+@[0-9a-f]{40}", step["uses"])
        assert steps[-1]["with"]["path"] == "${{ steps.atlas.outputs.report-directory }}"
    steps = own["jobs"]["atlas-health"]["steps"]
    extract = next(step for step in steps if "run" in step)
    assert extract["env"]["BASE_SHA"] == "${{ github.event.pull_request.base.sha }}"
    assert 'archive "$BASE_SHA"' in extract["run"]
    assert "mkdir -- .atlas-health-base" in extract["run"]
    assert next(step["uses"] for step in steps if step.get("id") == "atlas") == (
        "./.atlas-health-base/plugins/atlas-health/github")


def test_threshold_and_artifact_settings():
    """Check that the two providers share a default and preserve an advisory job."""
    action = _workflow(PLUGIN / "github/action.yml")
    spec, jobs = yaml.safe_load_all((PLUGIN / "gitlab/templates/atlas-health.yml").read_text())
    threshold = spec["spec"]["inputs"]["min-score-drop"]
    assert action["inputs"]["min-score-drop"]["default"] == threshold["default"] == "5"
    assert all(re.fullmatch(threshold["regex"], n) for n in ("1", "5", "99", "100"))
    assert not any(re.fullmatch(threshold["regex"], n) for n in ("", "0", "101", "1.5", "5'"))
    job = jobs["$[[ inputs.job-name ]]"]
    assert job["allow_failure"] is True
    assert job["artifacts"]["reports"]["codequality"] == ".atlas-health-report/gl-code-quality-report.json"
    assert "ATLAS_HEALTH_MIN_SCORE_DROP" in job["script"][0]
    assert "ATLAS_HEALTH_MIN_SCORE_DROP" in action["runs"]["steps"][0]["env"]


@pytest.mark.skipif(not shutil.which("sh"), reason="POSIX runner required")
def test_gitlab_default_branch_baseline_and_missing_refs(tmp_path, monkeypatch):
    """Exercise the actual template without downloading dependencies or calling any remote."""
    _, jobs = yaml.safe_load_all((PLUGIN / "gitlab/templates/atlas-health.yml").read_text())
    script = next(iter(jobs.values()))["script"][0]
    monkeypatch.setenv("CI_PROJECT_DIR", str(tmp_path))
    monkeypatch.setenv("CI_PIPELINE_SOURCE", "push")
    subprocess.run(["sh", "-ec", script], cwd=tmp_path, check=True)
    artifact = ".atlas-health-report/gl-code-quality-report.json"
    assert (tmp_path / artifact).read_text() == "[]\n"
    mr = tmp_path / "mr"
    mr.mkdir()
    monkeypatch.setenv("CI_PROJECT_DIR", str(mr))
    monkeypatch.setenv("CI_PIPELINE_SOURCE", "merge_request_event")
    monkeypatch.setenv("CI_MERGE_REQUEST_EVENT_TYPE", "merged_result")
    monkeypatch.setenv("CI_MERGE_REQUEST_SOURCE_BRANCH_SHA", "")
    result = subprocess.run(["sh", "-ec", script], cwd=mr, capture_output=True)
    assert result.returncode == 2
    assert not (mr / artifact).exists()


def test_gitlab_examples_match_template_inputs():
    """Catch stale consumer snippets when the shared GitLab contract changes."""
    spec, _ = yaml.safe_load_all((PLUGIN / "gitlab/templates/atlas-health.yml").read_text())
    inputs = spec["spec"]["inputs"]
    for name in ("local", "include"):
        example = yaml.safe_load((PLUGIN / f"gitlab/{name}.example.yml").read_text())
        entry, = example["include"]
        assert entry["inputs"].keys() <= inputs.keys()
        assert entry["inputs"]["atlas-sha"] == "REPLACE_WITH_ATLAS_COMMIT_SHA"
        assert entry["inputs"]["min-score-drop"] == inputs["min-score-drop"]["default"]
        if name == "local":
            assert entry["local"] == "/.gitlab/atlas-health.yml"
        else:
            assert entry["file"] == "/templates/atlas-health.yml"


@pytest.mark.skipif(not all(shutil.which(x) for x in ("git", "bash", "tar")), reason="GitHub Linux tooling")
def test_self_scan_uses_base_scanner_when_pr_changes_it(tmp_path, monkeypatch):
    """Run the workflow extraction step against a PR that replaces the scanner script."""
    for name in ("atlas/ci_health.py", "resources/policy.json", "plugins/atlas-health/run.sh"):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("base scanner")
    git = ["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
           "-c", "user.email=ci@example.invalid", "-c", "user.name=CI"]
    subprocess.run([*git, "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run([*git, "add", "."], cwd=tmp_path, check=True)
    subprocess.run([*git, "commit", "-qm", "base"], cwd=tmp_path, check=True)
    base = subprocess.check_output([*git, "rev-parse", "HEAD"], cwd=tmp_path, text=True).strip()
    monkeypatch.setenv("BASE_SHA", base)
    scanner = tmp_path / "plugins/atlas-health/run.sh"
    scanner.write_text("exit 67")
    subprocess.run([*git, "commit", "-qam", "PR"], cwd=tmp_path, check=True)
    workflow = _workflow(ROOT / ".github/workflows/atlas-health.yml")
    steps = workflow["jobs"]["atlas-health"]["steps"]
    script = next(step["run"] for step in steps if "run" in step)
    subprocess.run(["bash", "-ec", script], cwd=tmp_path, check=True)
    assert (tmp_path / ".atlas-health-base/plugins/atlas-health/run.sh").read_text() == "base scanner"
    assert scanner.read_text() == "exit 67"
