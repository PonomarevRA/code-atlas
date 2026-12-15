"""Safe dependency facts from deployment scalars, environment bindings and Helm values."""
from hashlib import sha256
import json
from pathlib import PurePosixPath
import re

from .deployment_sources import yaml_documents
from .deployment_bindings import resolve_configmap, env_from, broker_alias_index, resolve_broker_alias
from .infrastructure.configuration import safe_name
from .system_configuration import _database, _hosts, _key_lines, json_configuration, safe_host

SENSITIVE = re.compile(r'password|passwd|secret|credential|token|private.?key|username|sasl', re.I)
TEMPLATE = re.compile(r'ATLAS_TEMPLATE_\d+|\$\{|{{')


def dependency_kind(path: tuple, value=None) -> str | None:
    """Recognize a typed configuration key, never a service inferred from a package name."""
    name = '.'.join(path).lower()
    if SENSITIVE.search(name):
        return None
    if 'kafka' in name or 'bootstrapservers' in name or 'bootstrap-servers' in name:
        return 'kafka'
    if 'rabbit' in name or 'amqp' in name:
        return 'rabbit'
    if any(key in name for key in ('connectionstrings', 'connectionstring', 'connection-string', 'dbsettings',
                                  'datasource', 'postgres', 'mongodb', 'redis', 'database', 'jdbc')):
        return 'database'
    if isinstance(value, str) and re.match(r'https?://', value, re.I):
        if re.search(r'url|uri|endpoint|address', name):
            return 'http'
    if re.search(r'(?:http|api|client|service).*(?:url|uri|endpoint|baseaddress)$', name):
        return 'http'
    return None


def _key_parts(key: str) -> tuple:
    """Normalize explicit framework/environment separators without interpreting shell code."""
    return tuple(part for part in re.split(r'__|[.:]', str(key)) if part)


def _scalars(value, prefix=()):
    """Iterate bounded decoded mappings; sensitive branches never become public facts."""
    pending = [(prefix, value)]
    visited = 0
    while pending:
        visited += 1
        if visited > 40000:
            raise ValueError('Deployment scalar traversal budget exceeded')
        path, item = pending.pop()
        if len(path) > 40 or any(SENSITIVE.search(str(part)) for part in path):
            continue
        if isinstance(item, dict):
            for key, child in reversed(list(item.items())):
                pending.append((path + _key_parts(key), child))
        elif isinstance(item, list):
            if all(isinstance(child, str) for child in item):
                yield path, ','.join(item)
            else:
                for index, child in reversed(list(enumerate(item))):
                    pending.append((path + (str(index),), child))
        elif isinstance(item, str):
            yield path, item


def _fact(source: dict, path: tuple, value, line: int, *, context='', references=None, binding=None):
    """Whitelist logical names/hosts; credentials, source text and URL paths never escape."""
    kind = dependency_kind(path, value)
    if not kind or not path:
        return None
    key = '.'.join(path)
    field = next((part for part in reversed(path) if not part.isdigit()), path[-1])
    leaf = re.sub(r'[^a-z]', '', field.lower())
    destination_key = leaf.endswith(('connectionstring', 'bootstrapservers', 'brokers', 'broker', 'brokername',
                                     'servers', 'server', 'host', 'hostname', 'hostnames', 'hostsandports', 'address', 'uri', 'url'))
    if kind == 'database' and any(str(part).lower() == 'connectionstrings' for part in path[:-1]):
        destination_key = True
    resource = 'connection'
    host, scheme, name = None, None, None
    reference = binding or ((references or {}).get(value) if isinstance(value, str) else None)
    unresolved = not isinstance(value, str) or bool(TEMPLATE.search(value))
    if any(leaf.endswith(suffix) for suffix in ('topic', 'topicname', 'queue', 'queuename', 'exchange', 'exchangename')):
        resource = 'topic' if 'topic' in leaf else 'queue' if 'queue' in leaf else 'exchange'
        name = None if unresolved else safe_name(value)
    elif kind == 'http':
        resource = 'endpoint'
        if isinstance(value, str) and not unresolved:
            if value.lower().startswith('https://'):
                scheme = 'https'
            elif value.lower().startswith('http://'):
                scheme = 'http'
        host = None if unresolved else safe_host(value)
        if not unresolved and not host:
            return None  # A rewrite path such as /api is not an external endpoint.
        name = host
    elif not unresolved:
        if kind == 'database':
            engine, host = _database(value.removeprefix('jdbc:'))
            if not host and leaf in {'host', 'hostname', 'hostsandports', 'server', 'address'}:
                host = ', '.join(_hosts(value)) or None
        elif destination_key:
            hosts = _hosts(value)
            host = ', '.join(hosts) or None
        # Unrelated settings such as consumer group or retry interval are not dependencies.
        if not host and not destination_key:
            return None
        name = host
    elif not destination_key:
        return None
    alias = safe_name(key) or kind
    public_name = name or alias
    profile = source['file']
    identity = json.dumps([profile, context, key, resource, public_name, line], ensure_ascii=False)
    evidence = [{'file': profile, 'line': line, 'sourceHash': source['sourceByteHash']}]
    if reference:
        evidence.extend(reference.get('evidence', []))
    fact = {'id': 'deployment:' + sha256(identity.encode()).hexdigest()[:24],
            'kind': kind, 'resourceKind': resource, 'operation': 'configured',
            'name': name, 'host': host, 'scheme': scheme,
            'file': profile, 'line': line, 'sourceHash': source['sourceByteHash'],
            'configurationKey': alias, 'configVariant': profile, 'deploymentContext': safe_name(context),
            'status': 'configured' if name else 'unknown', 'basis': 'deployment-configuration',
            'provider': 'deployment-v1', 'runtimeSelectionKnown': False,
            'profileSelectionKnown': False, 'configurationBindingKnown': bool(reference and reference.get('resolved')),
            'configurationCandidates': [], 'evidence': evidence[:12]}
    if reference:
        fact['configurationReference'] = {key: reference[key] for key in ('kind', 'name', 'key', 'resolved') if key in reference}
    return fact


