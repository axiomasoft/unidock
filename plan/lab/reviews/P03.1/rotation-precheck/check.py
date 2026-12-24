"""Aggregate PDF page metadata only. No OCR, cloud, output files, or database."""
import collections, gzip, hashlib, json, os, re, subprocess, sys
from pathlib import Path
root = Path(sys.argv[1]).resolve() / 'resources/corpus'
def run(command, data):
    return subprocess.run(command, input=data, capture_output=True, check=True, timeout=15,
                          env={'PATH':'/usr/bin:/bin','LC_ALL':'C'}).stdout
def pages(data):
    info=run(['pdfinfo','-f','1','-l','10000','-'],data)
    n=int(re.search(rb'^Pages:\s+(\d+)',info,re.M)[1])
    rows=re.findall(rb'^Page\s+(\d+) rot:\s+(-?\d+)',info,re.M)
    assert [int(i) for i,_ in rows] == list(range(1,n+1))
    return [int(r) for _,r in rows]
def gz(p):
    assert not p.is_symlink() and p.resolve().is_relative_to(root)
    with gzip.open(p,'rb') as f:
        data=f.read(64*1024*1024+1)
    assert len(data)<=64*1024*1024
    return data
if not __debug__: raise RuntimeError('Assertions required')
print(subprocess.run(['pdfinfo','-v'],capture_output=True,check=True).stderr.decode().splitlines()[0])
f=root/'estimates'
manifest=json.loads((f/'manifest.json').read_bytes())['fixtures']
want=collections.Counter((x['sha256'],x['size_bytes']) for x in manifest if x['source_format']=='pdf')
got=collections.Counter()
rot=collections.Counter()
for path in sorted((f/'sources').glob('*.gz')):
    if 'PDF' not in path.name: continue
    data=gz(path)
    got[hashlib.sha256(data).hexdigest(),len(data)]+=1
    rot.update(pages(data))
assert got==want
print('estimates matched files',sum(want.values()),'pages',sum(rot.values()),'reported rotation degrees',dict(sorted(rot.items())))
for name in ['EST-PDF-PILOT-001','MIX-PDF-001','DRAW-PDF-001']:
    data=(f/'samples'/(name+'.pdf')).read_bytes() if name.startswith('EST') else gz(root/'common/sources'/(name+'.pdf.gz'))
    r=pages(data)
    nums=[int(m) for m in re.findall(rb'^\s*(\d+)\s+\d+\s+image\s+',run(['pdfimages','-list','-'],data),re.M)]
    strings=run(['pdftotext','-','-'],data).split(b'\x0c')
    assert len(strings)==len(r)+1
    print(name,'page,rotation,image_count,text_present',[(i,a,nums.count(i),bool(strings[i-1].strip())) for i,a in enumerate(r,1)])
