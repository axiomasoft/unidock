"""Generate disposable empty packages. Check proposed Cargo edges, not real implementations."""
import copy,json,subprocess,tempfile
from pathlib import Path
from jsonschema import Draft202012Validator as Validator
src=Path(__file__).resolve().parents[2]/'contracts/p031/readers.json'
graph={'model':[], 'reader-api':['model'], 'core':['model','reader-api'],
       'pg':['model','core'], 'process':['model'], 'io':['model','core','process'],
       'fasynthes':['core','pg','io','process','model'],
       'reader-worker':['model','reader-api'], 'eval':['model']}
for name,edges in {'archive':[],'markup':[],'text':[],'opc':['archive','markup'],
                   'xlsx':['opc','markup'],'docx':['opc','markup'],
                   'office':['archive','markup'],'pdf':[],'ocr':[]}.items():
    graph['read-'+name]=['reader-api','model']+['read-'+x for x in edges]
features=['text','xlsx','docx','office','pdf','ocr']
def write(root,package,dependencies,optional=()):
    folder=root/package
    (folder/'src').mkdir(parents=True)
    (folder/'src/lib.rs').touch()
    spec=f'[package]\nname="fs-{package}"\nversion="0.0.0"\nedition="2024"\n[dependencies]\n'
    for name in dependencies:spec+=f'fs-{name}={{path="../{name}"}}\n'
    for name in optional:spec+=f'fs-read-{name}={{path="../read-{name}",optional=true}}\n'
    spec+='[features]\ndefault=[]\n'
    for name in optional:spec+=f'{name}=["dep:fs-read-{name}"]\n'
    (folder/'Cargo.toml').write_text(spec)
def test_graph():
    with tempfile.TemporaryDirectory() as d:
        root=Path(d)
        (root/'Cargo.toml').write_text('[workspace]\nresolver="3"\nmembers='+json.dumps(list(graph))+'\n')
        for p,deps in graph.items():write(root,p,deps,features if p=='reader-worker' else ())
        for pkg,flags,want in [('fasynthes',[],[]),('reader-worker',['xlsx'],['archive','markup','opc','xlsx']),
                               ('reader-worker',['pdf'],['pdf']),('reader-worker',features,features+['archive','markup','opc'])]:
            cmd=['cargo','tree','--offline','--prefix','none','--no-default-features','-p','fs-'+pkg]
            if flags:cmd+=['--features',','.join(flags)]
            names={s.split()[0].removeprefix('fs-') for s in subprocess.check_output(cmd,cwd=root,text=True).splitlines()}
            assert {x[5:] for x in names if x.startswith('read-')}==set(want)
            if pkg=='reader-worker':assert not names.intersection({'core','process','io','pg'})
            print(pkg,','.join(flags) or 'base',','.join(sorted(names)))
def simulated(handlers,units,assets,allowed):
    seen=set()
    available={}
    for h in handlers:
        k=h['id']
        if k in seen:raise ValueError('duplicate')
        seen.add(k)
        if k not in allowed or h['unit'] not in units or not set(h['requires'])<=assets:continue
        for kind in h['formats']:
            for op in h['ops']:available.setdefault((kind,op),set()).add(k)
    return available
if __name__=='__main__':
    if not __debug__:raise RuntimeError('No -O')
    test_graph()
    doc=json.loads(src.read_bytes())
    schema=json.loads((src.parent/'readers.schema.json').read_bytes())
    Validator.check_schema(schema)
    validator=Validator(schema)
    validator.validate(doc)
    for k,v in [('exec','/usr/bin/test'),('unit','../other'),('formats',[]),('ops',['text','text'])]:
        broken=copy.deepcopy(doc)
        broken['handlers'][0][k]=v
        assert not validator.is_valid(broken)
    print('OK reader/1 selection schema, injected executable, path, empty formats and duplicate op rejected')
    all_ids={h['id'] for h in doc['handlers']}
    units={'reader-worker','darkline-worker'}
    assets={'darkline','small.det','small.rec','poppler','ru.probe','eslav.rec'}
    args=[doc['handlers'],units,assets,all_ids]
    ok=simulated(*args)
    assert ('zip','children') not in ok and ('xlsx','cells') in ok
    print('OK no public ZIP expansion, XLSX enabled')
    assert ok['pdf','pages']=={'pdf','dl.pdf'} and ok['rgba','words.ru']=={'dl.ocr.ru'}
    for ix,key in [(1,'darkline-worker'),(2,'eslav.rec'),(2,'ru.probe'),(3,'dl.ocr.ru')]:
        case=copy.deepcopy(args)
        case[ix].remove(key)
        caps=simulated(*case)
        assert ('rgba','words.ru') not in caps and 'pdf' in caps['pdf','pages']
    try:simulated(args[0]+args[0],*args[1:])
    except ValueError as e:assert str(e)=='duplicate'
    else:raise AssertionError
    print('OK separate PDF routes, unavailable unit / missing model / failed language probe / policy deny exclude Russian OCR, duplicate rejected')
