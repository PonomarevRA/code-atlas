"""Architecture deployment discovery retains uncertainty, provenance and privacy."""
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from atlas.deployment_index import deployment_index
from atlas.deployment_sources import discover
from atlas.system_architecture import build_system_architecture


def test_broker_aliases_are_profile_local_and_ignore_protocol_settings(tmp_path):
    """Literal aliases bind only their own file; transport parameters are not connections."""
    for profile, host in [('Development', 'dev.example:9092'), ('Production', 'prod.example:9092')]:
        (tmp_path / f'appsettings.{profile}.json').write_text(json.dumps({'KafkaProducersSettings': {
            'BrokerConnectionSettings': {'Default': {'Servers': host, 'SecurityProtocol': '${PROTOCOL}', 'RetryInterval': '10'}},
            'AssetValueProducerConfiguration': {'Broker': 'Default', 'TopicName': 'assets_value_calculated'}}}))
    facts = deployment_index(tmp_path, 'alias-profiles')['facts']
    aliases = [fact for fact in facts if fact['configurationKey'].endswith('.Broker')]
    assert len(aliases) == 2
    assert {fact['host'] for fact in aliases} == {'dev.example:9092', 'prod.example:9092'}
    assert all(fact['configurationBindingKnown'] and not fact['runtimeSelectionKnown'] for fact in aliases)
    assert all(fact['configurationReference']['key'].endswith('Default.Servers') for fact in aliases)
    assert all('SecurityProtocol' not in fact['configurationKey'] and 'RetryInterval' not in fact['configurationKey'] for fact in facts)


def test_ambiguous_or_symbolic_broker_alias_stays_unbound(tmp_path):
    """Neither multiple destinations nor a symbolic target can choose a deployed broker."""
    for profile, settings in [('Ambiguous', {'Servers': 'one.example', 'Host': 'two.example'}),
                              ('Symbolic', {'Servers': '${KAFKA_SERVERS}'})]:
        (tmp_path / f'appsettings.{profile}.json').write_text(json.dumps({'Kafka': {
            'BrokerConnectionSettings': {'Default': settings}, 'Producer': {'Broker': 'Default'}}}))
    aliases = [fact for fact in deployment_index(tmp_path, 'alias-unknown')['facts'] if fact['configurationKey'].endswith('.Broker')]
    assert len(aliases) == 2
    assert all(fact['host'] is None and not fact['configurationBindingKnown'] for fact in aliases)
    assert all(fact['configurationReference']['name'] == 'Default' for fact in aliases)


def test_generated_test_result_configs_are_not_deployment_sources(tmp_path):
    """Published test copies do not produce a second imaginary deployment environment."""
    for directory in ['TestResults/publish', 'test-results/publish']:
        folder = tmp_path / directory
        folder.mkdir(parents=True)
        (folder / 'appsettings.json').write_text('{"Kafka":{"Servers":"generated.example:9092"}}')
    (tmp_path / 'appsettings.json').write_text('{"Kafka":{"Servers":"source.example:9092"}}')
    result = deployment_index(tmp_path, 'generated')
    assert {fact['host'] for fact in result['facts']} == {'source.example:9092'}
    assert result['coverage']['candidateFiles'] == 1


def test_route_rewrites_are_not_external_endpoints_and_redis_hosts_survive(tmp_path):
    """Relative route paths cannot create HTTP systems; explicit Redis host lists stay visible."""
    (tmp_path / 'values.yaml').write_text('''virtualservice:
  http:
    rewrite:
      uri: /api
    service:
      url: https://remote.example/api
RedisSettings:
  HostsAndPorts: [redis-a.example:6379, redis-b.example:6379]
''')
    facts = deployment_index(tmp_path, 'rewrite')['facts']
    assert {fact['host'] for fact in facts if fact['kind'] == 'http'} == {'remote.example'}
    assert not any('.rewrite.' in fact['configurationKey'] for fact in facts)
    assert any(fact['kind'] == 'database' and fact['host'] == 'redis-a.example:6379, redis-b.example:6379' for fact in facts)


