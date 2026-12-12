"""Measure pinned search_nodes over real stdio against an existing local Atlas server."""

import argparse
import asyncio
from hashlib import sha256
import json
from math import ceil
from pathlib import PurePosixPath
from statistics import median
import sys
from time import perf_counter

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


class Probe:
    """Time the client round trip and compare ordered rows across repeated calls."""

    def __init__(self, client, args):
        """Keep one pinned snapshot and one client for all waves."""
        self.client = client
        self.args = args
        self.fingerprints = {}
        self.samples = {}

    async def search(self, query, **scope):
        """Reject errors, stale snapshots, empty hits and non-deterministic rows."""
        request = dict(projectId=self.args.project_id, snapshotId=self.args.snapshot_id,
                       query=query, compact=True, explore=True)
        request.update(scope)
        start = perf_counter()
        response = await self.client.call_tool('search_nodes', request)
        elapsed = (perf_counter() - start) * 1000
        if response.isError:
            raise RuntimeError(response.content[0].text[:300])
        data = response.structuredContent or json.loads(response.content[0].text)
        rows = data.get('results' if request['explore'] else 'nodes')
        if data.get('snapshotId') != self.args.snapshot_id or not rows:
            raise RuntimeError('Empty results or unexpected snapshot')
        key = json.dumps(request, sort_keys=True)
        digest = sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()
        if self.fingerprints.setdefault(key, digest) != digest:
            raise RuntimeError('Ordered results changed within the pinned snapshot')
        return elapsed, rows[0]

    async def waves(self, name, requests, count):
        """Run back-to-back waves, reporting per-call latency in milliseconds."""
        values = []
        for _ in range(count):
            calls = [self.search(query, **scope) for query, scope in requests]
            replies = await asyncio.gather(*calls)
            values.extend(ms for ms, _ in replies)
        values.sort()
        self.samples[name] = dict(n=len(values), medianMs=median(values),
                                  p95Ms=values[ceil(.95 * len(values)) - 1], maxMs=values[-1])

    async def run(self):
        """Descend through the first project and file, then exercise the warm scopes."""
        args = self.args
        project_ms, project = await self.search(args.project_query)
        owner = {'codeProjectId': project['codeProjectId']}
        file_ms, file = await self.search(args.file_query, **owner)
        scope = dict(owner, file=file['file'])
        symbol_ms, symbol = await self.search(args.symbol_query, **scope)
        first = dict(project=project_ms, file=file_ms, symbol=symbol_ms)

        target = [(args.symbol_query, scope)]
        projects = [(args.project_query, {})]
        await self.waves('symbol1', target, 40)
        await self.waves('symbol8', target * 8, 10)
        await self.waves('project8', projects * 8, 10)
        alternate = args.project_query[:-2].strip()
        if alternate:
            await self.waves('mixed8', [(alternate, {}), *projects] * 4, 10)
        if args.sibling:
            folder = PurePosixPath(file['file']).parent
            siblings = []
            for name in args.sibling:
                path = PurePosixPath(name)
                if path.name != name or name in ('', '.', '..'):
                    raise ValueError('Expected a sibling filename')
                siblings.append((path.stem, dict(owner, file=str(folder / name))))
            await self.waves('siblings', siblings, 1)
            await self.waves('return8', projects * 8, 1)
        if args.ordinary:
            first['ordinary'], _ = await self.search(args.symbol_query, explore=False)
            await self.waves('ordinary8', [(args.symbol_query, {'explore': False})] * 8, 10)

        ordered = json.dumps(self.fingerprints, sort_keys=True).encode()
        return dict(firstMs=first, waves=self.samples, line=symbol.get('line'),
                    snapshot=args.snapshot_id, resultDigest=sha256(ordered).hexdigest())


async def main():
    """Connect only to a caller-selected local server. No rebuild or installation."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', required=True, type=int)
    for option in ('project-id', 'snapshot-id', 'project-query', 'file-query', 'symbol-query'):
        parser.add_argument('--' + option, required=True)
    parser.add_argument('--sibling', action='append', help='Repeat for same-directory files')
    parser.add_argument('--ordinary', action='store_true', help='Also search the full graph (can be large)')
    args = parser.parse_args()
    params = StdioServerParameters(command=sys.executable, args=['-m', 'atlas.agent_mcp', '--port', str(args.port)])
    async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as client:
        await client.initialize()
        result = await Probe(client, args).run()
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    asyncio.run(main())
