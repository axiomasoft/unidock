"""E05/E08/E13. No network or provider binary. Generated fixtures only. Linux."""
import hashlib, json, os, signal, subprocess as sp, sys, tempfile, time, zlib
from pathlib import Path
from threading import Thread

def make_pdf():
    def stream(meta,data):
        return b'<< '+meta+b' /Length '+str(len(data)).encode()+b' >>\nstream\n'+data+b'\nendstream'
    pix=bytearray(0 if x%40==0 or y%20==0 else 255 for y in range(200) for x in range(200))
    for j,line in enumerate(('11100111','10100101','10100111','10100101','11110111','00010000','00100000')):
        for k,v in enumerate(line):
            if v=='1': pix[(87+j)*200+65+k]=0
    objs=[b'<< /Type /Catalog /Pages 2 0 R >>',
          b'<< /Type /Pages /Count 500 /Kids ['+b' '.join(f'{2*i+3} 0 R'.encode() for i in range(1,501))+b'] >>',
          b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',
          stream(b'/Type /XObject /Subtype /Image /ColorSpace /DeviceGray /Width 200 /Height 200 /BitsPerComponent 8 /Filter /FlateDecode',zlib.compress(pix))]
    for i in range(1,501):
        label=f'page {i}'+{316:' table',317:' stamp',318:' continued',492:' * units x1000'}.get(i,'')
        page=(f'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] /Rotate {90 if i==4 else 0} /Contents {2*i+4} 0 R '
              '/Resources << /Font << /F 3 0 R >> /XObject << /Grid 4 0 R >> >> >>')
        commands={317:'q 200 0 0 200 0 0 cm /Grid Do Q ',5:'20 20 m 70 70 l S '}.get(i,'')
        if i!=6: commands+=f'BT /F 8 Tf 5 188 Td ({label}) Tj ET'
        objs.extend([page.encode(),stream(b'',commands.encode())])
    doc=bytearray(b'%PDF-1.4\n')
    offsets=[]
    for n,obj in enumerate(objs,1):
        offsets.append(len(doc))
        doc+=f'{n} 0 obj\n'.encode()+obj+b'\nendobj\n'
    xref=len(doc)
    doc+=f'xref\n0 {len(objs)+1}\n0000000000 65535 f \n'.encode()
    for off in offsets: doc+=f'{off:010d} 00000 n \n'.encode()
    doc+=f'trailer << /Size {len(objs)+1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n'.encode()
    return doc

def child(channel,case):
    if case=='tree':
        # The child has a child. Graceful TERM handler reaps it in this fixture.
        kid=sp.Popen([sys.executable,'-I','-c','import time;time.sleep(10)'])
        def end(*args):
            kid.wait(timeout=1)
            Path('reaped').write_text(str(kid.returncode))
            sys.exit(1)
        signal.signal(signal.SIGTERM,end)
        Path('started').touch()
        time.sleep(10)
    if case=='stderr':
        sys.stderr.buffer.write(b'x'*131072)
    if case=='truncated':
        print('{"status":')
        return
    if case=='no_ack':
        Path('remote').write_text('accepted')
        return
    packet=json.load(sys.stdin) if channel=='codex' else json.loads(Path('task').read_text())
    body={'task':packet['task'],'items':[{'address':a,'lexeme':packet['values'][a]} for a in packet['targets']],'gaps':[]}
    if case=='bad': body['items'][0]['address']='D3'
    if case=='omission': body['items'].pop()
    if case=='changed': body['items'][0]['lexeme']='12'
    if case=='duplicate': body['items'][0]=body['items'][1]
    if case=='missing_layer': body['gaps']=[{'address':body['items'].pop()['address'],'reason':'no_image'}]
    if case=='image':
        layer=Path('input.pgm').read_bytes()
        assert hashlib.sha256(layer).hexdigest()==packet['pixels']
        # Only a synthetic path check. No OCR.
        Path('seen').write_bytes(hashlib.sha256(layer).digest())
    if channel=='codex':
        Path('result').write_text(json.dumps(body))
        print(json.dumps({'type':'future' if case=='unknown' else 'turn.completed','usage':{}}))
    else:
        print(json.dumps({'status':'FUTURE' if case=='unknown' else 'SUCCESS','structured_output':body}))

