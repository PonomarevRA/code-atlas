"""Check a packaged or source Atlas with a real MCP client in a temporary store."""
import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import plistlib
import socket
import subprocess
import sys
import tempfile
import time

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parents[1]
JUNIT = '<testsuite><testcase name="run"><failure>Real.cs:8: failure</failure></testcase></testsuite>'
TRX = ('<TestRun><Results><UnitTestResult testName="run" outcome="Failed"><Output><ErrorInfo>'
       '<Message>Expected.cs:2</Message><StackTrace>at Real.Run() in Real.cs:line 8</StackTrace>'
       '</ErrorInfo></Output></UnitTestResult></Results></TestRun>')


def sha(path):
    """Identify actual binaries independently of their version labels."""
    with path.open('rb') as source:
        return hashlib.file_digest(source, 'sha256').hexdigest()


def require(condition, reason):
    """Fail even under python -O."""
    if not condition:
        raise RuntimeError(reason)


def archive_check(binary, folder, legacy):
    """Round-trip a valid archive and reject a mismatched index before replacement."""
    def cli(*args, reject=False):
        """Exercise only the binary shipped with this pair."""
        result = subprocess.run([binary, *args], capture_output=True, timeout=30)
        require(result.returncode == (1 if reject else 0), (args, result.stderr[:180]))
        return None if reject else json.loads(result.stdout)

    source, first, second = folder / 'input', folder / 'a', folder / 'b'
    source.mkdir()
    program = source / 'x.py'
    program.write_text('def first(): return 1\n')
    cli('build', source, first, '--semantic', '--index')
    packed = folder / 'graph.cta'
    cli('pack', first, packed)
    cli('archive-verify', packed)
    cli('unpack', packed, folder / 'copy')
    require(cli('verify', folder / 'copy')['verified'], 'invalid restored snapshot')
    if legacy:
        return 'round-trip'
    program.write_text('def second(): return 2\n')
    cli('build', source, second, '--semantic', '--incremental', '--segmented', '--docs')
    (first / 'symbols.cts').write_bytes((second / 'symbols.cts').read_bytes())
    previous = sha(packed)
    cli('pack', first, packed, reject=True)
    require(sha(packed) == previous, 'changed archive after rejected input')
    return 'round-trip + rejected mixed replacement'


async def probe(client, project, folder, legacy):
    """Check the advertised report capabilities against successful calls on each scope."""
    await client.initialize()
    tools = {item.name: item for item in (await client.list_tools()).tools}
    verified = {}

    async def call(tool, **payload):
        """Read the MCP envelope before following the returned session ID."""
        response = await client.call_tool(tool, payload)
        require(not response.isError, str(response.content)[:300])
        return response.structuredContent or json.loads(response.content[0].text)

    async def feedback(name, scope):
        """Old clients can supply only JUnit. Verify the TRX frame too when declared."""
        fields = tools[name].inputSchema['properties']
        require('junitXml' in fields and ('trxXml' in fields) != legacy, 'unexpected report schema')
        verified[name] = []
        for key, xml in [('junitXml', JUNIT), ('trxXml', TRX)]:
            if key not in fields:
                continue
            data = await call(name, **scope, reportId='sample', **{key: xml})
            require(len(data['items']) == 1, 'expected one failure')
            if key == 'trxXml':
                focus = data['items'][0]['navigation']['focus']
                require((focus['file'], focus['line'], focus['origin']) == ('Real.cs', 8, 'StackTrace'), focus)
            verified[name].append(key)

    checkout = 'prepare_checkout_test_feedback'
    require((checkout in tools) != legacy, 'unexpected checkout capabilities')
    await feedback('prepare_test_feedback', project)
    if checkout in tools:
        state = await call('ensure_checkout_map', checkout=str(folder), ownerKey='atlas-pair-check')
        session = state['sessionId']
        try:
            for _ in range(20):
                if state.get('project', {}).get('snapshotId'):
                    break
                state = await call('get_checkout_map', sessionId=session, waitMs=2000)
            await feedback(checkout, dict(sessionId=session, snapshotId=state['project']['snapshotId']))
        finally:
            await call('finish_checkout_map', sessionId=session)
    return dict(commands=sorted(tools), feedback=verified)


