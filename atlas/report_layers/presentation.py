"""Public report envelopes for the map and MCP. Keep opaque identifiers usable."""

from hashlib import sha256
import re

from ..mcp_response_budget import json_bytes


# A filename may contain spaces. Hide the remainder up to a quote or line break
# rather than publishing part of a local build directory.
_ABSOLUTE = re.compile(r'(?<![\w/.)\]}-])(?:file:/+|[A-Za-z]:[/\\]|\\\\|(?<!:)//|/(?![/\s]))[^\r\n"<>]*', re.I)
_OPAQUE = 'atlas:external:'
_NAVIGATION = {
    'envelope': {'anchorId'},
    'items': {'file'},
    'item': {'file'},
    'steps': {'file', 'nodeId', 'parentId'},
    'links': {'file'},
    'locations': {'file'},
    'relatedLocations': {'file'},
}


def graph_key(value):
    """Use the same handle for the node, lookup index and both edge endpoints."""
    if value.startswith(_OPAQUE) or _ABSOLUTE.search(value):
        return _OPAQUE + sha256(value.encode()).hexdigest()
    return value


def _redact(value, section='envelope'):
    """Mask paths in all producer fields including nested metadata and dictionary keys."""
    if isinstance(value, str):
        return _ABSOLUTE.sub('[path]', value)
    if isinstance(value, dict):
        # Only normalized location fields and host-owned identities are navigable.
        # A fingerprint key such as "file" is still untrusted producer text.
        navigation = _NAVIGATION.get(section, ())
        output = {}
        for key, child in value.items():
            if key in navigation and isinstance(child, str) and not _ABSOLUTE.match(child):
                output[key] = child
            else:
                output[graph_key(key)] = _redact(child, key)
        return output
    if isinstance(value, list):
        return [_redact(child, section) for child in value]
    return value


def _trim_fields(result):
    """Avoid traversing an oversized metadata subtree during path masking."""
    item = result['item']
    if len(item.get('message', '')) > 2048:
        item['message'] = item['message'][:2048] + '…'
        result['truncated'] = True
    for key in ('fingerprints', 'partialFingerprints', 'locations', 'suppressions',
                'relatedLocations', 'codeFlows', 'helpUri', 'revision', 'symbolId', 'origin'):
        if key in item and json_bytes(item[key]) > 8000:
            del item[key]
            result.setdefault('omitted', []).append(key)
            result['truncated'] = True


def _trim_detail(result):
    """Retain complete records up to the budget, omitting metadata before paths."""
    if json_bytes(result) <= 64_000:
        return
    item = result['item']
    result['truncated'] = True
    for owner, key in [(item, 'fingerprints'), (item, 'partialFingerprints'), (item, 'locations'),
                       (result, 'producer'), (item, 'relatedLocations'), (item, 'codeFlows'),
                       (result, 'valueTrace')]:
        if owner.pop(key, None) is not None:
            result.setdefault('omitted', []).append(key)
            if json_bytes(result) <= 64_000:
                return
    for key in ('links', 'steps'):
        while result[key]:
            result[key].pop()
            if key == 'links':
                result['linksTruncated'] = True
            if json_bytes(result) <= 64_000:
                return


def public_report(result, offset=0):
    """Bound catalog pages and explanations after adding host metadata."""
    if result.get('kind') == 'git-cochange':
        return result
    if 'item' in result:
        _trim_fields(result)
    # Replacing short local paths can increase the UTF-8 size of the response.
    result = _redact(result)
    if 'item' in result:
        _trim_detail(result)
    elif 'items' in result:
        rows = result['items']
        while len(rows) > 1 and json_bytes(result) > 64_000:
            rows.pop()
            result['nextOffset'] = offset + len(rows)
    return result
