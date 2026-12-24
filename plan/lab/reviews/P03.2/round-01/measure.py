"""Recompute the aggregate table and check the raster independently of algebraic inversion."""
from orientation import *
from pathlib import Path
from collections import defaultdict
groups=defaultdict(list)
records={}
for line in Path(__file__).with_name('orientation.jsonl').read_text().splitlines():
    row=json.loads(line)
    if 'case' in row:
        meta=row
        records[meta['case']]=row
        continue
    if row['mode'] in ('regions','page'):
        key='mixed' if meta['pixelsCW'][0]!=meta['pixelsCW'][1] else 'uniform'
        groups[key,row['mode']].append(row)
        assert all(abs(n)<1e-6 for n in [row['roundtripPx']])
        for a in row['attempts']:
            if not a['ambiguous']:
                i=row['attempts'].index(a)
                assert (a['cw']+meta['pixelsCW'][i]+meta['rotate']+meta['ctm'])%360==0
    else:groups['negative',row['mode']].append(row)
assert len(records)==15
for key,rows in sorted(groups.items()):
    a=[attempt for row in rows for attempt in row['attempts']]
    print(*key,'cases/digits/exact/hit/joint/missing/extra',len(rows),
          *(sum(row[k] for row in rows) for k in ('digit12','exact2','hit2','joint2','missing','extra')),
          'ambiguous/calls/pixels/ms',sum(x['ambiguous'] for x in a),sum(len(x['votes']) for x in a),
          sum(x['pixels'] for x in a),sum(x['ms'] for x in a))
print('max algebraic error px',max(x['roundtripPx'] for rs in groups.values() for x in rs))
# Digit mask vs actual render. Pad by 10 px to capture register shifts, exclude the label.
deltas=[]
nominal=[]
for key,meta in records.items():
    img,truth,_=build(meta['rotate'],meta['ctm'],meta['pixelsCW'],meta['skew'],meta['falseNative'])
    assert truth==[tuple(x) for x in meta['ink']]
    for region in truth:
        predicted=box(meta['page'],region)
        l,t,r,b=predicted
        outer=(math.floor(l)-10,math.floor(t)-10,math.ceil(r)+10,math.ceil(b)+10)
        mask=img.crop(outer).point(lambda x:255 if x<128 else 0)
        observed=box(move(*outer[:2]),mask.getbbox())
        assert overlap(observed,predicted)>.75
        error=max(abs(a-b) for a,b in zip(predicted,observed))
        deltas.append(error)
        w,h=(H,W) if meta['rotate']%180 else (W,H)
        exact=chain(meta['page'],scale(w*DPI/(72*img.width),h*DPI/(72*img.height)))
        nominal.append(max(abs(a-b) for a,b in zip(box(exact,region),observed)))
        if error>1:print('edge above 1px',key,truth.index(region),round(error,3))
print('ink boxes/above 1px/max edge delta px',len(deltas),sum(x>1 for x in deltas),round(max(deltas),3))
print('nominal DPI above 1px/max edge delta px',sum(x>1 for x in nominal),round(max(nominal),3))
# Grant covers first slot only. Crop planning happens before OCR or model invocation.
meta=records['base']
a,b=[box(meta['page'],(x,y,x+n,y+n)) for x,y,n in slots]
for growth in (0,32,180):
    crop=tuple(v+growth*d for v,d in zip(a,(-1,-1,1,1)))
    neighbor=overlap(crop,b)>0
    print('growth px',growth,'outside grant',growth>0,'intersects neighbor',neighbor)
    assert neighbor==(growth==180)