def test_jsonc_architecture_keeps_dependencies(tmp_path):
    """Comments/trailing commas cannot erase valid appsettings dependencies."""
    (tmp_path / 'App.csproj').write_text('<Project/>')
    (tmp_path / 'appsettings.json').write_text('''// comment
{"ConnectionStrings":{"Main":"Host=db.example;Password=DO_NOT_PUBLISH",},
"Kafka":{"BootstrapServers":"broker.example:9092",},}''')
    graph = {'nodes': [{'id': 'p', 'file': 'App.csproj'}], 'edges': []}
    view = build_system_architecture(tmp_path, graph, 's')
    assert view['coverage']['parseErrors'] == 0
    assert {'database', 'kafka'} <= {node['kind'] for node in view['nodes']}
    assert 'DO_NOT_PUBLISH' not in json.dumps(view)


def test_helm_profiles_and_environment_provenance(tmp_path):
    """Each values file is an alternative; literal env templates retain both source references."""
    chart = tmp_path / 'deploy/chart'
    (chart / 'templates').mkdir(parents=True)
    (chart / 'Chart.yaml').write_text('apiVersion: v2\nname: app\nversion: 1.0.0\n')
    (chart / 'values.yaml').write_text('kafka:\n  bootstrapServers: base.example:9092\n')
    (chart / 'values-prod.yaml').write_text('kafka:\n  bootstrapServers: prod.example:9092\n')
    (chart / 'templates/deploy.yaml').write_text('''apiVersion: apps/v1
kind: Deployment
metadata:
  name: app
spec:
  template:
    spec:
      containers:
        - name: app
          env:
            - name: Kafka__BootstrapServers
              value: {{ .Values.kafka.bootstrapServers | quote }}
''')
    result = deployment_index(tmp_path, 's')
    facts = [fact for fact in result['facts'] if fact['file'].endswith('deploy.yaml')]
    assert {fact['host'] for fact in facts} == {'base.example:9092', 'prod.example:9092'}
    assert len(facts) == 2
    assert all(fact['configurationBindingKnown'] and not fact['profileSelectionKnown'] for fact in facts)
    assert all(len(fact['evidence']) == 2 for fact in facts)
    assert len({fact['id'] for fact in facts}) == 2


def test_unknown_template_and_secret_reference_survive(tmp_path):
    """Unknown Helm expressions and Secret refs are visible without reading Secret payloads."""
    (tmp_path / 'helm').mkdir()
    (tmp_path / 'helm/config.yaml').write_text('''kind: Deployment
spec:
  containers:
    - env:
        - name: Kafka__BootstrapServers
          value: {{ include "dynamic.destination" . }}
        - name: ConnectionStrings__Main
          valueFrom:
            secretKeyRef:
              name: db-connection
              key: connection
---
kind: Secret
metadata:
  name: db-connection
stringData:
  connection: Host=hidden.example;Password=HIDDEN_SENTINEL
''')
    result = deployment_index(tmp_path, 's')
    assert result['facts']
    assert all(fact['host'] is None for fact in result['facts'])
    assert any(fact.get('configurationReference', {}).get('kind') == 'secret' for fact in result['facts'])
    assert 'HIDDEN_SENTINEL' not in json.dumps(result) and 'hidden.example' not in json.dumps(result)


def test_bad_yaml_does_not_break_other_configuration(tmp_path):
    """One failed file is reported while other dependencies remain usable."""
    (tmp_path / 'values-bad.yaml').write_text('kafka: [broken')
    (tmp_path / '.env.example').write_text('Kafka__BootstrapServers=ok.example:9092\nTOKEN=PRIVATE_TOKEN\n')
    result = deployment_index(tmp_path, 's')
    assert result['coverage']['parseErrors'] == 1
    assert result['coverage']['complete'] is False
    assert any(fact['host'] == 'ok.example:9092' for fact in result['facts'])
    assert 'PRIVATE_TOKEN' not in json.dumps(result)