def _environment(document: dict):
    """Find explicit container environments and references without guessing workload ownership."""
    pending = [((), document)]
    while pending:
        path, current = pending.pop()
        if isinstance(current, dict):
            for key, item in current.items():
                child = path + (str(key),)
                if key in {'env', 'environment', 'environments'}:
                    entries = item.items() if isinstance(item, dict) else enumerate(item) if isinstance(item, list) else []
                    for entry_key, entry in entries:
                        origin = child + (str(entry_key),)
                        if isinstance(item, dict):
                            yield str(entry_key), entry, origin, None
                        elif isinstance(entry, str):
                            name, separator, value = entry.partition('=')
                            yield name, value if separator else None, origin, None
                        elif isinstance(entry, dict) and isinstance(entry.get('name'), str):
                            reference = entry.get('valueFrom', {})
                            if not isinstance(reference, dict):
                                raise ValueError('Environment valueFrom must be a mapping')
                            yield entry['name'], entry.get('value'), origin, reference
                if isinstance(item, (dict, list)):
                    pending.append((child, item))
        elif isinstance(current, list):
            for index, item in enumerate(current):
                if isinstance(item, (dict, list)):
                    pending.append((path + (str(index),), item))


def source_documents(source: dict):
    """Use shared JSONC and document providers; env/properties values are never evaluated."""
    filename = PurePosixPath(source['file'])
    if filename.suffix.lower() == '.json':
        document, cleaned = json_configuration(source['text'])
        return [document], {(0, path): line for path, line in _key_lines(cleaned).items()}, []
    if filename.suffix.lower() in {'.yaml', '.yml', '.tpl'}:
        documents, coordinates, references = yaml_documents(source)
        for index, document in enumerate(documents):
            if document.get('kind') == 'Secret':
                continue
            pending = [((), document)]
            while pending:
                path, mapping = pending.pop()
                for key, value in list(mapping.items()):
                    child = path + (str(key),)
                    if SENSITIVE.search(str(key)):
                        continue
                    if isinstance(value, dict):
                        pending.append((child, value))
                    elif isinstance(value, str) and value.lstrip().startswith('{') and (str(key).endswith('.json') or str(key).lower() in {'appsettings', 'config', 'configuration', 'env'}):
                        embedded, _ = json_configuration(value)
                        mapping[key] = embedded
                        origin = coordinates.get((index, child), 1)
                        for embedded_path, _ in _scalars(embedded):
                            # Point at the actual scalar declaration rather than
                            # inventing line offsets for escaped/folded YAML text.
                            coordinates[(index, child + embedded_path)] = origin
        return documents, coordinates, references
    document, lines = {}, {}
    for number, line in enumerate(source['text'].splitlines(), 1):
        text = line.strip()
        if not text or text.startswith(('#', '!')):
            continue
        key, separator, value = text.removeprefix('export ').partition('=')
        if filename.suffix.lower() == '.properties':
            property_match = re.match(r'^([^\s:=]+)\s*([:=])\s*(.*)$', text)
            if property_match:
                key, separator, value = property_match.groups()
        if not separator or not re.fullmatch(r'[\w.:-]{1,200}', key.strip()):
            continue
        document[key.strip()] = value.strip().strip('"\'')
        lines[(0, (key.strip(),))] = number
    return [document], lines, []


