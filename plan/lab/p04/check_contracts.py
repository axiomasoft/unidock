"""Offline cross-checks for the P04 contract, including hostile wire examples."""
import copy, hashlib, json, re, tomllib
from pathlib import Path
from jsonschema import Draft202012Validator as Validator

if not __debug__:
    raise RuntimeError("no -O")
plan=Path(__file__).resolve().parents[2]
root=plan/'contracts'
def unique(pairs):
    if len(dict(pairs))!=len(pairs):
        raise ValueError('duplicate')
    return dict(pairs)
def bad(value):
    raise ValueError(value)
def strict(s):
    return json.loads(s,object_pairs_hook=unique,parse_float=bad,parse_constant=bad,
        parse_int=lambda x: int(x) if x!='-0' and abs(int(x))<=9007199254740991 else bad(x))
def read(name):
    return strict((root/(name+'.json')).read_text())
def invalid(fn):
    try:fn()
    except ValueError:return
    raise AssertionError('unexpected acceptance')
def validate(name,data,ok=True):
    errors=list(schemas[name].iter_errors(data))
    assert (not errors)==ok,(name,str(errors[:1]))
schemas={}
ids=set()
for path in sorted(root.rglob('*.json')):
    name=path.relative_to(root).with_suffix('').as_posix()
    doc=read(name)
    if '$schema' in doc:
        Validator.check_schema(doc)
        assert doc['$id'] not in ids
        ids.add(doc['$id'])
        schemas[name]=Validator(doc)
examples=read('v1/examples')
assert set('v1/'+k for k in examples)=={k for k in schemas if k.startswith('v1/')}
for name,case in examples.items():
    validate('v1/'+name,case['ok'])
    validate('v1/'+name,case['bad'],False)
print('schemas',len(schemas),'v1 positive/negative pairs',len(examples))
for x in ['1.0','1e0','-0','NaN','{"a":1,"a":2}']:
    invalid(lambda:strict(x))
data=b'line of synthetic text\n'*7000
h=lambda b:hashlib.sha256(b).hexdigest()
ext=dict(kind='document',object_key='0042',version_key='99',occurrence='slot-A')
chain=[dict(kind='document',id='17',version='51',ordinal=3,inventory='list-8')]
cmd=dict(v=1,delivery_key='k',external=ext,version_no=1,acl='acl',bytes=len(data),sha=h(data),origin=chain)
fp=h(json.dumps(['host-ingest/1','lab',cmd],sort_keys=True,separators=(',',':')).encode())
assert fp=='3019acd6fca38417397b010575a44a395312d9d986da80e0f1674ff3dbc4fc7d'
direct=dict(ext,occurrence='direct')
validate('p032/host-ingest',cmd)
validate('p032/host-ingest',dict(cmd,external=direct,origin=[]))
for patch in [dict(origin=[]),dict(origin=chain*2),dict(external=direct)]+[{k:'value'} for k in ('path','source','url','handle')]:
    validate('p032/host-ingest',{**cmd,**patch},False)
response=dict(examples['response']['ok'],data=dict(state='accepted',doc='d',rev='r',request_sha=fp,replica_alive=False))
for key in ('v1/response','p032/host-response'):
    validate(key,response)
    for field in ('doc','rev','request_sha','replica_alive'):
        z=copy.deepcopy(response)
        del z['data'][field]
        validate(key,z,False)
probe=dict(protocol='reader/1',nonce='n',spec=fp,op='probe',input_sha=fp,bytes=1,
           limits=dict(read_bytes=1,expanded=1,entries=1,rss=1,cpu_ms=1,wall_ms=1))
validate('p031/probe',probe)
validate('p031/probe',dict(probe,snap='s'),False)
answer=dict(protocol='reader/1',nonce='n',spec=fp,op='probe_result',result='supported',format='xlsx',evidence=fp)
validate('p031/probe',answer)
validate('p031/probe',dict(answer,format=None),False)
validate('p031/probe',dict(answer,result='requires_expansion',format=None))
def samples(path):
    return [strict(b) for b in re.findall(r'^```json\n([\s\S]*?)^```',(plan/path).read_text(),re.M)]
first,origin=samples('phases/README.md')
validate('p032/host-ingest',first)
assert first['bytes']==7051 and first['sha']=='8601f359eee37c8749abb9d19e8aabe9fcf7de23306dfa4ceb5bcf6cd16134f6'
validate('p032/host-ingest',dict(first,delivery_key='k2',external=ext,origin=origin))
part,=samples('contracts/p032/host-links.md')
assert dict(part,sha=h(data),bytes=len(data))==cmd
assert samples('decisions/agents.md')[0]['store'] is False
assert samples('contracts/p031/registry.md')[0]['required']==['img317','note492']
print('5 inline JSON examples, first delivery pair and probe_result OK')
reg=read('p031/readers')
validate('p031/readers.schema',reg)
assert len({x['id'] for x in reg['handlers']})==len(reg['handlers'])==7
assert {'lopdf','tesseract'}<={x['id'] for x in reg['handlers']}
print('wire strict, D18 fingerprint, forbidden fields, origin, accepted, G0 probe, D17 registry OK')
for ref in ('XFE1','A1048577','ZZZ9999999','A0','XFD1048576','A1'):
    validate('v1/address',dict(examples['address']['ok'],selector={'cell':ref}),ref in ('A1','XFD1048576'))
