"""Offline fact-finding replay, independent of any generative model.

Run with --suite local.json --backend rg|atlas|definitions and optional --tokenizer o200k_base.json
(js-tiktoken ranks, local tiktoken installation). A suite contains root, snapshot
and cases. Each case has a question with one backticked identifier, a kind
(return, test or setting), an expected {file,line,value} and source sha256.
For settings use the variable name as the last ASCII word before the identifier.
Use simple single-line declarations and quoted assignments, not arbitrary source syntax.
Retry unanswered rg or atlas queries once with a declaration-aware search.
No questions, paths, source, answers or tokenizer data are sent to a service.
"""
import argparse
import base64
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from time import perf_counter

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from atlas.source_viewer import SourceError, _read_regular_file
from scripts.benchmark_cold_graph import stage

LIMIT = 5


def encoder(path):
    """Use only the supplied offline vocabulary, never fetch a tokenizer on demand."""
    if not path:
        return None
    import tiktoken
    data = json.loads(path.read_bytes())
    ranks = data['bpe_ranks'].split(' ')[2:]
    table = {base64.b64decode(value, validate=True): index for index, value in enumerate(ranks)}
    if len(table) != 199998:
        raise ValueError('Expected o200k_base vocabulary')
    return tiktoken.Encoding('o200k_base', pat_str=data['pat_str'],
                             special_tokens=data['special_tokens'], mergeable_ranks=table)


def identifier(question):
    """Only explicit names in the question are available to retrieval and verification."""
    names = re.findall(r'[\x60]([\w.]+)[\x60]', question)
    if len(names) != 1:
        raise ValueError('Expected one quoted identifier')
    owner, _, name = names[0].rpartition('.')
    return owner, name


