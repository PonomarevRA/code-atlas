"""Publish and verify two matched, synthetic comprehension fixtures."""

from hashlib import sha256
import json
import time
from urllib.error import HTTPError
from urllib.request import Request, ProxyHandler, build_opener


BASELINE = '55b57097da3197f62943a31db143670e9d2c81b4'
VARIANTS = {
    'X': ('Dispatch', 'Inventory', 'orders.ready', 'orders.audit'),
    'Y': ('Billing', 'Pricing', 'invoices.ready', 'invoices.audit'),
}
CATEGORIES = ('call', 'kafka', 'unknown')
OPENER = build_opener(ProxyHandler({}))


def request(port, path, body=None):
    """Call this pilot's loopback Atlas without consulting proxy configuration."""
    data = None if body is None else json.dumps(body).encode('utf-8')
    query = Request(f'http://127.0.0.1:{port}{path}', data=data,
                    headers={'Content-Type': 'application/json'})
    try:
        with OPENER.open(query, timeout=15) as response:
            return json.load(response)
    except HTTPError as error:
        raise RuntimeError(f'Atlas {path} returned {error.code}: {error.read(400).decode()}') from error


def write_source(root, scenario):
    """Create isomorphic project trees that Atlas reads without building or executing them."""
    gateway, service, ready, audit = scenario
    projects = (gateway, service)
    for project in projects:
        directory = root / project
        directory.mkdir(parents=True)
        dependency = f'<ItemGroup><ProjectReference Include="../{service}/{service}.csproj" /></ItemGroup>'
        content = dependency if project == gateway else ''
        (directory / f'{project}.csproj').write_text(
            f'<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net8.0</TargetFramework>'
            f'</PropertyGroup>{content}</Project>\n', encoding='utf-8')
    (root / gateway / 'Entry.cs').write_text(
        f'''using Confluent.Kafka;
using System.Net.Http;
using Pilot.Support;
namespace Pilot.Core;
public class Entry {{
    public int Prepare() {{
        return Check.Run();
    }}
    public void VerifyRemote(HttpClient client) {{
        client.GetAsync("https://{service.lower()}.example.test/check");
    }}
    public void Publish(IProducer<string,string> producer, Message<string,string> message) {{
        producer.ProduceAsync("{ready}", message);
    }}
    public void PublishAudit(IProducer<string,string> producer, Message<string,string> message) {{
        producer.ProduceAsync("{audit}", message);
    }}
}}
''', encoding='utf-8')
    (root / service / 'Check.cs').write_text(
        '''namespace Pilot.Support;
public class Check {
    public static int Run() {
        return 1;
    }
}
''', encoding='utf-8')
    (root / gateway / 'Listener.cs').write_text(
        f'''using Confluent.Kafka;
namespace Pilot.Core;
public class Listener {{
    public void SubscribeReady(IConsumer<string,string> consumer) {{
        consumer.Subscribe("{ready}");
    }}
    public void SubscribeConfigured(IConsumer<string,string> consumer, string configuredTopic) {{
        consumer.Subscribe(configuredTopic);
    }}
}}
''', encoding='utf-8')


def published_graph(port, root):
    """Wait for the real Atlas snapshot and capture its separate indexing duration."""
    started = time.monotonic()
    added = request(port, '/api/projects', {'path': str(root)})
    project = added['project']['id']
    job_path = f"/api/jobs/{added['job']['id']}"
    while time.monotonic() - started < 100:
        job = request(port, job_path)
        if job['status'] == 'failed':
            raise RuntimeError(f"Fixture {root.name} failed to index: {job.get('error')}")
        if job['status'] == 'completed':
            graph = request(port, f'/api/projects/{project}/graph')
            return project, graph, round(time.monotonic() - started, 3)
        time.sleep(.25)
    raise TimeoutError(f'Fixture {root.name} still indexing after 100 seconds')


def raw_declarations(graph, filename):
    """Resolve actual source anchors by lexical labels and exact relative file."""
    nodes = {}
    for node in graph['nodes']:
        if node.get('file') == filename and node['label'].endswith('()'):
            name = node['label'].strip('.()')
            nodes[name] = node
    return nodes


def line_with(root, filename, snippet):
    """Find exactly one author-expected source line independently of Atlas."""
    text = (root / filename).read_text(encoding='utf-8')
    lines = [line for line, value in enumerate(text.splitlines(), 1) if snippet in value]
    if len(lines) != 1:
        raise ValueError(f'Expected one source occurrence in {filename}')
    return lines[0]


def verified_reference(port, project, revision, node, root, filename, snippet):
    """Cross-check published source bytes and the task's independent line marker."""
    raw = (root / filename).read_bytes()
    digest = sha256(raw).hexdigest()
    reference = {'file': filename, 'line': line_with(root, filename, snippet), 'sourceSha256': digest}
    source = request(port, f'/api/projects/{project}/source',
                     {'nodeId': node['id'], 'snapshotId': revision})
    if (source['snapshotId'] != revision or source['file'] != filename
            or source['sourceByteHash'] != digest or source['text'].encode('utf-8') != raw):
        raise RuntimeError(f'Atlas source differs from fixture {filename}')
    return {**reference, 'snapshotId': revision, 'nodeId': node['id']}


def check_cross_file(graph, caller, target, reference):
    """Require the directed call at the independently verified caller location."""
    for edge in graph['edges']:
        if (edge['source'] == caller and edge['target'] == target and edge['relation'] == 'calls'
                and edge.get('source_file') == reference['file']
                and edge.get('source_location') == f"L{reference['line']}"):
            return
    raise RuntimeError('The fixture cross-file call is missing from the published graph')


