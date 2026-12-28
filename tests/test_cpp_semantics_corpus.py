"""Regression controls for the C++ MCP measurement, independent of a running server."""

import json

import pytest

from scripts.cpp_semantics_mcp import description, site_evidence
from scripts.measure_cpp_semantics import DATA, measure_site, score, verify_sources


@pytest.fixture
def sample():
    """Load independent copies so each negative control mutates only its own evidence."""
    corpus = json.loads((DATA / "corpus-v1.json").read_text(encoding="utf-8"))
    evidence = json.loads((DATA / "evidence-v1.json").read_text(encoding="utf-8"))
    return corpus, evidence


def test_replay_keeps_independent_denominators(sample):
    """Inventory, AST events, candidate links, readability and test discovery differ."""
    corpus, evidence = sample
    report = score(corpus, evidence)
    for kind in ("constructor", "method", "function"):
        assert report[kind]["positions"] == 13
    total = report["all"]
    assert (total["parsed"], total["unavailable"]) == (20, 19)
    assert (total["calls"], total["exactEvents"], total["eventsWithoutTarget"]) == (34, 17, 8)
    assert (total["local"], total["eventMatch"], total["graphMatch"]) == (29, 9, 19)
    assert (total["controls"], total["controlEvents"], total["controlGraphCandidates"]) == (5, 0, 2)
    assert total["graphWrong"] == total["eventWrong"] == total["wrongEvents"] == 0
    assert total["graphUnknown"] == total["eventUnknown"] == 0
    health = evidence["snapshotHealth"]
    assert (health["assessedMethods"], health["totalMethods"]) == (0, 112)
    assert all(entry["status"] == "unavailable" for entry in evidence["workingHealth"].values())
    coverage = evidence["coverage"]
    assert coverage["tests"] == 0 and coverage["staticCandidates"]["byProvider"] == {"native-python": 1086}
    assert coverage["runtime"]["testExecution"] == "unknown"


def test_graph_candidate_does_not_fill_missing_flow(sample):
    """PackInput has an inspect candidate and zero flow events at the annotated position."""
    corpus, evidence = sample
    item, row = corpus["positions"][0], evidence["rows"][0]
    assert (item["name"], row["sourceStatus"], row["eventCount"]) == ("PackInput", "unresolved", 0)
    counts = measure_site(item, row, evidence["nodes"])
    assert counts["graphMatch"] == 1 and counts["exactEvents"] == 0
    row["edges"][0]["target"] = row["nodeId"]
    assert measure_site(item, row, evidence["nodes"])["graphWrong"] == 1
    row["edges"][0]["target"] = "not-in-corpus"
    assert measure_site(item, row, evidence["nodes"])["graphUnknown"] == 1


def test_same_line_wrong_span_is_not_a_match(sample):
    """A nested call on the same line cannot supply the outer event."""
    corpus, evidence = sample
    item, row = corpus["positions"][22], evidence["rows"][22]
    assert item["expression"] == "wide(tail)" and len(row["edges"]) == 2
    row["events"][0]["column"] += 1
    counts = measure_site(item, row, evidence["nodes"])
    assert counts["wrongEvents"] == 1 and counts["eventMatch"] == 0
    assert counts["graphMatch"] == 1 and counts["graphWrong"] == 0


def test_corpus_rejects_drift_and_duplicates(sample, tmp_path):
    """Fail closed on changed input bytes, stale MCP captures or repeated sample positions."""
    corpus, evidence = sample
    (tmp_path / "src").mkdir()
    (tmp_path / "src/archive.cpp").write_bytes(b"changed")
    with pytest.raises(ValueError, match="Source changed"):
        verify_sources(corpus, tmp_path)
    with pytest.raises(ValueError, match="Stale source"):
        site_evidence({"sourceProvenance": {"status": "changed"}}, corpus["positions"][0], "old")
    corpus["positions"][1] = corpus["positions"][0]
    with pytest.raises(ValueError, match="Repeated position"):
        score(corpus, evidence)


def test_mcp_page_gap_never_counts_as_no_events():
    """Require a continuous detail stream and retain an event found only on page two."""
    first = dict(nodeId="n", sourceHash="h", projection=dict(offset=0, totalDetails=2, detailsRemaining=True),
                 details=[dict(path=["methodFlow", "status"], value="parsed")])
    last = dict(nodeId="n", sourceHash="h", projection=dict(offset=1, totalDetails=2, detailsRemaining=False),
                details=[dict(path=["events", 0], value={"kind": "call"})])
    assert description([first, last])["events"] == [{"kind": "call"}]
    with pytest.raises(ValueError, match="Unfinished"):
        description([first])
    with pytest.raises(ValueError, match="Gap"):
        description([last])
