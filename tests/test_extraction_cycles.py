"""Actual selected provider resources must participate in performance input fences."""
import importlib.util
from pathlib import Path


def test_override_mutation_changes_executed_resource_fence(tmp_path, monkeypatch):
    """
    Detect an override mutation even when repository production files are unchanged.

    Parameters
    ----------
    tmp_path : Path
        Isolated repository and provider directories supplied by pytest.
    monkeypatch : pytest.MonkeyPatch
        Temporarily selects the isolated repository and provider override.
    """
    path=Path(__file__).resolve().parents[1]/'tools/performance/extraction_cycles.py'
    spec=importlib.util.spec_from_file_location('extraction_campaign_test',path)
    campaign=importlib.util.module_from_spec(spec);spec.loader.exec_module(campaign)
    root=tmp_path/'repository'
    (root/'atlas').mkdir(parents=True)
    (root/'resources/integrations/graphify').mkdir(parents=True)
    (root/'requirements.in').write_text('base')
    (root/'resources/integrations/graphify/requirements.in').write_text('provider')
    override=tmp_path/'selected'
    override.mkdir()
    target=override/'json_data_probe.py';target.write_text('before')
    monkeypatch.setattr(campaign,'ROOT',root)
    monkeypatch.setattr(campaign,'PROVIDER_RESOURCES',override)
    before=campaign.production_manifest()
    target.write_text('after')
    after=campaign.production_manifest()
    changed={key for key in before.keys()|after.keys() if before.get(key)!=after.get(key)}
    assert changed=={'override:json_data_probe.py'}
    assert before['override:root']==str(override)
    assert before['harness:sha256']==after['harness:sha256']


def test_freeze_rejects_source_nested_destinations_before_copy(tmp_path, monkeypatch):
    """
    Reject recursive copy destinations before creating any corpus directory.

    Parameters
    ----------
    tmp_path : Path
        Isolated source and forbidden destination paths supplied by pytest.
    monkeypatch : pytest.MonkeyPatch
        Temporarily selects each source, output and corpus combination.
    """
    import pytest
    path=Path(__file__).resolve().parents[1]/'tools/performance/extraction_cycles.py'
    spec=importlib.util.spec_from_file_location('extraction_campaign_freeze_test',path)
    campaign=importlib.util.module_from_spec(spec);spec.loader.exec_module(campaign)
    source=tmp_path/'source';source.mkdir();(source/'file.py').write_text('pass')
    for output,corpus in [(source/'out',source/'out/corpus'),(tmp_path/'out',source/'corpus'),(source,source)]:
        monkeypatch.setattr(campaign,'SOURCE',source)
        monkeypatch.setattr(campaign,'OUT',output)
        monkeypatch.setattr(campaign,'CORPUS',corpus)
        with pytest.raises(ValueError,match='outside the live source'):campaign.freeze()
        assert not (source/'out').exists()
        assert not (source/'corpus').exists()


def test_freeze_accepts_owned_destination_outside_source(tmp_path, monkeypatch):
    """
    Copy an external corpus and verify the live bytes remain unchanged.

    Parameters
    ----------
    tmp_path : Path
        Isolated source and external output directory supplied by pytest.
    monkeypatch : pytest.MonkeyPatch
        Temporarily selects the source, external output and frozen corpus.
    """
    path=Path(__file__).resolve().parents[1]/'tools/performance/extraction_cycles.py'
    spec=importlib.util.spec_from_file_location('extraction_campaign_freeze_positive',path)
    campaign=importlib.util.module_from_spec(spec);spec.loader.exec_module(campaign)
    source=tmp_path/'source';source.mkdir();(source/'file.py').write_text('pass')
    output=tmp_path/'out';output.mkdir();corpus=output/'corpus'
    monkeypatch.setattr(campaign,'SOURCE',source)
    monkeypatch.setattr(campaign,'OUT',output)
    monkeypatch.setattr(campaign,'CORPUS',corpus)
    campaign.freeze()
    assert (corpus/'file.py').read_bytes()==(source/'file.py').read_bytes()==b'pass'