def wait_for_project(http, process, root):
    """Build a synthetic project and wait for a published snapshot in the isolated registry."""
    for _ in range(150):
        require(process.poll() is None, 'Atlas exited before readiness')
        try:
            health = http.get('/api/health').raise_for_status().json()
            break
        except httpx.ConnectError:
            time.sleep(.2)
    else:
        raise TimeoutError('Atlas health')
    require(health['graphProvider'] == 'code-tree', 'unexpected provider')
    added = http.post('/api/projects', json={'path': str(root)}).raise_for_status().json()['project']
    for _ in range(150):
        for item in http.get('/api/projects').raise_for_status().json()['projects']:
            if item['id'] == added['id'] and item.get('snapshotId'):
                return dict(projectId=item['id'], snapshotId=item['snapshotId'])
        time.sleep(.2)
    raise TimeoutError('Atlas publication')


async def verify(args, folder):
    """Use only loopback and scratch directories. Stop the owned process on every exit."""
    env = {**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'}
    if args.app:
        contents = args.app.resolve() / 'Contents'
        exe = contents / 'MacOS/CodeAtlas'
        tree = contents / 'Frameworks/ct-pilot/code-tree'
        version = plistlib.loads((contents / 'Info.plist').read_bytes())['CFBundleShortVersionString']
        api = [str(exe)]
        for key in ('ATLAS_CODE_TREE_BIN', 'ATLAS_CODE_TREE_LIB'):
            env.pop(key, None)
        atlas_hash = sha(exe)
    else:
        tree = args.binary.resolve()
        env['ATLAS_CODE_TREE_BIN'] = str(tree)
        env['ATLAS_CODE_TREE_LIB'] = str(tree.with_name('libcodetree.dylib' if sys.platform == 'darwin' else 'libcodetree.so'))
        api = [sys.executable, '-m', 'atlas.cli']
        sys.path.insert(0, str(ROOT))
        from atlas.runtime_paths import APP_VERSION
        version = APP_VERSION
        atlas_hash = sha(ROOT / 'atlas/agent_mcp.py')
    info = json.loads(subprocess.check_output([tree, '--version'], timeout=10))
    require(info['abi'] == 1 and info['index'] == 'CTI021', info)
    archive = archive_check(tree, folder, args.legacy)
    source = folder / 'project'
    source.mkdir()
    for name in ['Real', 'Expected']:
        (source / (name + '.cs')).write_text('class ' + name + ' {' + '\n' * 7 + 'public int Run() { return 1; }\n}\n')
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = str(sock.getsockname()[1])
    params = StdioServerParameters(command=api[0], args=['-m', 'atlas.agent_mcp', '--port', port], env=env, cwd=ROOT)
    with httpx.Client(base_url='http://127.0.0.1:' + port, trust_env=False, timeout=15) as http:
        process = subprocess.Popen([*api, '--no-open', '--data-dir', str(folder / 'state'), '--port', port],
                                   cwd=ROOT, env=env, stdout=subprocess.DEVNULL)
        try:
            project = wait_for_project(http, process, source)
            async with stdio_client(params) as pipes, ClientSession(*pipes) as client:
                checks = await probe(client, project, source, args.legacy)
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=30)
    return dict(atlas=version, atlasExecutableOrMcpSha256=atlas_hash, codeTree=info,
                cliSha256=sha(tree), archive=archive, **checks)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    variant = parser.add_mutually_exclusive_group(required=True)
    variant.add_argument('--app', type=Path, help='Test this macOS application without installing it')
    variant.add_argument('--binary', type=Path, help='Test the checkout against this Code Tree CLI')
    parser.add_argument('--legacy', action='store_true', help='Expect only the original permanent JUnit tool')
    with tempfile.TemporaryDirectory() as scratch:
        print(json.dumps(asyncio.run(verify(parser.parse_args(), Path(scratch).resolve())), indent=2))