def run(channel,case,layer):
    packet={'task':'s:sheet1','targets':['E3','F3'],'context':['D3'],'values':{'E3':'120','F3':'600','D3':'5'}}
    if case in ('image','missing_layer'):
        packet={'task':'s:page317','targets':['stamp','grid'],'context':['p316'],'values':{'stamp':'stamp','grid':'grid'}}
        if case=='image':
            Path('input.pgm').write_bytes(layer)
            packet['pixels']=hashlib.sha256(layer).hexdigest()
    data=json.dumps(packet).encode()
    if channel=='agy': Path('task').write_bytes(data)
    proc=sp.Popen([sys.executable,'-I',str(Path(__file__).resolve()),channel,case],
        stdin=sp.PIPE,stdout=sp.PIPE,stderr=sp.PIPE,start_new_session=True,env={})
    streams=[bytearray(),bytearray()]
    def drain(buf,fd):
        while bufpart:=fd.read(4096):
            buf.extend(bufpart[:max(0,8193-len(buf))])
    threads=[Thread(target=drain,args=p) for p in zip(streams,[proc.stdout,proc.stderr])]
    for t in threads:t.start()
    proc.stdin.write(data if channel=='codex' else b'')
    proc.stdin.close()
    try:
        proc.wait(timeout=.6 if case=='tree' else 5)
    except sp.TimeoutExpired:
        os.killpg(proc.pid,signal.SIGTERM)
        try: proc.wait(timeout=2)
        except sp.TimeoutExpired:
            os.killpg(proc.pid,signal.SIGKILL)
            proc.wait()
        assert Path('reaped').read_text()=='-15'
        try: os.killpg(proc.pid,0)
        except ProcessLookupError: pass
        else: raise AssertionError('live group')
        return 'reconcile'
    finally:
        for t in threads:
            t.join(timeout=2)
            assert not t.is_alive()
    if case=='no_ack': assert Path('remote').read_text()=='accepted'
    if case=='image': assert Path('seen').read_bytes()==hashlib.sha256(layer).digest()
    if any(len(s)>8192 for s in streams):return 'limit'
    if not streams[0] or proc.returncode:return 'reconcile'
    try:
        env=json.loads(streams[0])
        if channel=='codex':
            if env.get('type')!='turn.completed':return 'reconcile'
            answer=json.loads(Path('result').read_bytes())
        else:
            if env.get('status')!='SUCCESS':return 'reconcile'
            answer=env['structured_output']
    except ValueError:return 'invalid'
    keys=[it['address'] for it in answer['items']+answer['gaps']]
    if sorted(keys)!=sorted(packet['targets']):return 'invalid'
    if any(it['lexeme']!=packet['values'][it['address']] for it in answer['items']):return 'disputed'
    return 'partial' if answer['gaps'] else 'ok'

def main():
    pdf=make_pdf()
    texts=sp.check_output(['pdftotext','-','-'],input=pdf).split(b'\x0c')
    assert len(texts)==501 and not texts[5].strip() and b'stamp' in texts[316] and b'x1000' in texts[491]
    assert b'0,8' not in texts[316]
    with tempfile.TemporaryDirectory() as d:
        base=Path(d)
        sp.run(['pdftoppm','-gray','-r','72','-',str(base/'p')],input=pdf,check=True)
        rasters=sorted(base.glob('*.pgm'))
        assert len(rasters)==500
        layer=rasters[316].read_bytes()
        assert layer.count(b'\x00')>100 and not rasters[5].read_bytes().count(b'\x00')
        print('PDF: 500 renders, blank=6, raster under text=317, note=492, sha256(317)=',hashlib.sha256(layer).hexdigest())
        start=Path.cwd()
        try:
            for channel in ['codex','agy']:
                for case,expected in dict(normal='ok',truncated='invalid',bad='invalid',omission='invalid',
                    changed='disputed',duplicate='invalid',stderr='limit',unknown='reconcile',
                    tree='reconcile',no_ack='reconcile',image='ok',missing_layer='partial').items():
                    path=base/(channel+case)
                    path.mkdir()
                    os.chdir(path)
                    got=run(channel,case,layer)
                    assert got==expected,(channel,case,got)
        finally: os.chdir(start)
    print('24 child process cases; no provider invocation')

if __name__=='__main__':
    if len(sys.argv)>1: child(*sys.argv[1:])
    else: main()