def reference_edge(architecture, relation, ref):
    """Demand a single canonical architecture edge carrying the proved file/line/hash."""
    matches = []
    for edge in architecture['edges']:
        if edge['relation'] == relation and any(
            proof.get('file') == ref['file'] and proof.get('line') == ref['line']
            and proof.get('sourceHash') == ref['sourceSha256'] for proof in edge['evidence']
        ):
            matches.append(edge)
    if len(matches) != 1:
        raise RuntimeError(f"Expected one {relation} evidence for {ref['file']}:{ref['line']}; got {len(matches)}")
    return matches[0]


def publish_fixture(port, root, fixture):
    """Build the project and verify each scored question and its real snapshot evidence."""
    gateway, service, ready, audit = VARIANTS[fixture]
    write_source(root, VARIANTS[fixture])
    project, graph, preparation_time = published_graph(port, root)
    revision = graph['metadata']['snapshotId']
    entry_file, service_file = f'{gateway}/Entry.cs', f'{service}/Check.cs'
    listener_file = f'{gateway}/Listener.cs'
    entry_nodes = raw_declarations(graph, entry_file)
    service_nodes = raw_declarations(graph, service_file)
    listener_nodes = raw_declarations(graph, listener_file)
    def proof(node, filename, marker):
        """Bind each task line to this project's current snapshot."""
        return verified_reference(port, project, revision, node, root, filename, marker)

    refs = {
        'direct': proof(entry_nodes['Prepare'], entry_file, 'return Check.Run();'),
        'http': proof(entry_nodes['VerifyRemote'], entry_file, 'client.GetAsync('),
        'producer': proof(entry_nodes['Publish'], entry_file, f'ProduceAsync("{ready}"'),
        'consumer': proof(listener_nodes['SubscribeReady'], listener_file, f'Subscribe("{ready}"'),
        'audit': proof(entry_nodes['PublishAudit'], entry_file, f'ProduceAsync("{audit}"'),
        'unknown': proof(listener_nodes['SubscribeConfigured'], listener_file, 'Subscribe(configuredTopic)'),
    }
    check_cross_file(graph, entry_nodes['Prepare']['id'], service_nodes['Run']['id'], refs['direct'])
    visits = [evidence['nodeId'] for evidence in refs.values()]
    architecture = request(port, f'/api/projects/{project}/system-architecture',
                           {'snapshotId': revision, 'visitedNodeIds': visits})
    if architecture['snapshotId'] != revision:
        raise RuntimeError('Architecture and code map use different snapshots')
    http_edge = reference_edge(architecture, 'requests', refs['http'])
    published = reference_edge(architecture, 'publishes', refs['producer'])
    subscribed = reference_edge(architecture, 'consumes', refs['consumer'])
    audit_edge = reference_edge(architecture, 'publishes', refs['audit'])
    nodes = {node['id']: node for node in architecture['nodes']}
    if (published['target'] != subscribed['source'] or published['source'] != subscribed['target']
            or nodes[published['target']]['logicalName'] != ready
            or nodes[audit_edge['target']]['logicalName'] != audit):
        raise RuntimeError('Kafka fixture does not publish/consume the expected directed topics')
    if any(edge['relation'] == 'consumes' and edge['source'] == audit_edge['target']
           for edge in architecture['edges']):
        raise RuntimeError('Partial fixture unexpectedly proves the audit subscriber')
    return {'projectId': project, 'snapshotId': revision, 'preparationSeconds': preparation_time,
            'prompts': task_prompts(gateway, service, ready, audit),
            'answers': task_answers(VARIANTS[fixture], refs, [http_edge, published, subscribed, audit_edge])}


def task_prompts(gateway, service, ready, audit):
    """Write participant-facing questions without the answer coordinates."""
    return {
        'call': f'Где {gateway} напрямую вызывает код проекта {service} из другого файла? '
                f'Укажите строку вызова и направление. Затем найдите на системной карте '
                f'исходящий запрос {gateway} к отдельному HTTP-адресу проверки. '
                'Откройте его исходник и объясните, что эта строка подтверждает.',
        'kafka': f'Кто публикует в {ready} и кто подписывается? '
                 'Откройте свидетельства обеих сторон. Какой порядок обработки подтверждает этот снимок?',
        'unknown': f'Можно ли по этому снимку определить, кто читает {audit}? '
                   'Покажите основание ответа и объясните, каких данных не хватает.',
    }


def task_answers(scenario, refs, edges):
    """Keep exact verified lines and human scoring criteria in the moderator-only rubric."""
    gateway, service, ready, audit = scenario
    return {
        'call': {'references': [refs['direct'], refs['http']], 'edgeIds': [edges[0]['id']],
                 'sourceCheckpoint': refs['http'],
                 'expected': f'{gateway} → {service}, calls (Check.Run). '
                             f'Отдельно {gateway} → {service.lower()}.example.test, requests (GetAsync). '
                             'Два статических факта. Вызов удалённого обработчика не наблюдался.'},
        'kafka': {'references': [refs['producer'], refs['consumer']],
                  'edgeIds': [edges[1]['id'], edges[2]['id']],
                  'sourceCheckpoint': refs['producer'],
                  'expected': f'{gateway}.Entry.Publish → {ready}, publishes. '
                              f'{ready} → {gateway}.Listener.SubscribeReady, consumes. '
                              'Порядок фактической доставки и обработки неизвестен.'},
        'unknown': {'references': [refs['audit'], refs['unknown']], 'edgeIds': [edges[3]['id']],
                    'expected': f'Подтверждена публикация в {audit}. Кто читает — неизвестно. '
                                'Аргумент Subscribe задаётся конфигурацией, трассы исполнения нет.',
                    'noVerifiedSubscriber': True},
    }