x=dict(examples['cell']['ok'],formula=dict(source='',attributes=dict(t='shared',si='3')),
       cache=dict(state='error',lexeme='#DIV/0!'),master_cell='A1',master_anchor='row1')
validate('v1/cell',x)
validate('v1/cell',dict(x,master_anchor=None),False)
validate('v1/cell',dict(x,cache=dict(state='empty_string')))
task=examples['task']['ok']
task['inputs'][0].update(mode='binary',payload_kind='OriginalPinned')
validate('v1/task',task,False)
for v in [1,2]:
    validate('v1/event' if v==1 else 'p031/event-v2',dict(examples['event']['ok'],v=v,kind='quality.changed'),v==2)
print('address, shared master, cache, OriginalPinned denied, event v1/v2 OK')
for route,model,usage in [
 ('codex','default',dict(duration_ms=10270,input_tokens=9280,output_tokens=16,cache_read=0,cache_write=0,thinking=0)),
 ('agy','gemini-4-neon-low',dict(duration_ms=18130,input_tokens=15796,output_tokens=210,cache_read=10071,thinking=154,total_tokens=16006))]:
    log=(plan/'lab/p031'/(route+'.txt')).read_text()
    assert 'model unreported' in log and f"seconds {usage['duration_ms']/1000}" in log
    for field,count in usage.items():
        name={'thinking':'thinking_tokens' if route=='agy' else 'reasoning_output_tokens',
            'cache_read':'cache_read_tokens' if route=='agy' else 'cached_input_tokens','cache_write':'cache_write_input_tokens'}.get(field,field)
        if field!='duration_ms': assert f"'{name}': {count}" in log
    receipt=dict(examples['receipt']['ok'],status='terminal',unit='launch',amount='1',requested_model=model,
        usage=dict(examples['receipt']['ok']['usage'],launches=1,**usage))
    validate('v1/receipt',receipt)
    validate('v1/receipt',dict(receipt,cost_confirmed=True),False)
# Sample policy checks are deliberately limited to these two closed demo profiles.
def config(name):
    return tomllib.loads((root/'p031'/(name+'.example.toml')).read_text())
def policy(profile,action,cap,synthetic,env):
    if profile not in (config('agelto'),config('portal')):raise ValueError('not a demo profile')
    if set(env)&{'OPENAI_API_KEY','HTTPS_PROXY','HTTP_PROXY'}:raise ValueError('unexpected inherited env')
    if action=='run.start':return profile['analysis']['allowed']
    probe=profile['analysis'].get('probe')
    if not probe or action!=probe['action'] or cap!=probe['require_capability'] or not synthetic:
        raise ValueError('denied')
    return probe['allowed']
for name in ['agelto','portal']:
    cfg=config(name)
    assert not cfg['analysis']['paid_fallback'] and not cfg['ingest']['inherit_proxy']
    assert policy(cfg,'run.start','admin.probe',True,{})==['local']
    invalid(lambda:policy(cfg,'admin.synthetic_probe','admin.probe',False,{}))
    invalid(lambda:policy(cfg,'run.start',None,False,{'HTTPS_PROXY':'x'}))
    invalid(lambda:policy(dict(cfg,unknown=True),'run.start',None,False,{}))
assert policy(config('agelto'),'admin.synthetic_probe','admin.probe',True,{})==['codex-subscription','agy-subscription']
assert not any(config('agelto')['ingest'][k] for k in ['allow_url','allow_path','allow_archives'])
print('D14 two usage projections, synthetic admin only, portal and Agelto demo policies OK')
ddl='\n'.join(p.read_text() for p in (plan/'sql').glob('p*/*.sql') if p.name[:2] not in ('05','09'))
assert len(re.findall(r'^CREATE TABLE ',ddl,re.M))==48
assert len(re.findall(r'^PREPARE ',ddl,re.M))==43
assert 'one_read ON job(snap,part,stage)' in ddl and 'bind_received' not in ddl
assert re.findall(r'^\| D(\d\d) ',(plan/'reviews/decisions.md').read_text(),re.M)==[f'{n:02}' for n in range(19)]
res=(plan/'reviews/P04/resolution.md').read_text()
for prefix,n in [('CHG',18),('A',6),('B',6),('C',4),('D',5)]:
    for j in range(1,n+1):assert f'{prefix}-{j:02}' in res
print('48 fs tables, 43 PREPARE, D00-D18, review IDs OK')
