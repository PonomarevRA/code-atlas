"""Small action contract shared by the desktop viewer and fixed-origin MCP proxy."""

from fastapi.responses import JSONResponse
import sqlite3

from ..checkout_maps.errors import CheckoutMapError
from ..source_viewer import SourceError
from ..store import StoreError

_SCOPE = {'projectId', 'catalogId', 'sessionId'}
_ADDRESS = {'revision', 'symbolId', 'representation'}
_FIELDS = {
    'import': (set(), {'fileName', 'contentBase64', 'pdbBase64', 'path', 'pdbPath', 'runId'}),
    'prepare': ({'revision', 'symbolId'}, set()),
    'job': ({'jobId'}, set()),
    'cancel': ({'jobId'}, set()),
    'list': (set(), set()),
    'search': ({'revision'}, {'symbolId', 'query', 'cursor'}),
    'read': (_ADDRESS, {'cursor'}),
    'compare': ({'left', 'right'}, set()),
    'node': ({'nodeId', 'snapshotId'}, set()),
    'delete': ({'revision'}, set()),
}


def _validate(action, body):
    """Reject mixed origins, surplus fields and empty identifiers without reflecting uploaded bytes."""
    required, optional = _FIELDS[action]
    args = {k: v for k, v in body.items() if v is not None}
    if not required <= args.keys() or args.keys() - required - optional - _SCOPE:
        raise ValueError('Invalid fields')
    for key, value in args.items():
        if key in ('left', 'right'):
            if not isinstance(value, dict) or value.keys() != _ADDRESS:
                raise ValueError('Missing address')
            _validate('read', value)
            continue
        limit = 23 << 20 if key.endswith('Base64') else 1024
        if not isinstance(value, str) or len(value) > limit or '\x00' in value or (not value and key != 'query'):
            raise ValueError('Invalid argument')
    if action == 'import':
        fields = args.keys() - _SCOPE - {'runId'}
        if 'path' in fields:
            if fields - {'path', 'pdbPath'} or 'catalogId' in args:
                raise ValueError('Path requires a repository')
        elif (not {'contentBase64', 'fileName'} <= fields or 'pdbPath' in fields
              or any(char in args['fileName'] for char in '/\\') or len(args['fileName']) > 255):
            raise ValueError('Invalid upload')
    return args


def register_artifact_routes(app, service):
    """Resolve sessions inside the service. Reads cannot start analyzers."""
    @app.post('/api/artifacts/{action}')
    def artifacts(action: str, body: dict):
        """Return safe errors even for missing storage and malformed user data."""
        try:
            return service.call(action, _validate(action, body))
        except (StoreError, CheckoutMapError, SourceError) as error:
            return JSONResponse({'error': str(error)}, status_code=error.status)
        except BlockingIOError:
            return JSONResponse({'error': 'Дождитесь завершения анализа.'}, status_code=409)
        except LookupError:
            return JSONResponse({'error': 'Артефакт или представление недоступны.'}, status_code=404)
        except ValueError:
            return JSONResponse({'error': 'Проверьте параметры запроса.'}, status_code=400)
        except (sqlite3.Error, OSError):
            return JSONResponse({'error': 'Каталог недоступен.'}, status_code=503)
