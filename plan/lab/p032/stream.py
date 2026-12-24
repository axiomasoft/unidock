"""Synthetic IPC and PG19 proof, no real host, network, CLI or provider. Run from repository root."""
import hashlib, json, socket, struct, sys, tempfile
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from jsonschema import Draft202012Validator as Validator
sys.dont_write_bytecode=True
lab=Path(__file__).resolve().parent
sys.path.insert(0,str(lab.parent/'p03'))
from db import cluster, reject, check, SQL

def schema(path):
    item=json.loads((lab.parents[1]/'contracts'/path).read_bytes())
    Validator.check_schema(item)
    return Validator(item)
envelope=schema('v1/envelope.json')
command=schema('p032/host-ingest.json')
response=schema('v1/response.json')
def encode(o):
    return json.dumps(o,sort_keys=True,separators=(',',':'),allow_nan=False).encode()
def digest(data):
    return hashlib.sha256(data).hexdigest()
def frame(kind,body):
    return struct.pack('!BI',kind,len(body))+body
def read(s,n):
    buf=bytearray()
    while len(buf)<n:
        b=s.recv(min(4096,n-len(buf)))
        if not b: raise EOFError
        buf.extend(b)
    return bytes(buf)
def next_frame(s):
    k,n=struct.unpack('!BI',read(s,5))
    if k not in (1,2,3,4) or n<1 or n>{1:1048576,2:65536,3:40,4:1048576}[k]:
        raise ValueError('frame')
    return k,read(s,n)
def stage(s,msg,f):
    h=hashlib.sha256()
    while True:
        k,b=next_frame(s)
        if k==3:
            if b!=struct.pack('!Q',f.tell())+h.digest():raise ValueError('end')
            break
        if k!=2 or f.tell()+len(b)>msg['bytes']:raise ValueError('limit')
        h.update(b)
        f.write(b)
    if f.tell()!=msg['bytes'] or h.hexdigest()!=msg['sha']:raise ValueError('bytes')
    f.seek(0)
    if hashlib.file_digest(f,'sha256').hexdigest()!=msg['sha']:raise ValueError('readback')

# One hardcoded, already authenticated synthetic source and one supported file.
data=b'line of synthetic text\n'*7000
msg=dict(v=1,delivery_key='k',external=dict(kind='document',object_key='0042',
         version_key='99',occurrence='slot-A'),version_no=1,acl='acl',bytes=len(data),sha=digest(data),
         origin=[dict(kind='document',id='17',version='51',ordinal=3,inventory='list-8')])
def header(op,p=msg):
    return frame(1,encode(dict(v=1,id='id',op='host.'+op,payload=p)))
def body(buf):
    return (b''.join(frame(2,buf[i:i+65536]) for i in range(0,len(buf),65536))+
            frame(3,struct.pack('!Q',len(buf))+hashlib.sha256(buf).digest()))
def probe(q):
    fp=digest(encode(['host-ingest/1','lab',msg]))
    print('synthetic bytes',len(data),'request_sha',fp)
    # SQL contains only constants and locally generated hashes for this single fixture.
    status=f"host_status(1,'lab','k',decode('{fp}','hex'))"
    proof=encode(dict(ref=['document','0042','slot-A','99'],origin=msg['origin'])).hex()
    receive=f"""BEGIN;
      SELECT bind_received(1,'lab','k',receive(1,'lab','k',decode('{fp}','hex'),'r','d',1,
        NULL,NULL,'acl',decode('{digest(data)}','hex'),{len(data)},'tmp','file','v','infinity',
        convert_from(decode('{proof}','hex'),'UTF8')::jsonb),'document','0042','slot-A','99');
      COMMIT;"""
    def server(s,lose):
        try:
            k,b=next_frame(s)
            x=json.loads(b)
            if k!=1 or not envelope.is_valid(x) or not command.is_valid(x['payload']):
                return 'schema'
            check(x['payload'],msg)
            if x['op']=='host.status':
                found=q('SELECT '+status+' IS NOT NULL;')==['t']
            else:
                check(x['op'],'host.ingest')
                with tempfile.TemporaryFile() as f:
                    stage(s,x['payload'],f)
                    check(q(receive),['r'])
                    found=True
            if lose:return 'lost'
            result=dict(v=1,id=x['id'],status='ok',retry='none',error=None,epoch=1,
                        data=dict(state='accepted',doc='d',rev='r',request_sha=fp) if found else dict(state='absent'))
            s.sendall(frame(4,encode(result)))
            return result['data']['state']
        except EOFError:return 'truncated'
        except ValueError as exc:return str(exc)
    def exchange(buf,expect,lose=False):
        with ThreadPoolExecutor(1) as pool:
            a,b=socket.socketpair(socket.AF_UNIX,socket.SOCK_STREAM)
            with a,b:
                a.settimeout(5)
                b.settimeout(5)
                future=pool.submit(server,b,lose)
                a.sendall(buf)
                a.shutdown(socket.SHUT_WR)
                check(future.result(),expect)
                b.shutdown(socket.SHUT_WR)
                if expect in ('accepted','absent'):
                    k,raw=next_frame(a)
                    check(k,4)
                    res=json.loads(raw)
                    response.validate(res)
                    check(res['data']['state'],expect)
                check(a.recv(1),b'')
    for field in ('url','path','source','parent'):
        exchange(header('ingest',dict(msg,**{field:'forbidden'})),'schema')
    exchange(header('ingest',dict(msg,external=dict(msg['external'],object_key='../42'))),'schema')
    exchange(header('ingest')+struct.pack('!BI',2,65537),'frame')
    good=header('ingest')+body(data)
    exchange(good[:70000],'truncated')
    exchange(good[:-1],'truncated')
    exchange(good[:-1]+bytes([good[-1]^1]),'end')
    exchange(header('ingest')+body(data[:-1]),'bytes')
    exchange(header('ingest')+body(data+b'+'),'limit')
    exchange(header('ingest')+body(b'?'+data[1:]),'bytes')
    exchange(header('status'),'absent')
    check(q('SELECT count(*) FROM revision;'),['0'])
    print('OK 5 schema refusals, 7 damaged streams, host.status absent, 0 revisions')
    exchange(good,'lost',True)
    exchange(header('status'),'accepted')
    exchange(good,'accepted')
    check(q('SELECT count(*) FROM revision; SELECT count(*) FROM acquisition; SELECT count(*) FROM host_refs; SELECT count(*) FROM event;'),['1']*4)
    q(reject("PERFORM host_status(1,'lab','k',sha256('wrong'::bytea))",'request conflict'))
    q("SELECT revoke_path(1,'r','actor','w2',sha256('stop'::bytea));")
    q(reject("PERFORM "+status,'stale policy'))
    q(reject("PERFORM "+status.replace('status(1','status(2'),'denied'))
    print('OK commit with lost reply, lookup, replay, 1 revision/acquisition/binding/event, conflict and revoked status denied')
if __name__=='__main__':
    with cluster() as (a,_,__,___):
        q=a.query
        print(q('SHOW server_version;')[0])
        for glob in ('0[1-4]*sql','06*sql'):
            for path in sorted(SQL.glob(glob)):q(path.read_text())
        q((SQL.parent/'p031/08-policy.sql').read_text())
        q((SQL.parent/'p032/10-host.sql').read_text())
        q("""SET search_path=fs,pg_catalog;
          INSERT INTO gate(space,epoch,ready,watermark) VALUES(uuidv7(),1,true,'w');
          SET ROLE fs_coordinator;""")
        probe(q)
