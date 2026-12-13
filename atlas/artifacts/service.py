"""Bounded jobs and explicit project, temporary checkout or detached catalog ownership."""

import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, ExitStack
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
from threading import Event, Lock
import uuid

from ..source_viewer import _read_regular_file
from . import catalog, managed, runner
from .links import node_links

MAX_BYTES = 16 << 20
_SUFFIXES = {'.dll', '.exe', '.class', '.so', '.dylib', '.elf', '.o', '.jit', '.asm', '.log', '.json', '.pdb'}


@dataclass(frozen=True)
class Scope:
    """The owner is resolved by Atlas. Callers cannot supply a storage directory."""
    key: str
    directory: Path
    root: Path | None = None
    project: str | None = None
    store: object = None


def _local(scope, name):
    """Permit only explicit project-relative regular files without symlinks or hidden paths."""
    path = Path(name)
    if (not scope.root or path.is_absolute() or not path.parts or '\\' in name or ':' in name
            or any(p.startswith('.') for p in path.parts) or path.suffix.lower() not in _SUFFIXES):
        raise ValueError('Invalid artifact path')
    return _read_regular_file(scope.root, path, MAX_BYTES)


def _import(scope, args):
    """Pin all inputs and the installed reader version. Same names never imply the same bytes."""
    path, pdb_path = args.get('path'), args.get('pdbPath')
    if path:
        image = _local(scope, path)
        pdb = _local(scope, pdb_path) if pdb_path else None
        name = Path(path).name
    else:
        image = base64.b64decode(args['contentBase64'], validate=True)
        pdb = base64.b64decode(args['pdbBase64'], validate=True) if args.get('pdbBase64') else None
        name = args['fileName']
    if not image or len(image) + len(pdb or b'') > MAX_BYTES:
        raise runner.ImportFailure('Combined input exceeds 16 MiB or is empty')
    engine = 'atlas-artifacts/1'
    if image.startswith(b'MZ'):
        engine += '/' + managed.engine_revision()
    facts = dict(sha256=catalog.digest(image), pdbSha256=catalog.digest(pdb or b''), engine=engine,
                 runId=args.get('runId'), fileName=name)
    rev = catalog.digest(catalog.encode([facts, path, pdb_path]).encode())
    return rev, image, pdb, catalog.encode([path, pdb_path]), dict(revision=rev, **facts)


def _verify(scope, source, image, pdb):
    """Refuse publication if a project build replaced either input during processing."""
    for name, data in zip(json.loads(source), (image, pdb)):
        if name and _local(scope, name) != data:
            raise runner.ImportFailure('Project file changed. Import a new revision.')


