"""Offline v1 contract examples, semantic checks and AgentHub boundary."""
import json, sys, hashlib
from decimal import Decimal
from pathlib import Path
from jsonschema import Draft202012Validator as V

root = Path(__file__).resolve().parents[2]/'contracts/v1'
read=lambda f: json.loads(f.read_text())
examples=read(root/'examples.json')
for name,pair in examples.items():
    schema=read(root/(name+'.json'))
    V.check_schema(schema)
    validator=V(schema)
    validator.validate(pair['ok'])
    assert not validator.is_valid(pair['bad']),name
assert set(examples)=={f.stem for f in root.glob('*.json')}-{'examples'}
print(len(examples),'schemas: valid + invalid OK')
task=examples['task']['ok']
assert not set(task['targets']) & set(task['context'])
assert set(task['targets']+task['context'])=={x['item'] for x in task['inputs']}
def accepts(reply):
    return reply['job']==task['job'] and sorted(x['item'] for x in reply['items']+reply['gaps'])==sorted(task['targets'])
answer=examples['answer']['ok']
assert accepts(answer) and not accepts(dict(answer,gaps=[{'item':'E3','reason':'extra'}]))
if len(sys.argv)>1:
    hub=Path(sys.argv[1])/'config/schemas'
    uid='11111111-1111-4111-8111-111111111111'
    request=dict(messages=[dict(role='user',content='Read the test targets')],target=dict(account_id=uid,model='test',failover_policy='none'),
                 max_repair_turns=0,allow_paid_fallback=False,max_cost_usd='0.000001',
                 response_format=dict(type='json_schema',json_schema=dict(name='literal',strict=True,require_native_schema=True,
                    schema=read(root/'answer.json'))))
    req=V(read(hub/'agenthub_job_request.v1.schema.json'))
    req.validate(request)
    assert not req.is_valid(dict(request,max_cost_usd='0.00000001'))
    def h(obj):
        return hashlib.sha256(json.dumps(obj,sort_keys=True,separators=(',',':'),ensure_ascii=False).encode()).hexdigest()
    body=h(dict(dialogue=request,max_tokens=None,inline_files=None))
    accepted=h(dict(body_sha256=body,history=None,attachments=[]))
    assert body!=accepted and body!=h(request)
    receipt=dict(schema_version='1.0',job_id=uid,idempotency_key='attempt',request_sha256=accepted,
      status='COMPLETED',actual_account_id=uid,provider=None,resolved_route=None,requested_model='test',
      reported_model=None,requested_effort=None,billing_mode='metered_api',cost_confirmed=False,
      total_cost_usd='0.00000001',usage=dict(input_tokens=0,cached_read_tokens=0,output_tokens=0,reasoning_tokens=0),
      result_sha256=None,attempts=[],created_at='2026-12-23T00:00:00Z',finished_at=None)
    V(read(hub/'agenthub_terminal_receipt.v1.schema.json')).validate(receipt)
    cost=Decimal(receipt['total_cost_usd'])
    assert int(cost*10**6)==0 and int(cost*10**8)==1
    print('Hub schema permits COMPLETED, null result, 0 attempts, unconfirmed 1e-8 USD. Request cap rejects 1e-8.')
    print('synthetic body/accepted',body,accepted)
