"""Frozen real-corpus extraction measurements; never executes analyzed game code."""
import argparse
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import platform
import resource
import shutil
import subprocess
import sys
import time

ROOT=Path(__file__).resolve().parents[2]
OUT=None
SOURCE=None
CORPUS=None
PROVIDER_RESOURCES=None


def manifest(root):
    """
    Record immutable file identities without following symlinks.

    Parameters
    ----------
    root : Path
        Existing source or frozen-corpus directory; contents are read only.

    Returns
    -------
    dict
        Relative paths mapped to byte sizes and SHA256 hashes.

    Raises
    ------
    ValueError
        A symlink could escape the selected corpus.
    """
    result={}
    for path in sorted(root.rglob('*')):
        if path.is_symlink():
            raise ValueError('Corpus symlink: '+str(path.relative_to(root)))
        if path.is_file():
            raw=path.read_bytes()
            result[path.relative_to(root).as_posix()]={'bytes':len(raw),'sha256':hashlib.sha256(raw).hexdigest()}
    return result


def freeze():
    """
    Copy the selected live source into the explicitly owned frozen corpus.

    Returns
    -------
    None
        Writes a corpus identity receipt. Existing destinations are rejected.

    Raises
    ------
    AssertionError
        Source changes during copying; retain the failed receipt for diagnosis.
    ValueError
        The corpus or output directory equals or is nested inside the live source.
    """
    assert SOURCE is not None and SOURCE.is_dir()
    if CORPUS == SOURCE or SOURCE in CORPUS.parents or OUT == SOURCE or SOURCE in OUT.parents:
        raise ValueError('Corpus and measurement output must be outside the live source')
    assert not CORPUS.exists()
    before=manifest(SOURCE)
    shutil.copytree(SOURCE,CORPUS)
    copied=manifest(CORPUS)
    after=manifest(SOURCE)
    result={'status':'PASS' if before==after==copied else 'FAILED','before':before,'after':after,'copied':copied}
    (OUT/'corpus-manifest.json').write_text(json.dumps(result,indent=2))
    assert result['status']=='PASS','Live corpus changed while copying; preserve failed manifest'
    print(json.dumps({'status':'PASS','files':len(copied),'bytes':sum(x['bytes'] for x in copied.values())}))


def production_manifest():
    """
    Hash the repository, executing harness and optional selected provider override.

    Returns
    -------
    dict
        Namespaced content hashes plus the exact override root identity.
        Override Python and requirements files are the actual subprocess inputs.
    """
    result={"repository:"+p.relative_to(ROOT).as_posix():hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted([*(ROOT/'atlas').rglob('*.py'),*(ROOT/'resources/integrations/graphify').rglob('*.py'),ROOT/'requirements.in',ROOT/'resources/integrations/graphify/requirements.in'])}
    result['harness:sha256']=hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    if PROVIDER_RESOURCES is not None:
        result['override:root']=str(PROVIDER_RESOURCES)
        for path in sorted(PROVIDER_RESOURCES.rglob('*')):
            if path.is_file() and (path.suffix=='.py' or path.name=='requirements.in'):
                result['override:'+path.relative_to(PROVIDER_RESOURCES).as_posix()]=hashlib.sha256(path.read_bytes()).hexdigest()
    return result



def worker(label):
    """
    Measure one real offline extraction in a fresh owned subprocess.

    Parameters
    ----------
    label : str
        Phase directory already created under the explicit output directory.

    Returns
    -------
    None
        Saves graph and worker receipts. Wall time covers build_graph only.
        CPU covers process startup/imports through build_graph completion,
        including waited children, excluding later graph serialization.
    """
    from tools.graphify_comparison.adapter import build_graph
    phase=OUT/label
    if PROVIDER_RESOURCES is not None:
        from tools.graphify_comparison import runtime
        runtime.resource_root=lambda: PROVIDER_RESOURCES
        runtime._ACTIVE.set(sys.executable)
    started=time.perf_counter()
    graph=build_graph(CORPUS,phase/'build')
    elapsed=time.perf_counter()-started
    usage=resource.getrusage(resource.RUSAGE_SELF)
    children=resource.getrusage(resource.RUSAGE_CHILDREN)
    import ijson
    ijson_backend=ijson.backend
    (phase/'graph.json').write_text(json.dumps(graph,ensure_ascii=False))
    result={'status':'PASS','elapsedSeconds':elapsed,'cpuUserSeconds':usage.ru_utime+children.ru_utime,
            'cpuSystemSeconds':usage.ru_stime+children.ru_stime,
            'rootMaxRssNativeUnits':usage.ru_maxrss,'childMaxRssNativeUnits':children.ru_maxrss,
            'nodes':len(graph['nodes']),'edges':len(graph['edges']),
            'diagnostics':graph.get('metadata',{}).get('analysisDiagnostics'),
            'chunkAnalysis':graph.get('metadata',{}).get('chunkAnalysis'),
            'python':sys.version,'platform':platform.platform(),'ijsonVersion':importlib.metadata.version('ijson'),'ijsonBackend':ijson_backend,'graphifyVersion':importlib.metadata.version('graphifyy')}
    (phase/'worker.json').write_text(json.dumps(result,indent=2))


