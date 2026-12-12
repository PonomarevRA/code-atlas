"""Serve the actual Atlas app with one synthetic published graph in disposable storage."""
import json
from pathlib import Path
import tempfile

import uvicorn

from atlas.grouping import GROUPING_VERSION
from atlas.progressive_map import write_progressive_map
from atlas.server import create_app


def main():
    """Exercise real mode navigation without writing to installed Atlas maps."""
    with tempfile.TemporaryDirectory(prefix='atlas-pattern-mode-') as temporary:
        root=Path(temporary)
        app=create_app(root/'state')
        store=app.state.store
        nodes=[{'id':f'n{i}','label':f'Method{i}()', 'kind':'method','file':f'src/File{i//3}.cs',
                'line':1,'codeProjectId':'P0','community':'C0'} for i in range(12)]
        graph={'nodes':nodes,'edges':[{'source':f'n{i}','target':f'n{i+1}','relation':'calls'} for i in range(11)],
               'communities':[{'id':'C0','label':'Fixture group','nodeCount':12}], 'communityEdges':[],
               'codeProjects':[{'id':'P0','label':'Fixture project','nodeCount':12}],
               'metadata':{'snapshotId':'mode-rev','groupingVersion':GROUPING_VERSION,'groupingProvider':'graphistry','analysisStatus':'complete'}}
        snapshot=store.data_dir/'mode-rev'/'atlas-graph.json';snapshot.parent.mkdir(parents=True);snapshot.write_text(json.dumps(graph))
        write_progressive_map(store.data_dir,snapshot,graph)
        store.projects['mode-fixture']={'id':'mode-fixture','name':'Mode fixture','path':str(root),'_graph':str(snapshot),'status':'completed'}
        uvicorn.run(app,host='127.0.0.1',port=18433,log_level='warning')


if __name__=='__main__':
    main()