def test_discovery_and_cache_invalidate_without_code_nodes(tmp_path):
    """Deployment files need no graph symbols; add/edit/delete invalidates shared results."""
    path = tmp_path / 'values.yaml'
    path.write_text('Kafka:\n  BootstrapServers: first.example:9092\n')
    initial = deployment_index(tmp_path, 's')
    assert initial['facts'][0]['host'] == 'first.example:9092'
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: deployment_index(tmp_path, 's'), range(8)))
    assert all(result is initial for result in results)
    path.write_text('Kafka:\n  BootstrapServers: second.example:9092\n')
    assert deployment_index(tmp_path, 's')['facts'][0]['host'] == 'second.example:9092'
    path.unlink()
    assert deployment_index(tmp_path, 's')['facts'] == []


def test_discovery_rejects_symlinks_and_exposes_limits(tmp_path, monkeypatch):
    """Neither an external symlink nor a discovery cap may imply full coverage."""
    import atlas.deployment_sources as module
    (tmp_path / 'values-link.yaml').symlink_to('/etc/hosts')
    (tmp_path / 'values-a.yaml').write_text('a: b')
    (tmp_path / 'values-b.yaml').write_text('a: b')
    monkeypatch.setattr(module, 'MAX_FILES', 1)
    files, coverage = discover(tmp_path)
    assert len(files) == 1 and 'values-link.yaml' not in files
    assert coverage['discoveryLimited'] and coverage['candidateFiles'] == 2


def test_yaml_alias_and_duplicate_key_are_explicit(tmp_path):
    """Ambiguous values do not silently bind to a last-wins or expanded YAML value."""
    (tmp_path / 'values.yaml').write_text('Kafka:\n  BootstrapServers: a.example\n  BootstrapServers: b.example\n')
    result = deployment_index(tmp_path, 's')
    assert result['coverage']['errors'][0]['code'] == 'AMBIGUOUS_KEY'
    assert not result['facts']


def test_configmap_key_and_env_from_bind_exact_scope(tmp_path):
    """Explicit env references resolve through one ConfigMap with both files as evidence."""
    folder = tmp_path / 'k8s'
    folder.mkdir()
    (folder / 'config.yaml').write_text('''kind: ConfigMap
metadata:
  name: settings
  namespace: one
data:
  Kafka__BootstrapServers: broker.example:9092
''')
    (folder / 'deploy.yaml').write_text('''kind: Deployment
metadata:
  namespace: one
spec:
  containers:
    - envFrom:
        - configMapRef:
            name: settings
      env:
        - name: Kafka__BootstrapServers
          valueFrom:
            configMapKeyRef:
              name: settings
              key: Kafka__BootstrapServers
''')
    result = deployment_index(tmp_path, 's')
    facts = [fact for fact in result['facts'] if fact['file'].endswith('deploy.yaml')]
    assert facts and all(fact['host'] == 'broker.example:9092' for fact in facts)
    assert all(fact['configurationBindingKnown'] and len(fact['evidence']) == 2 for fact in facts)
    (folder / 'config.yaml').write_text((folder / 'config.yaml').read_text().replace('namespace: one', 'namespace: two'))
    result = deployment_index(tmp_path, 's')
    facts = [fact for fact in result['facts'] if fact['file'].endswith('deploy.yaml')]
    assert facts and all(fact['host'] is None for fact in facts)


def test_helm_environment_array_and_bounded_alias(tmp_path):
    """Common values environments arrays and YAML aliases preserve typed env key evidence."""
    (tmp_path / 'values-prod.yaml').write_text('''broker: &broker kafka.example:9092
environments:
  - name: Kafka__BootstrapServers
    value: *broker
  - name: RabbitMq__HostNames__0
    value: rabbit.example
''')
    result = deployment_index(tmp_path, 's')
    assert result['coverage']['parseErrors'] == 0
    assert {fact['host'] for fact in result['facts']} == {'kafka.example:9092', 'rabbit.example'}
    assert all(not fact['profileSelectionKnown'] for fact in result['facts'])


