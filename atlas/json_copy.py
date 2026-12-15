"""Owned JSON containers with shared immutable scalar values."""


def copy_json(value):
    """Copy a decoded, acyclic JSON tree while reusing its immutable keys and scalars.

    Each dictionary/list occurrence becomes independent, as with a JSON roundtrip.
    The caller must supply decoded JSON, whose values cannot contain cycles or
    custom objects. No process-global interning pool or retained memo is created.
    """
    if isinstance(value, dict):
        return {key: copy_json(item) for key, item in value.items()}
    if isinstance(value, list):
        return [copy_json(item) for item in value]
    return value