def baseline(root, question, definitions=False):
    """Find whole words or retry with a narrower declaration regex common to both workflows."""
    owner, name = identifier(question)
    command = ['rg', '--no-config', '--json', '--max-filesize', '1M',
               '-g', '*.{c,cs,sh}', '-g', '!**/{bin,obj}/**']
    if definitions:
        # Parallel rg is a strong alternative. Its hit order can vary between runs.
        symbol = re.escape(name)
        pattern = (r'^\s*(?:(?:[\w<>\[\]?]+\s+)+' + symbol + r'\s*\('
                   r'|' + symbol + r'\s*\(\s*\)\s*\{)')
        command.extend(['-e', pattern, '.'])
    else:
        command.extend(['--sort', 'path', '-F', '-w', '-e', name, '.'])
    rows = []
    with subprocess.Popen(command, cwd=root, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as child:
        for record in child.stdout:
            item = json.loads(record)
            if item['type'] != 'match':
                continue
            data = item['data']
            path = data['path'].get('text', '').removeprefix('./')
            if not path or (owner and Path(path).stem != owner):
                continue
            rows.append(dict(file=path, line=data['line_number'], text=data['lines'].get('text', '').strip()[:500]))
            if len(rows) == LIMIT:
                child.terminate()
                break
        if child.wait() not in (0, 1) and len(rows) < LIMIT:
            raise RuntimeError('ripgrep scan incomplete')
    return {'matches': rows}


def source(root, name):
    """Disallow links, absolute paths and traversal even for candidate rows from a snapshot."""
    path = Path(name)
    if not path.parts or path.anchor or '..' in path.parts or path.suffix not in ('.cs', '.c', '.sh'):
        raise ValueError('Unsupported candidate path')
    return _read_regular_file(root, path)


def resolve(lines, index, name, kind, question):
    """Confirm a single-line declaration near a candidate and return the evidence line and fact."""
    signature = re.compile(r'^\s*(?:(?:public|internal|private|protected|sealed|override|async|static|virtual)\s+)*'
                           r'([\w<>\[\]?]+)\s+(?:__\w+\s+)?' + re.escape(name) + r'\s*\(')
    for pos in range(max(0, index - 4), min(index + 5, len(lines))):
        if kind == 'setting':
            if not re.match(r'^\s*' + re.escape(name) + r'\s*\(\s*\)\s*\{', lines[pos]):
                continue
            keys = re.findall(r'[A-Za-z_]\w*', question.split(chr(96))[0])
            key = re.escape(keys[-1])
            for row in range(pos + 1, min(len(lines), pos + 17)):
                if lines[row].strip() == '}':
                    break
                assignment = re.fullmatch(r'\s*' + key + r'="([^"$]+)"\s*', lines[row])
                if assignment:
                    return row, assignment[1]
        match = signature.match(lines[pos])
        if not match or match[1] in ('return', 'await', 'new', 'throw'):
            continue
        if kind == 'return' and not lines[pos].rstrip().endswith(';'):
            return pos, match[1]
        if kind == 'test' and pos:
            attribute = re.fullmatch(r'\s*\[(Fact|Theory)\]\s*', lines[pos - 1])
            if attribute:
                return pos - 1, attribute[1]
    return None


def verify(root, question, kind, page, transcript):
    """Use identical source confirmation for both paths, without seeing expected answers."""
    owner, name = identifier(question)
    group = {'return': 'matches', 'test': 'tests', 'setting': 'configs'}[kind]
    candidates = []
    for key in dict.fromkeys((group, 'matches', 'tests', 'configs', 'related')):
        for item in page.get(key, []):
            path, line = item.get('file'), item.get('line')
            if not path or type(line) is not int or line < 1 or (path, line) in candidates:
                continue
            if owner and Path(path).stem != owner:
                continue
            candidates.append((path, line))
    for path, line in candidates[:LIMIT]:
        try:
            lines = source(root, path).decode('utf-8-sig').splitlines()
        except (ValueError, OSError, SourceError):
            continue
        index = line - 1
        start = max(0, index - 5)
        end = index + (21 if kind == 'setting' else 5)
        transcript.append(dict(file=path, start=start + 1, lines=lines[start:end]))
        found = resolve(lines, index, name, kind, question)
        if found:
            row, value = found
            return dict(file=path, line=row + 1, value=value)
    return None


def metrics(transcript, tokenizer, elapsed, status):
    """Count the complete simulated dialogue including the final reply or abstention."""
    encoded = [json.dumps(turn, ensure_ascii=False, separators=(',', ':')) for turn in transcript]
    tokens = sum(len(tokenizer.encode_ordinary(text)) for text in encoded) if tokenizer else None
    reads = sum('start' in turn for turn in transcript if isinstance(turn, dict))
    return dict(status=status, elapsedMs=round(elapsed * 1000, 2), tokens=tokens,
                bytes=sum(len(text.encode()) for text in encoded), sourceReads=reads)


def measure(root, case, retrieve, tokenizer, retry=True):
    """Only abstentions get a second search. Hidden answers are used after retrieval ends."""
    question = case['question']
    transcript = [question]
    before_retry = None
    started = perf_counter()
    try:
        page = retrieve(question)
        transcript.append(page)
        answer = verify(root, question, case['kind'], page, transcript)
        if answer is None and retry:
            before_retry = (len(transcript), perf_counter() - started)
            page = baseline(root, question, definitions=True)
            transcript.append(page)
            answer = verify(root, question, case['kind'], page, transcript)
        status = 'unresolved'
    except Exception as error:
        # Keep individual tool failures visible while replaying the other cases.
        status = type(error).__name__
        answer = None
    elapsed = perf_counter() - started
    if answer:
        status = 'correct' if answer == case['expected'] else 'incorrect'
    result = metrics(transcript + [answer or status], tokenizer, elapsed, status)
    result['fallback'] = before_retry is not None
    if before_retry:
        turns, first_elapsed = before_retry
        result['beforeRetry'] = metrics(transcript[:turns] + ['unresolved'], tokenizer, first_elapsed, 'unresolved')
    return result


def run(suite, backend, tokenizer, rounds):
    """Validate labels before and after the replay. Only a temporary store may be written."""
    root = Path(suite['root']).resolve(strict=True)
    cases = suite['cases']

    def validate():
        """Reject comparisons when labeled evidence drifted from the frozen source."""
        for case in cases:
            data = source(root, case['expected']['file'])
            if sha256(data).hexdigest() != case['sha256']:
                raise ValueError('Source drift since labeling')
            identifier(case['question'])
            if case['kind'] not in ('return', 'test', 'setting'):
                raise ValueError('Unsupported fact kind')
            if case['kind'] == 'setting' and not re.search(r'[A-Za-z_]\w*', case['question'].split(chr(96))[0]):
                raise ValueError('Setting requires a variable name')

    validate()
    with tempfile.TemporaryDirectory(prefix='atlas-facts-') as name:
        state = None
        if backend == 'atlas':
            from atlas.store import ProjectStore
            from atlas.task_search import search_task
            path = stage(Path(suite['snapshot']).resolve(strict=True), Path(name))
            project, revision = path.parent.parent.name, path.parent.name
            state = ProjectStore(Path(name))
            state.projects[project] = dict(id=project, status='completed', name='benchmark',
                                           path=str(root), _graph=str(path))

        def retrieve(question):
            """Pass only the question and a fixed evidence budget to either retrieval method."""
            if state is None:
                return baseline(root, question, definitions=backend == 'definitions')
            page = search_task(state, project, revision, question, limit=LIMIT)
            if page.get('snapshotId') != revision:
                raise RuntimeError('Unexpected snapshot')
            return page

        try:
            results = []
            for _ in range(rounds):
                results.append([measure(root, case, retrieve, tokenizer, retry=backend != 'definitions')
                                for case in cases])
        finally:
            if state is not None:
                state.close()
    validate()
    return dict(backend=backend, rounds=results)


def main():
    """Emit anonymous metrics in case order. Nonanswers remain failures."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--suite', type=Path, required=True)
    parser.add_argument('--backend', choices=['atlas', 'rg', 'definitions'], required=True)
    parser.add_argument('--tokenizer', type=Path)
    parser.add_argument('--rounds', type=int, default=2, choices=range(1, 11))
    args = parser.parse_args()
    data = args.suite.read_bytes()
    result = run(json.loads(data), args.backend, encoder(args.tokenizer), args.rounds)
    print(json.dumps(dict(suiteDigest=sha256(data).hexdigest(), **result)))


if __name__ == '__main__':
    main()