def test_template_namespace_tokens_cannot_bind_different_namespaces(tmp_path):
    """Per-file template placeholder numbers never prove equal namespace identities."""
    (tmp_path / 'templates').mkdir()
    (tmp_path / 'Chart.yaml').write_text('name: test\n')
    (tmp_path / 'values.yaml').write_text('configNamespace: red\nworkloadNamespace: blue\n')
    (tmp_path / 'templates/cm.yaml').write_text('''kind: ConfigMap
metadata:
  name: settings
  namespace: {{ .Values.configNamespace }}
data:
  Kafka__BootstrapServers: wrong.example:9092
''')
    (tmp_path / 'templates/deploy.yaml').write_text('''kind: Deployment
metadata:
  namespace: {{ .Values.workloadNamespace }}
spec:
  containers:
    - env:
        - name: Kafka__BootstrapServers
          valueFrom:
            configMapKeyRef:
              name: settings
              key: Kafka__BootstrapServers
''')
    result = deployment_index(tmp_path, 's')
    facts = [fact for fact in result['facts'] if fact['file'].endswith('deploy.yaml')]
    assert facts and all(fact['host'] is None and not fact['configurationBindingKnown'] for fact in facts)
    assert result['coverage']['complete'] is False


def test_malformed_environment_binding_does_not_break_other_files(tmp_path):
    """Invalid valueFrom shapes become file issues instead of escaping as AttributeError."""
    (tmp_path / 'values-bad.yaml').write_text('''environments:
  - name: Kafka__BootstrapServers
    valueFrom: invalid
''')
    (tmp_path / '.env').write_text('Kafka__BootstrapServers=valid.example:9092\n')
    result = deployment_index(tmp_path, 's')
    assert result['coverage']['parseErrors'] == 1
    assert result['coverage']['errors'][0]['code'] == 'PROJECTION_LIMIT'
    assert any(fact['host'] == 'valid.example:9092' for fact in result['facts'])


def test_unavailable_directory_is_visible_incomplete_discovery(tmp_path, monkeypatch):
    """Permission failure cannot certify that no deployment dependencies exist in a folder."""
    import atlas.deployment_sources as module
    (tmp_path / 'helm').mkdir()
    (tmp_path / 'values.yaml').write_text('Kafka:\n  BootstrapServers: good.example:9092\n')
    real_scan = module.os.scandir
    def scan(path):
        """Reject only the selected directory while preserving real discovery elsewhere."""
        if Path(path).name == 'helm':
            raise PermissionError('synthetic access denial')
        return real_scan(path)
    monkeypatch.setattr(module.os, 'scandir', scan)
    result = deployment_index(tmp_path, 's')
    assert result['coverage']['unavailableDirectories'] == 1
    assert result['coverage']['complete'] is False
    assert {'file': 'helm', 'code': 'DIRECTORY_UNAVAILABLE'} in result['coverage']['errors']
    assert any(fact['host'] == 'good.example:9092' for fact in result['facts'])


def test_configmap_embedded_json_and_properties_are_dependencies(tmp_path):
    """Mounted JSON configuration and JVM properties reuse the same safe dependency projection."""
    (tmp_path / 'k8s').mkdir()
    (tmp_path / 'k8s/config.yaml').write_text('''kind: ConfigMap
data:
  appsettings.json: |
    {"ConnectionStrings":{"Main":"Host=db.example;Password=PRIVATE_VALUE"},
     "Kafka":{"BootstrapServers":"broker.example:9092"}}
''')
    (tmp_path / 'application.properties').write_text('spring.datasource.url:jdbc:postgresql://jdbc.example/db?ssl=true\n')
    result = deployment_index(tmp_path, 's')
    assert {'db.example', 'broker.example:9092', 'jdbc.example'} <= {fact['host'] for fact in result['facts']}
    assert 'PRIVATE_VALUE' not in json.dumps(result)


