"""One subscription probe per invocation. Default: offline data only. No user-provided files."""
import hashlib, json, os, shutil, subprocess as sp, sys, tempfile, time
from pathlib import Path
from datetime import datetime, timezone

def make_input(code):
    stream=f"BT /F 88 Tf 30 55 Td ({code}) Tj ET".encode()
    records=[b'<< /Type /Catalog /Pages 2 0 R >>',
        b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
        b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 360 170] /Resources << /Font << /F 4 0 R >> >> /Contents 5 0 R >>',
        b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>',
        b'<< /Length %d >>\nstream\n'%len(stream)+stream+b'\nendstream']
    pdf=bytearray(b'%PDF-1.4\n')
    offsets=[]
    for i,rec in enumerate(records,1):
        offsets.append(len(pdf))
        pdf+=f'{i} 0 obj\n'.encode()+rec+b'\nendobj\n'
    end=len(pdf)
    pdf+=b'xref\n0 6\n0000000000 65535 f \n'
    for k in offsets:pdf+=b'%010d 00000 n \n'%k
    pdf+=b'trailer << /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n'%end
    return sp.check_output(['pdftoppm','-singlefile','-r','108','-png','-'],input=pdf)

def wrapper(cli,folder):
    # Only the login for the selected program in its normal location, read-only.
    home=Path.home()
    args=['bwrap','--die-with-parent','--unshare-pid','--unshare-uts','--unshare-ipc',
          '--new-session','--clearenv','--setenv','HOME','/demo','--setenv','PATH','/usr/bin:/bin',
          '--setenv','LANG','C.UTF-8','--setenv','TERM','dumb','--tmpfs','/tmp','--tmpfs','/demo',
          '--ro-bind','/usr','/usr','--symlink','usr/bin','/bin','--symlink','usr/lib','/lib',
          '--symlink','usr/lib64','/lib64','--dev','/dev','--proc','/proc','--ro-bind',str(folder),'/in',
          '--chdir','/in','--ro-bind',str(Path(shutil.which(cli)).resolve()),'/cli/'+cli]
    for f in ['resolv.conf','hosts','ssl/certs','nsswitch.conf','localtime','passwd','group','ca-certificates']:
        if Path('/etc',f).exists():args+=['--ro-bind','/etc/'+f,'/etc/'+f]
    files=['.codex/auth.json'] if cli=='codex' else ['.config/antigravity/credential-user-scope',
          '.gemini/antigravity-cli/bin','.gemini/antigravity-unified-session']
    for f in files:
        if (home/f).exists():args+=['--ro-bind',str(home/f),'/demo/'+f]
    return args+['/cli/'+cli]

def run(cli,live):
    if cli!='agy':return probe(cli,live,None)
    with tempfile.TemporaryDirectory() as d:
        path=Path(d)/'service'
        proxy=sp.Popen(['xdg-dbus-proxy',os.environ['DBUS_SESSION_BUS_ADDRESS'],str(path),
                         '--filter','--talk=org.freedesktop.secrets'],stdin=sp.DEVNULL)
        try:
            for _ in range(50):
                if path.is_socket():break
                time.sleep(.02)
            if not path.is_socket():raise RuntimeError('local login service missing')
            probe(cli,live,path)
        finally:
            proxy.terminate()
            proxy.wait(timeout=5)

