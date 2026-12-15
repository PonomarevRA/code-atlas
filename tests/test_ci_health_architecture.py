"""Static architecture exceptions and advisory deltas from real Git objects."""
import json

import pytest
from pydantic import ValidationError

from atlas.architecture_engine import rules_identity
from atlas.architecture_rules import Rules
from atlas.ci_health import analyze
from test_architecture_engine import config, fixture, run
from test_ci_health import commit, git, run_pilot


def _exception(**changes):
    """Grant the original edge alone, with an explanation that must not enter CI."""
    return {"source": "a/main.py", "target": "b/service.py", "relation": "python-import",
            "reason": "ADAPTER_REASON_CANARY", **changes}


def _repository(root, rules):
    """Start an independent history with a policy and a pre-existing violation."""
    git(root, "init", "-q")
    fixture(root)
    (root / "b/new.py").write_text("pass\n")
    (root / "architecture-rules.json").write_text(json.dumps(rules))
    return commit(root, "base")


@pytest.mark.parametrize("changes", [
    {"reason": "   "}, {"source": "../outside.py"}, {"source": "a/*.py"},
    {"target": "/b/service.py"}, {"relation": "project-reference"},
])
def test_invalid_exceptions_fail_closed(changes):
    """Disallow wildcard waivers, path escapes and scope mismatches."""
    rules = config().model_dump()
    rules["rules"][0]["exceptions"] = [_exception(**changes)]
    with pytest.raises(ValidationError):
        Rules.model_validate(rules)


@pytest.mark.parametrize("kind", ["forbidden", "cycles"])
def test_exception_scoped_to_exact_edge_and_rule(tmp_path, kind):
    """A waiver removes a specific edge only in one rule, including cycle detection."""
    fixture(tmp_path, cycle=True)
    raw = config(kind).model_dump()
    original = raw["rules"][0]
    raw["rules"].append(dict(original, id="special", exceptions=[_exception()]))
    rules = Rules.model_validate(raw)
    result = run(tmp_path, rules)
    assert [row["ruleId"] for row in result["findings"]] == ["boundary"]
    assert result["rules"][1]["appliedExceptions"] == 1
    raw["rules"][1]["exceptions"] = [_exception(source="b/service.py", target="a/main.py")]
    changed = Rules.model_validate(raw)
    assert rules_identity(changed) != rules_identity(rules)
    if kind == "forbidden":
        assert run(tmp_path, changed)["rules"][1]["status"] == "violated"


def test_ci_uses_base_rules_and_never_executes_sources(tmp_path):
    """Moved violations stay existing. A PR cannot waive its own new edge."""
    repo = tmp_path / "repo"
    repo.mkdir()
    base = _repository(repo, config().model_dump())
    (repo / "architecture-rules.json").write_text("invalid HEAD policy")
    (repo / "a/main.py").write_text(
        "raise RuntimeError('SOURCE_CANARY')\nfrom b.service import work\nimport b.new\n")
    head = commit(repo, "new edge")
    (repo / "a/main.py").write_text("pass\n")
    output = tmp_path / "out"
    result = run_pilot(repo, base, head, output)
    assert result.returncode == 0, result.stderr
    report_text = (output / "atlas-health.json").read_text()
    assert "SOURCE_CANARY" not in report_text
    architecture = json.loads(report_text)["architecture"]
    assert architecture["status"] == "complete"
    assert architecture["newCount"] == architecture["inlineCount"] == 1
    assert architecture["new"][0]["witness"][0]["target"] == "b/new.py"
    warning, = json.loads((output / "gl-code-quality-report.json").read_text())
    assert warning["location"] == {"path": "a/main.py", "lines": {"begin": 3}}
    assert warning["fingerprint"] == architecture["new"][0]["id"]
    assert "1** new violations" in (output / "atlas-health.md").read_text()


def test_ci_waiver_does_not_mask_another_target(tmp_path):
    """Explicit exceptions apply to base and HEAD under the same trusted policy."""
    raw = config().model_dump()
    raw["rules"][0]["exceptions"] = [_exception(target="b/new.py")]
    base = _repository(tmp_path, raw)
    (tmp_path / "a/main.py").write_text("import b.service\nimport b.new\n")
    result = analyze(tmp_path, base, commit(tmp_path, "waived"))
    assert result["architecture"]["appliedExceptions"] == 1
    assert result["architecture"]["new"] == []
    assert "ADAPTER_REASON_CANARY" not in json.dumps(result)