def run(label):
    """
    Measure one bounded phase while sampling its owned process tree every20ms.

    Parameters
    ----------
    label : str
        New phase name below the explicit output directory.

    Returns
    -------
    None
        Writes observed RSS, CPU and immutable-input receipts. RSS includes
        simultaneous owned parent/child memory and excludes the sampler client.

    Raises
    ------
    AssertionError
        A phase failed or its source/corpus identity changed.
    TimeoutError
        Extraction exceeds180seconds; terminate only owned processes.
    """
    import psutil
    phase=OUT/label
    assert not phase.exists()
    phase.mkdir()
    expected=json.loads((OUT/'corpus-manifest.json').read_text())
    assert expected['status']=='PASS' and manifest(CORPUS)==expected['copied']
    sources=production_manifest()
    env=dict(os.environ);env['PYTHONPATH']=str(ROOT)
    start=time.monotonic();samples=[]
    with (phase/'host.log').open('xb') as log:
        command=[sys.executable,str(Path(__file__).resolve()),'worker',label,'--output',str(OUT),'--corpus',str(CORPUS)]
        if PROVIDER_RESOURCES is not None:command += ['--provider-resources',str(PROVIDER_RESOURCES)]
        process=subprocess.Popen(command,cwd=ROOT,env=env,stdout=log,stderr=subprocess.STDOUT)
    owned=psutil.Process(process.pid);created=owned.create_time()
    try:
        while process.poll() is None:
            if time.monotonic()-start>180:
                raise TimeoutError('Extraction exceeded controlled180second deadline')
            members=[owned]+owned.children(recursive=True)
            rss=0;cpu=0;alive=0
            for item in members:
                try:
                    rss+=item.memory_info().rss;times=item.cpu_times();cpu+=times.user+times.system;alive+=1
                except (psutil.NoSuchProcess,psutil.AccessDenied):pass
            samples.append({'seconds':time.monotonic()-start,'treeRssBytes':rss,'treeCpuSeconds':cpu,'processes':alive})
            time.sleep(.02)
        status='PASS' if process.returncode==0 else 'FAILED'
    except BaseException:
        status='FAILED'
        if process.poll() is None:
            assert owned.create_time()==created
            try: descendants=owned.children(recursive=True)
            except (psutil.Error, OSError): descendants=[]
            for item in reversed(descendants):
                try:item.kill()
                except psutil.NoSuchProcess:pass
            process.kill();process.wait(timeout=5)
        raise
    finally:
        after=production_manifest();corpus_after=manifest(CORPUS)
        result={'status':status,'returncode':process.poll(),'pid':process.pid,'createTime':created,
                'treePeakRssBytes':max((s['treeRssBytes'] for s in samples),default=0),
                'samples':samples,'productionBefore':sources,'productionAfter':after,
                'productionStable':sources==after,'corpusStable':corpus_after==expected['copied']}
        (phase/'measurement.json').write_text(json.dumps(result,indent=2))
    assert status=='PASS' and result['productionStable'] and result['corpusStable']
    print(json.dumps({'phase':label,'status':status,'treePeakRssBytes':result['treePeakRssBytes'],
                     'worker':json.loads((phase/'worker.json').read_text())}))


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('action',choices=['freeze','run','worker']);parser.add_argument('label',nargs='?')
    parser.add_argument('--output',type=Path,required=True);parser.add_argument('--corpus',type=Path,required=True)
    parser.add_argument('--source',type=Path);parser.add_argument('--provider-resources',type=Path)
    args=parser.parse_args()
    OUT=args.output.resolve();CORPUS=args.corpus.resolve();SOURCE=args.source.resolve() if args.source else None
    PROVIDER_RESOURCES=args.provider_resources.resolve() if args.provider_resources else None
    assert OUT.is_dir()
    if args.action=='freeze':freeze()
    elif args.action=='worker':worker(args.label)
    else:run(args.label)
