#!/bin/bash
# Offline only. Never invoke a provider here.
set -euo pipefail
export PYTHONDONTWRITEBYTECODE=1
d=$(mktemp -d)
trap 'if test -f "$d/hook"; then unlink "$d/hook"; fi; rmdir "$d"' EXIT
p=plan/lab/p031
rustc --version
rustc --edition 2024 --test -D warnings "$p/hook.rs" -o "$d/hook"
"$d/hook" --test-threads=1
docker compose version
docker compose --env-file /dev/null -f "$p/compose.yaml" config --quiet
echo 'compose config OK, not deployed'
python3 - <<'PY'
from pathlib import Path
import tomllib
cfg=tomllib.loads(Path('plan/contracts/p031/agelto.example.toml').read_text())
assert cfg['retention']['original']=='keep' and cfg['retention']['disposition']=='preview'
ing=cfg['ingest']
assert cfg['retention']['external']=='disabled'
assert ing['transport']=='unix-stream' and ing['storage']=='managed' and ing['socket']=='/ipc/library.sock'
assert not any(ing[k] for k in ('allow_url','allow_path','allow_archives','inherit_proxy'))
assert cfg['analysis']['allowed']==['local'] and cfg['analysis']['optional']==['agenthub']
assert not cfg['analysis']['paid_fallback']
print('config parse OK')
for mb in [1,5,20]:
    print('MB',mb,'TB/year',2*mb,'TB/37 days',round(2*mb*37/365,3))
PY
python3 "$p/policy.py"
python3 - <<'PY'
import sys,hashlib
from pathlib import Path
sys.path.insert(0,'plan/lab/p031')
from vision import make_input
for name in ['codex','agy']:
    receipt=Path('plan/lab/p031/'+name+'.txt').read_text()
    code=receipt.split(' label ')[1].split()[0]
    assert 'exact True digits '+code in receipt
    assert hashlib.sha256(make_input(code)).hexdigest() in receipt
    print(name,'regenerated PNG matches saved SHA and recorded answer')
PY
python3 - <<'PY'
import json
from pathlib import Path
from jsonschema import Draft202012Validator as Validator
def get(path):
    schema=json.loads((Path('plan/contracts')/path).read_text())
    Validator.check_schema(schema)
    return Validator(schema)
new=dict(v=2,space='00000000-0000-0000-0000-000000000001',eid='e',kind='quality.changed',epoch=2,proof='b'*64)
get('p031/event-v2.json').validate(new)
assert not get('v1/event.json').is_valid(dict(new,v=1))
f=get('p031/finding.json')
msg=dict(v=1,command='r',snap='s',root='ocr',category='ocr',reason='decimal',proof='a'*64,observed_epoch=2)
f.validate(msg)
assert not f.is_valid(dict(msg,reporter='anyone'))
print('OK quality event v2, v1 incompatible, finding with forged reporter rejected')
PY
python3 "$p/gold.py"
python3 "$p/bench.py"
python3 "$p/registry.py"