def probe(cli,live,path):
    with tempfile.TemporaryDirectory() as d:
        folder=Path(d)
        cmd=wrapper(cli,folder)
        if path:
            cmd[-1:-1]=['--ro-bind',str(path),'/run/authbus','--setenv','DBUS_SESSION_BUS_ADDRESS','unix:path=/run/authbus']
        check=['login','status'] if cli=='codex' else ['usage','--json']
        response=sp.run(cmd+check,capture_output=True,timeout=25,stdin=sp.DEVNULL)
        ok=False
        if cli=='codex':
            ok=response.returncode==0 and b'using ChatGPT' in response.stdout+response.stderr
        elif response.returncode==0:
            try:
                status=json.loads(response.stdout)
                limits=[int(row.split('\t')[2].strip('%')) for row in status['response'].splitlines()
                       if row.startswith('Gemini Models\t') and 'Remaining' in row]
                ok=status['status']=='SUCCESS' and len(limits)>=2 and min(limits)>10
            except (ValueError,TypeError,KeyError,IndexError):pass
        print(cli,'preflight',ok,'rc',response.returncode,flush=True)
        if not live or not ok:return
        code=str(100000+int.from_bytes(os.urandom(4),'big')%900000)
        data=make_input(code)
        assert data.startswith(b'\x89PNG') and code.encode() not in data
        (folder/'input.png').write_bytes(data)
        schema={'type':'object','properties':{'digits':{'type':'string'}},'required':['digits'],'additionalProperties':False}
        (folder/'schema.json').write_text(json.dumps(schema))
        prompt='Transcribe the numeric label in the image. Return only the specified JSON with digits as a string. If unavailable return an empty string. '
        if cli=='codex':
            prompt+='The image is attached. No tools or commands.'
            args=['exec','--ephemeral','--ignore-user-config','--ignore-rules','--no-read-memories',
                  '--no-subagents','--web-search','disabled','--sandbox','read-only','--skip-git-repo-check',
                  '--json','--output-schema','/in/schema.json','--image','/in/input.png','-']
        else:
            prompt+='Read only /in/input.png using the built-in file viewer once. No other tools or commands.'
            args=['--no-server','--disable-slash-commands','--sandbox','--mode','plan','--model','gemini-4-neon-low',
                  '--output-format','json','--json-schema','/in/schema.json','--print-timeout','60s','-p',prompt]
        assert code not in prompt
        print(datetime.now(timezone.utc).isoformat(),'label',code,'png_sha256',hashlib.sha256(data).hexdigest(),
              'bytes',len(data),'requested',('default' if cli=='codex' else 'gemini-4-neon-low'),flush=True)
        started=time.monotonic()
        try:
            r=sp.run(cmd+args,input=prompt.encode() if cli=='codex' else b'',capture_output=True,timeout=80)
        except sp.TimeoutExpired:
            print('TIMEOUT unknown, do not retry');return
        print('exit',r.returncode,'seconds',round(time.monotonic()-started,2),
              'stdout_sha256',hashlib.sha256(r.stdout).hexdigest(),'stderr_bytes',len(r.stderr))
        try:
            records=[json.loads(line) for line in r.stdout.splitlines() if line.strip()] if cli=='codex' else [json.loads(r.stdout)]
            answer=None
            for event in records:
                item=event.get('item',{})
                if cli=='codex' and item.get('type')=='agent_message': answer=json.loads(item['text'])
                if cli=='agy':
                    answer=event.get('structured_output')
                    print('keys',sorted(event),'turns',event.get('num_turns'))
                    if answer is None and isinstance(event.get('response'),str):
                        try: print('response_json_match',json.loads(event['response'])=={'digits':code})
                        except ValueError: print('response_not_json')
                model=event.get('model')
                print('event',event.get('type',event.get('status')),item.get('type',''),
                      'model',model if isinstance(model,str) and len(model)<60 else 'unreported',
                      'usage',{k:v for k,v in (event.get('usage') or {}).items() if isinstance(v,int)})
            print('exact',answer=={'digits':code},'digits',str(answer.get('digits')) if isinstance(answer,dict)
                 and str(answer.get('digits')).isdigit() and len(str(answer.get('digits')))<=10 else 'missing')
        except (ValueError,AttributeError,KeyError,TypeError):
            print('Unrecognized response')
        if r.returncode:
            print('markers',[msg for msg in ('login','permission denied','read-only','sandbox','not found','usage limit',
                'forbidden','network','unauthorized','error','timeout','unsupported') if msg.encode() in (r.stdout+r.stderr).lower()])

if __name__=='__main__':
    args=sys.argv[1:]
    if not args:print('offline png',len(make_input('102938')))
    elif len(args)==2 and args[0] in ('--preflight','--one-live') and args[1] in ('agy','codex'):
        run(args[1],args[0]=='--one-live')
    else: raise SystemExit('unsupported mode')
