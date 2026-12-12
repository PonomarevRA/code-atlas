"""Keep code-extraction failures distinct from deferred data in bounded agent responses."""
from copy import deepcopy
import pytest
from atlas.analysis_diagnostics import diagnostic_summary
from atlas.agent_views import search_nodes
from atlas.mcp_response_budget import compact_description


@pytest.mark.parametrize('failed,deferred,program_status', [(0, 4, 'complete'), (1, 4, 'partial'), (0, 0, 'complete')])
def test_coverage_explains_deferred_data_without_hiding_overall_partial(failed, deferred, program_status):
    """
    Describe only detected-file extraction; the overall snapshot keeps its original status.

    Args:
        failed: Actual file-extraction failures in this test snapshot.
        deferred: Validated data reports excluded from code indexing.
        program_status: Expected extraction status, not proof of resolved program behavior.
    """
    diagnostics = {'analysisStatus': 'partial' if failed + deferred else 'complete',
                   'errorCount': failed + deferred, 'sourceFileCount': 20,
                   'processedFileCount': 20 - failed - deferred,
                   'failedFileCount': failed, 'excludedDataCount': deferred, 'truncated': False}
    graph = {'nodes': [], 'edges': [], 'metadata': {'snapshotId': 's', 'analysisDiagnostics': diagnostics}}
    before = deepcopy(graph)
    result = search_nodes(graph, 'missing')
    assert result['analysisStatus'] == diagnostics['analysisStatus']
    assert result['coverage']['programExtractionStatus'] == program_status
    assert result['coverage']['deferredDataStatus'] == ('not-analyzed' if deferred else 'none-reported')
    assert result['coverage']['failedFileCount'] == failed
    assert result['coverage']['excludedDataCount'] == deferred
    compacted = compact_description({**result, 'factualSummary': 'x' * 100000}, 's', 'n', ())
    assert compacted['coverage'] == result['coverage']
    assert graph == before


def test_legacy_or_invalid_counters_never_imply_complete_program_extraction():
    """
    Missing or malformed legacy coverage remains unknown rather than being upgraded to healthy.
    """
    for diagnostics in ({}, {'failedFileCount': False, 'excludedDataCount': 0},
                        {'failedFileCount': -1, 'excludedDataCount': 0}):
        result = diagnostic_summary({'metadata': {'analysisDiagnostics': diagnostics}})
        assert 'programExtractionStatus' not in result['coverage']