def _lookup(document: dict, path: list):
    """Return a public string for a literal path in one values document, otherwise None."""
    value = document
    for key in path:
        if SENSITIVE.search(key) or not isinstance(value, dict) or key not in value:
            return None
        value = value[key]
    return value if isinstance(value, str) else None


def _helm_bindings(source, templates, variant):
    """Return token values, source references and a profile ID for one candidate document.

    Keep the original file path in evidence. A document suffix distinguishes
    profiles sharing a file even if their concrete destinations are identical.
    """
    context = variant['source']['file'] if variant else ''
    if variant and variant['multiple']:
        context += f".document-{variant['index'] + 1}"
    resolved, references = {}, {}
    for template in templates:
        path = template['valuePath']
        value = _lookup(variant['document'], path) if variant and template['resolvable'] else None
        token = template['token']
        resolved[token] = value if value is not None else token
        evidence = []
        if value is not None:
            evidence.append({'file': variant['source']['file'],
                             'line': variant['lines'].get((variant['index'], tuple(path)), 1),
                             'sourceHash': variant['source']['sourceByteHash']})
        references[token] = {'kind': 'helm-values', 'key': '.'.join(path),
                             'name': variant['source']['file'] if variant else source['file'],
                             'resolved': value is not None, 'evidence': evidence}
    return resolved, references, context


def _environment_bindings(document, source, bindings, charts):
    """Yield names, values, locations and independently verified configuration references.

    Only captured ConfigMaps supply values. A Secret reference stays opaque,
    even if a manifest also claims a resolved value for the same variable.
    """
    for name, value, origin, value_from in _environment(document):
        proof = None
        if value_from:
            secret = value_from.get('secretKeyRef')
            config = value_from.get('configMapKeyRef')
            if isinstance(secret, dict):
                value = None
                proof = {'kind': 'secret', 'name': safe_name(secret.get('name')),
                         'key': safe_name(secret.get('key')), 'resolved': False}
            elif isinstance(config, dict):
                value, proof = resolve_configmap(config, document, source, bindings, charts)
        yield name, value, origin, proof
    if bindings:
        yield from env_from(document, source, bindings, charts)


def configuration_facts(source: dict, documents: list, coordinates: dict,
                        templates: list, values: list[dict], *, bindings=None, charts=None) -> list[dict]:
    """Return static dependency facts from parsed documents, source coordinates and optional chart bindings.

    Values are alternative profiles. A template is resolved only from one captured
    values document at a time; no active environment or override order is invented.
    Kubernetes Secret contents are skipped, including all metadata except references.
    """
    result = []
    for document_index, document in enumerate(documents):
        if str(document.get('kind', '')).lower() == 'secret':
            continue
        # Reuse the preprocessed document across all candidate values files.
        scalars = list(_scalars(document))
        aliases = broker_alias_index(scalars)
        environments = list(_environment_bindings(document, source, bindings or {}, charts or set()))
        variants = values if templates and values else [None]
        for variant in variants:
            resolved, references, context = _helm_bindings(source, templates, variant)
            seen = set()
            for path, value in scalars:
                # Env fields need the declared env name, not a path ending in '.value'.
                if any(part in {'env', 'environment', 'environments'} and index + 1 < len(path) and path[index + 1].isdigit()
                       for index, part in enumerate(path)):
                    continue
                actual = resolved.get(value, value)
                line = coordinates.get((document_index, path), 1)
                reference = references.get(value)
                if reference is None:
                    actual, reference = resolve_broker_alias(path, actual, aliases, source, coordinates, document_index)
                fact = _fact(source, path, actual, line, context=context,
                             binding=reference)
                if fact:
                    result.append(fact)
                    seen.add(fact['id'])
            for name, value, origin, proof in environments:
                path = _key_parts(name)
                line = coordinates.get((document_index, origin + ('name',)),
                                       coordinates.get((document_index, origin), 1))
                actual, reference = value, proof
                if reference is None and isinstance(value, str):
                    actual = resolved.get(value, value)
                    reference = references.get(value)
                fact = _fact(source, path, actual, line, context=context, binding=reference)
                if fact and fact['id'] not in seen:
                    result.append(fact)
                    seen.add(fact['id'])
    return result