def test_partial_base_does_not_establish_newness(tmp_path):
    """No proof of absence in the base means no new violation can be asserted."""
    _repository(tmp_path, config().model_dump())
    (tmp_path / "a/main.py").write_text("broken !")
    base = commit(tmp_path, "broken")
    (tmp_path / "a/main.py").write_text("import b.new\n")
    report = analyze(tmp_path, base, commit(tmp_path, "valid"))
    assert report["architecture"]["unknownRules"] == ["boundary"]
    assert report["status"] == report["architecture"]["status"] == "partial"
    assert report["architecture"]["new"] == []


def test_cycle_annotation_uses_changed_head_side(tmp_path):
    """A new cycle can include a pre-existing import in the other direction."""
    base = _repository(tmp_path, config(kind="cycles").model_dump())
    (tmp_path / "b/service.py").write_text("import a.main\n")
    report = analyze(tmp_path, base, commit(tmp_path, "cycle"))
    assert report["architecture"]["newCount"] == 1
    assert report["findings"][0]["location"]["path"] == "b/service.py"


def test_dotnet_manifest_without_method_scores(tmp_path):
    """GitLab and GitHub get a changed manifest line without evaluating MSBuild."""
    rules = config(relations=["project-reference"]).model_dump()
    for item in rules["layers"]:
        item["paths"] = [item["id"] + "/*.csproj"]
    _repository(tmp_path, rules)
    source = tmp_path / "a/A.csproj"
    source.write_text("<Project/>")
    (tmp_path / "b/B.csproj").write_text("<Project/>")
    base = commit(tmp_path, "manifests")
    source.write_text('<Project>\n<ProjectReference Include="../b/B.csproj"/>\n</Project>')
    head = commit(tmp_path, "new reference")
    report = analyze(tmp_path, base, head)
    assert report["architecture"]["status"] == "complete"
    assert report["findings"][0]["location"] == {"path": "a/A.csproj", "lines": {"begin": 2}}
    source.write_text("<broken")
    broken = analyze(tmp_path, head, commit(tmp_path, "malformed manifest"))
    assert broken["architecture"]["status"] == "partial"


def test_invalid_policy_reports_unknown_without_echo(tmp_path):
    """A broken configuration is distinct from a project that has not opted in."""
    base = _repository(tmp_path, {"invalid": "POLICY_CANARY"})
    (tmp_path / "a/main.py").write_text("import b.new\n")
    report = analyze(tmp_path, base, commit(tmp_path, "change"))
    assert report["status"] == "partial"
    assert report["architecture"]["status"] == "unknown"
    assert "POLICY_CANARY" not in json.dumps(report)


def test_gitlab_bare_scan_with_one_unsupported_rule(tmp_path):
    """A graph-only rule cannot hide a proven regression in a bare Git repository."""
    repo = tmp_path / "checkout"
    repo.mkdir()
    raw = config().model_dump()
    raw["rules"].append(dict(raw["rules"][0], id="snapshot-only", relations=["code-dependency"]))
    base = _repository(repo, raw)
    (repo / "a/main.py").write_text("import b.new\n")
    head = commit(repo, "new edge")
    bare = tmp_path / "objects"
    git(repo, "clone", "--local", "--bare", str(repo), str(bare))
    report = analyze(bare, base, head)
    assert report["architecture"]["status"] == "partial"
    assert report["architecture"]["unknownRules"] == ["snapshot-only"]
    assert report["architecture"]["newCount"] == 1
    assert report["architecture"]["new"][0]["ruleId"] == "boundary"


def test_skipped_oversize_member_cannot_produce_clean_result(tmp_path, monkeypatch):
    """Budgeting applies before requesting any layer source bytes from Git."""
    import atlas.ci_health_architecture as architecture
    base = _repository(tmp_path, config().model_dump())
    (tmp_path / "b/new.py").write_text("pass\n" * 100)
    head = commit(tmp_path, "larger member")
    monkeypatch.setattr(architecture, "MAX_BYTES", 100)
    report = analyze(tmp_path, base, head)
    assert report["architecture"]["unknownRules"] == ["boundary"]
    assert report["architecture"]["status"] == "partial"