def test_helm_template_references_keep_document_identity_and_line(tmp_path):
    """Keep distinct declarations and exact coordinates even when hosts agree."""
    (tmp_path / 'Chart.yaml').write_text('name: demo\n')
    (tmp_path / 'values.yaml').write_text('broker: same.example:9092\n---\n\nbroker: same.example:9092\n')
    (tmp_path / 'templates').mkdir()
    (tmp_path / 'templates/app.yaml').write_text('Kafka:\n  BootstrapServers: {{ .Values.broker | quote }}\n')
    result = deployment_index(tmp_path, 'variants')
    facts = [fact for fact in result['facts'] if fact['file'] == 'templates/app.yaml']
    assert len({fact['id'] for fact in facts}) == 2
    assert {fact['evidence'][1]['line'] for fact in facts} == {1, 4}
    assert all(fact['evidence'][1]['file'] == 'values.yaml' for fact in facts)
    assert all(fact['configurationBindingKnown'] and not fact['profileSelectionKnown'] for fact in facts)


def test_values_do_not_reclassify_secret_payload_as_a_public_host(tmp_path):
    """A template must not turn a Secret or a credential key into an endpoint."""
    (tmp_path / 'Chart.yaml').write_text('name: demo\n')
    (tmp_path / 'values.yaml').write_text('kind: Secret\nstringData:\n  broker: hidden.example:9092\n')
    (tmp_path / 'values-dev.yaml').write_text('password: sensitive.example:9092\n')
    (tmp_path / 'templates').mkdir()
    (tmp_path / 'templates/app.yaml').write_text(
        'Kafka:\n  BootstrapServers: {{ .Values.stringData.broker | quote }}\n'
        '  Servers: {{ .Values.password | quote }}\n')
    result = deployment_index(tmp_path, 'opaque')
    assert result['facts']
    assert all(not fact['configurationBindingKnown'] for fact in result['facts'])
    assert 'hidden.example' not in json.dumps(result)
    assert 'sensitive.example' not in json.dumps(result)


def test_env_reference_cannot_forge_configmap_evidence(tmp_path):
    """Only captured ConfigMaps may provide binding evidence."""
    (tmp_path / 'application.yaml').write_text("""
env:
  - name: Kafka__BootstrapServers
    valueFrom:
      secretKeyRef: {name: broker, key: host}
      resolvedConfigMap:
        kind: configmap
        resolved: true
        evidence: [{file: fabricated.yaml, line: 42}]
""")
    result = deployment_index(tmp_path, 'env-origin')
    fact = next(item for item in result['facts'] if item['kind'] == 'kafka')
    assert fact['configurationReference']['kind'] == 'secret'
    assert not fact['configurationBindingKnown']
    assert 'fabricated.yaml' not in json.dumps(result)


def test_mixed_helm_values_preserve_document_number_and_chart_scope(tmp_path):
    """Filter Secret documents without shifting coordinates or crossing into a nested chart."""
    (tmp_path / 'Chart.yaml').write_text('name: demo\n')
    (tmp_path / 'values.yaml').write_text(
        'kind: Secret\nbroker: secret.example:9092\n---\nbroker: public.example:9092\n')
    (tmp_path / 'charts/child').mkdir(parents=True)
    (tmp_path / 'charts/child/Chart.yaml').write_text('name: child\n')
    (tmp_path / 'charts/child/values.yaml').write_text('broker: child.example:9092\n')
    (tmp_path / 'templates').mkdir()
    (tmp_path / 'templates/app.yaml').write_text(
        'env:\n  - name: Kafka__BootstrapServers\n    value: {{ .Values.broker | quote }}\n')
    result = deployment_index(tmp_path, 'scope')
    facts = [fact for fact in result['facts'] if fact['file'] == 'templates/app.yaml']
    assert [fact['host'] for fact in facts] == ['public.example:9092']
    assert facts[0]['evidence'][1]['line'] == 4
    assert facts[0]['deploymentContext'] == 'values.yaml.document-2'
    assert 'secret.example' not in json.dumps(result)