class ArtifactService:
    """One writer per owner, two isolated readers globally. Reads never enqueue work."""

    def __init__(self, store, checkouts):
        """Do not start a reader or create storage on startup."""
        self.store, self.checkouts = store, checkouts
        self.lock = Lock()
        self.pool = ThreadPoolExecutor(2, thread_name_prefix='artifact')
        self.jobs, self.active = {}, {}

    def close(self):
        """Cancel readers and release checkout leases before the checkout service shuts down."""
        with self.lock:
            for event in self.active.values():
                event.set()
        self.pool.shutdown(wait=True)

    @contextmanager
    def _scope(self, args):
        """Resolve exactly one owner and hold the session lease through asynchronous publication."""
        keys = [k for k in ('sessionId', 'catalogId', 'projectId') if args.get(k)]
        if len(keys) != 1:
            raise ValueError('Choose exactly one scope')
        key = keys[0]
        ident = args[key]
        if not re.fullmatch('[a-f0-9]{16}' if key == 'projectId' else '[a-f0-9]{32}', ident):
            raise ValueError('Invalid owner')
        owner = key + '-' + ident
        if key == 'sessionId':
            with self.checkouts.access(ident) as entry:
                yield Scope(owner, entry.store.data_dir / 'artifacts', Path(entry.record['checkout']), entry.project_id, entry.store)
            return
        root = self.store.data_dir / 'artifacts' / owner
        if key == 'catalogId':
            yield Scope(owner, root)
            return
        with self.store.lock:
            source = Path(self.store._project(ident)['path'])
        yield Scope(owner, root, source, ident, self.store)

    def call(self, action, args):
        """Dispatch a validated action. Never disclose a job outside its owner."""
        if os.getenv('ATLAS_DISABLE_ARTIFACTS') == '1':
            raise LookupError('Artifacts disabled')
        with ExitStack() as stack:
            scope = stack.enter_context(self._scope(args))
            data = {k: v for k, v in args.items() if k not in ('sessionId', 'catalogId', 'projectId')}
            if action in ('import', 'prepare'):
                with self.lock:
                    if scope.key in self.active or len(self.active) >= 4:
                        raise BlockingIOError('Reader busy')
                    if len(self.jobs) >= 128:
                        oldest = next(k for k, (_, j) in self.jobs.items() if j['status'] not in ('running', 'queued'))
                        del self.jobs[oldest]
                    job = dict(jobId=uuid.uuid4().hex, status='queued', stage=action)
                    self.jobs[job['jobId']] = (scope.key, job)
                    self.active[scope.key] = Event()
                    self.pool.submit(self._work, scope, job, data, stack.pop_all())
                    return job.copy()
            if action in ('job', 'cancel', 'delete'):
                return self._manage(scope, action, data)
            if not (scope.directory / 'index.sqlite').exists():
                if action == 'list':
                    return {'artifacts': []}
                if action == 'node':
                    return {'links': []}
                raise LookupError('Missing catalog')
            with catalog.connect(scope.directory, writable=False) as db:
                if action == 'list':
                    return dict(artifacts=[json.loads(r[0]) for r in db.execute('SELECT summary FROM images ORDER BY rowid DESC')])
                if action == 'node' and scope.project:
                    return node_links(db, scope.store, scope.project, **data)
                reader = {'read': catalog.read, 'compare': catalog.compare, 'search': catalog.search}[action]
                return reader(db, scope.key, **data)

    def _manage(self, scope, action, data):
        """Serialize deletion with publication. Cancellation never erases a completed result."""
        with self.lock:
            if action == 'delete':
                if scope.key in self.active:
                    raise BlockingIOError('Reader busy')
                if not (scope.directory / 'index.sqlite').exists():
                    return dict(deleted=False)
                with catalog.connect(scope.directory) as db:
                    count = db.execute('DELETE FROM images WHERE rev=?', (data['revision'],)).rowcount
                return dict(deleted=bool(count))
            owner, job = self.jobs[data['jobId']]
            if owner != scope.key:
                raise LookupError('Unknown job')
            if action == 'cancel' and job['status'] in ('queued', 'running'):
                self.active[owner].set()
            return job.copy()

    def _work(self, scope, job, args, lease):
        """A reader failure is local to this job. Teardown always releases the scope."""
        with self.lock:
            job.update(status='running')
            cancel = self.active[scope.key]
        try:
            with lease:
                rev, cached = self._process(scope, args, cancel, job)
            result = dict(status='completed', revision=rev, cached=cached)
        except Exception as exc:
            message = str(exc) if isinstance(exc, runner.ImportFailure) else 'Invalid or unavailable artifact'
            result = dict(status='failed', error=message)
        with self.lock:
            if cancel.is_set() and job['stage'] != 'publishing':
                result = dict(status='cancelled')
            job.update(**result)
            del self.active[scope.key]

    def _process(self, scope, args, cancel, job):
        """Probe cache before spawning. Revalidate input and commit only complete worker output."""
        key = args.get('symbolId')
        with catalog.connect(scope.directory) as db:
            if key:
                rev = args['revision']
                saved = catalog.inputs(db, rev, key)
                if not saved:
                    return rev, True
                image, pdb, source, raw = saved
                summary = json.loads(raw)
                if image.startswith(b'MZ') and not summary['engine'].endswith('/' + managed.engine_revision()):
                    raise runner.ImportFailure('Reader changed. Reimport the file.')
                _verify(scope, source, image, pdb)
            else:
                rev, image, pdb, source, summary = _import(scope, args)
                if db.execute('SELECT 1 FROM images WHERE rev=?', (rev,)).fetchone():
                    return rev, True
        if cancel.is_set():
            raise runner.ImportFailure('Cancelled')
        result = runner.run(image, pdb, key, cancel)
        _verify(scope, source, image, pdb)
        with catalog.connect(scope.directory) as db:
            catalog.publish(db, rev, result, summary, image, pdb, source, key)
            with self.lock:
                if cancel.is_set():
                    raise runner.ImportFailure('Cancelled')
                job['stage'] = 'publishing'
        return rev, False
