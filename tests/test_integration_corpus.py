"""Collector contracts: source identity, limits, cleaning, isolation and restart."""
import json
from pathlib import Path
import pytest
from tools.integration_pilot.sources import Limits, SourceError, safe_path, validate_source
from tools.integration_pilot.cleaning import clean_text, candidate_text, weak_labels
from tools.integration_pilot.ingest import collect, family_split


def source(paths=None):
    """Return a fictional source for isolated transport-free contract tests."""
    return {'repo':'test/public','commit':'a'*40,'license':'MIT','license_path':'LICENSE','family':'test/public','paths':paths or ['app.py']}


def reader(s, path, limits, local=None):
    """Simulate one license and a real operation without invoking the network."""
    if path == 'LICENSE':
        return b'Permission is hereby granted'
    if path == 'bad.py':
        raise OSError('fixture-unavailable')
    return b'import redis\nclient = redis.Redis()\nclient.get("item")\n'


@pytest.mark.parametrize('path',['../x.py','/tmp/x.py','x/../y.py','a\\b.py','file.py?raw=1','x:y','./x.py'])
def test_unsafe_paths_rejected(path):
    with pytest.raises(SourceError): safe_path(path)


def test_mutable_ref_and_unknown_license_rejected():
    s=source();s['commit']='main'
    with pytest.raises(SourceError): validate_source(s)
    s=source();s['license']='unknown'
    with pytest.raises(SourceError): validate_source(s)


def test_cleaning_preserves_identifiers_and_removes_credentials():
    text='import redis\nAPI_KEY="secret-value"\nurl="redis://user:pass@localhost"\nmail="person@example.com"'
    cleaned,stats=clean_text(text)
    assert 'import redis' in cleaned
    for secret in ('secret-value','user:pass','person@example.com'):assert secret not in cleaned
    assert stats=={'secret_assignments':1,'uri_credentials':1,'emails':1,'private_keys':0}


def test_bounded_context_keeps_late_operation():
    text='import redis\n'+'# no operation\n'*3000+'client.basic_consume(callback)\n'
    snippet,truncated=candidate_text(text)
    assert truncated and len(snippet)<=16000 and 'basic_consume' in snippet
    assert 'message_consumer' in weak_labels(snippet)


def test_collect_isolates_errors_and_resume_reads_no_source(tmp_path):
    m={'sources':[source(['app.py','bad.py','copy.py'])]}
    result=collect(m,tmp_path,reader=reader)
    assert result['rows']==1 and result['duplicates']==1
    assert result['issues'][0]['status']=='unavailable-not-negative'
    assert result['raw_staging_files']==0
    rows=[json.loads(line) for line in (tmp_path/'corpus.jsonl').read_text().splitlines()]
    assert len(rows)==1 and rows[0]['label_source'].startswith('weak')
    assert rows[0]['split']==family_split('test/public')
    def no_reads(*args):raise AssertionError('resume must not refetch committed inputs')
    assert collect(m,tmp_path,reader=no_reads)['rows']==1
    assert not list(tmp_path.glob('tmp*'))
    assert len((tmp_path/'sample-000000.jsonl').read_text().splitlines())==1


def test_license_failure_is_not_training_negative(tmp_path):
    def wrong_license(*args):return b'No grant present'
    result=collect({'sources':[source()]},tmp_path,reader=wrong_license)
    assert result['rows']==0 and result['issues'][0]['reason']=='license-evidence-mismatch'


def test_limits_reject_without_fetch(tmp_path):
    calls=[]
    def never(*args):calls.append(args);return b''
    result=collect({'sources':[source()]},tmp_path,limits=Limits(file_bytes=100,total_bytes=50),reader=never)
    assert not calls and result['issues'][0]['reason']=='aggregate-byte-limit'
    with pytest.raises(SourceError):Limits(file_bytes=-1)


def test_checkpoint_cannot_escape_output(tmp_path):
    collect({'sources':[source()]},tmp_path,reader=reader)
    cp=tmp_path/'checkpoint.json';state=json.loads(cp.read_text());state['shards'][0]['name']='../../source.py';cp.write_text(json.dumps(state))
    with pytest.raises(SourceError,match='unsafe-checkpoint-shard'):collect({'sources':[source()]},tmp_path,reader=reader)


def test_escaped_and_unquoted_secrets_are_redacted():
    text = 'API_KEY=topsecret\npassword="abc\\\"sensitive"\n-----BEGIN ' + 'PRIVATE KEY-----\nprivatebytes\n-----END PRIVATE KEY-----'
    cleaned, stats = clean_text(text)
    assert 'topsecret' not in cleaned and 'sensitive' not in cleaned and 'privatebytes' not in cleaned
    assert stats['secret_assignments'] == 2 and stats['private_keys'] == 1


def test_failed_downloads_consume_a_bounded_reservation(tmp_path):
    calls=[]
    def failed(*args):calls.append(args);raise OSError('unavailable')
    result=collect({'sources':[source(['one.py','two.py','three.py'])]},tmp_path,limits=Limits(file_bytes=100,total_bytes=150),reader=failed)
    assert len(calls)==1 and result['reserved_bytes']==100
    assert len(result['issues'])==3


@pytest.mark.parametrize('name', ['SECRET', 'API_KEY', 'password'])
@pytest.mark.parametrize('key_type', ['', 'RSA ', 'ENCRYPTED '])
def test_multiline_private_key_inside_secret_assignment_is_removed(name, key_type):
    """Assignment cleanup must never destroy key framing before payload removal."""
    payload = 'SYNTHETIC_PRIVATE_KEY_BYTES'
    text = f'{name}="-----BEGIN {key_type}PRIVATE KEY-----\n{payload}\n-----END {key_type}PRIVATE KEY-----"\nimport redis'
    cleaned, stats = clean_text(text)
    assert payload not in cleaned and 'PRIVATE KEY-----' not in cleaned
    assert stats['private_keys'] == 1 and 'import redis' in cleaned


def test_unterminated_private_key_removes_rest_of_bounded_input():
    """A truncated key must not retain its payload because the END marker is absent."""
    cleaned, stats = clean_text('SECRET="-----BEGIN ' + 'PRIVATE KEY-----\nSYNTHETIC_PRIVATE_KEY_BYTES')
    assert 'SYNTHETIC_PRIVATE_KEY_BYTES' not in cleaned
    assert stats['private_keys'] == 1
