"""Exact, profile-local configuration references; Secret values are never resolved."""
from pathlib import PurePosixPath
from .infrastructure.configuration import safe_name


def broker_alias_index(scalars):
    """Index explicit BrokerConnectionSettings aliases within one document/profile."""
    result = {}
    for path, value in scalars:
        for index, part in enumerate(path[:-2]):
            if part.lower() != 'brokerconnectionsettings':
                continue
            if len(path) != index + 3 or path[-1].lower() not in {'servers', 'host', 'hostname', 'bootstrapservers', 'bootstrap-servers'}:
                continue
            result.setdefault((path[:index], path[index + 1]), []).append((path, value))
    return result


def resolve_broker_alias(path, value, aliases, source, coordinates, document_index):
    """Resolve a literal Broker alias only in the nearest exact configuration scope.

    Multiple destinations remain unresolved. The index never combines files or
    environment variants, and the returned proof contains no raw setting value.
    """
    if not path or path[-1].lower() not in {'broker', 'brokername'} or not safe_name(value):
        return value, None
    reference = {'kind': 'configuration-key', 'name': value, 'key': '.'.join(path), 'resolved': False}
    for size in range(len(path) - 1, -1, -1):
        candidates = aliases.get((path[:size], value))
        if not candidates:
            continue
        if len(candidates) != 1:
            return None, reference
        target, destination = candidates[0]
        resolved = isinstance(destination, str) and not any(token in destination for token in ('${', '{{', 'ATLAS_TEMPLATE_'))
        reference.update(key='.'.join(target), resolved=resolved, evidence=[{
            'file': source['file'], 'line': coordinates.get((document_index, target), 1),
            'sourceHash': source['sourceByteHash']}])
        return destination if resolved else None, reference
    return None, reference


def _namespace(document: dict):
    """Distinguish absent namespace from an unresolved Helm symbol; never bind the latter."""
    metadata = document.get('metadata', {})
    if not isinstance(metadata, dict) or 'namespace' not in metadata:
        return None
    namespace = safe_name(metadata['namespace'])
    if not namespace or 'ATLAS_TEMPLATE_' in namespace:
        return False
    return namespace


def chart_scope(filename: str, charts: set[str]) -> str:
    """Select the nearest chart or deployment directory, without matching display names."""
    for parent in PurePosixPath(filename).parents:
        if str(parent / 'Chart.yaml') in charts:
            return str(parent)
    return str(PurePosixPath(filename).parent)


def configmaps(records: dict, charts: set[str]) -> dict:
    """Index only literal ConfigMap names in an exact source namespace/chart scope."""
    result = {}
    for filename, record in records.items():
        for index, document in enumerate(record['documents']):
            if document.get('kind') != 'ConfigMap':
                continue
            metadata = document.get('metadata', {})
            if not isinstance(metadata, dict):
                continue
            name, namespace = safe_name(metadata.get('name')), _namespace(document)
            if namespace is False or not name or 'ATLAS_TEMPLATE_' in name:
                continue
            key = (chart_scope(filename, charts), namespace, name)
            result.setdefault(key, []).append((record, index, document.get('data', {})))
    return result


def resolve_configmap(reference: dict, document: dict, source: dict, bindings: dict, charts: set[str]):
    """Resolve one literal key only if exactly one same-scope ConfigMap declares it.

    Multiple definitions remain alternatives; matching a name in another chart or
    namespace never proves a binding. Returns a raw local value and safe provenance.
    """
    name, key = safe_name(reference.get('name')), safe_name(reference.get('key'))
    public = {'kind': 'configmap', 'name': name, 'key': key, 'resolved': False}
    namespace = _namespace(document)
    if namespace is False or not name or 'ATLAS_TEMPLATE_' in name:
        return None, public
    records = bindings.get((chart_scope(source['file'], charts), namespace, name), [])
    if len(records) != 1 or not key:
        return None, public
    record, index, data = records[0]
    value = data.get(key) if isinstance(data, dict) else None
    if not isinstance(value, str):
        return None, public
    public.update(resolved=True, evidence=[{'file': record['source']['file'],
        'line': record['lines'].get((index, ('data', key)), 1),
        'sourceHash': record['source']['sourceByteHash']}])
    return value, public


def env_from(document: dict, source: dict, bindings: dict, charts: set[str]):
    """Expose literal keys from a unique envFrom ConfigMap; secret envFrom stays opaque."""
    pending = [((), document)]
    while pending:
        path, current = pending.pop()
        if isinstance(current, dict):
            for key, value in current.items():
                if key == 'envFrom' and isinstance(value, list):
                    for index, item in enumerate(value):
                        if not isinstance(item, dict) or not isinstance(item.get('configMapRef'), dict):
                            continue
                        reference = item['configMapRef']
                        namespace = _namespace(document)
                        name = safe_name(reference.get('name'))
                        if namespace is False or not name or 'ATLAS_TEMPLATE_' in name:
                            continue
                        records = bindings.get((chart_scope(source['file'], charts), namespace, name), [])
                        if len(records) != 1:
                            continue
                        data = records[0][2]
                        if isinstance(data, dict):
                            for env_key in data:
                                value, proof = resolve_configmap({'name': name, 'key': env_key}, document, source, bindings, charts)
                                prefix = item.get('prefix', '')
                                if isinstance(prefix, str) and value is not None:
                                    yield prefix + env_key, value, path + (key, str(index)), proof
                if isinstance(value, (dict, list)):
                    pending.append((path + (str(key),), value))
        elif isinstance(current, list):
            for index, value in enumerate(current):
                if isinstance(value, (dict, list)):
                    pending.append((path + (str(index),), value))
