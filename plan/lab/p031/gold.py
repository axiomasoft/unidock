"""Offline inspection, aggregate outputs only. Optional read-only Agelto checkout."""
from collections import Counter
import gzip, hashlib, json, sys
from pathlib import Path
from decimal import Decimal as D

def audit(root):
    base=root/'resources/corpus/estimates'
    raw=(base/'manifest.json').read_bytes()
    manifest=json.loads(raw)['fixtures']
    print('manifest',hashlib.sha256(raw).hexdigest())
    # Match by bytes, not by the often different paths in the source inventory.
    sources=Counter()
    for path in (base/'sources').glob('*.gz'):
        if path.is_file() and not path.is_symlink() and not path.name.startswith('.'):
            with gzip.open(path,'rb') as handle:
                content=handle.read(64*1024*1024+1)
                assert len(content)<=64*1024*1024
                sources[hashlib.sha256(content).hexdigest(),len(content)]+=1
    print('sources gunzip unique hash+length',len(sources))
    print('provenance, is_verified, has_gold',sorted(Counter(
        (x['gold_source'],x['is_verified'],bool(x['gold_path'])) for x in manifest).items()))
    for label,fixtures in [('manifest',manifest),('gold',[x for x in manifest if x['gold_path']]),
                            ('gold verified',[x for x in manifest if x['gold_path'] and x['is_verified']])]:
        print(label,len(fixtures),'hashes',len({x['sha256'] for x in fixtures}),
              'matching source hash+length',sum((x['sha256'],x['size_bytes']) in sources for x in fixtures),
              'clusters',len({x['cluster_id'] for x in fixtures}),'formats',sorted(Counter(
              x['source_format'] for x in fixtures).items()))
        if label=='manifest':continue
        rowtypes=Counter()
        fields=Counter()
        items=Counter()
        total=docs=empty=mismatches=0
        for x in fixtures:
            path=(root/x['gold_path']).resolve()
            assert path.is_relative_to((base/'gold').resolve())
            gold=json.loads(path.read_bytes(),parse_float=D)['estimates']
            docs+=len(gold)
            rows=[r for e in gold for r in e['rows']]
            mismatches+=int(len(rows)!=x['expected_rows'] or len(gold)!=x['expected_estimates'])
            empty+=int(not rows)
            total+=len(rows)
            for row in rows:
                rowtypes.update([row.get('row_type')])
                facts=[k for k in ('name','unit','quantity','unit_price_curr','total_price_curr',
                    'source_position_number') if row.get(k) not in (None,'')]
                fields.update(facts)
                if row['row_type']=='item':items.update(facts)
        print('estimates',docs,'rows',total,'empty cases',empty,'manifest count mismatch',mismatches)
        print('row types',rowtypes,'non-null nonempty',fields)
        print('items only',items)

def demo():
    # Address is an immutable reference. Reusing an address does not match two rows.
    truth={'a':D('100.00'),'b':D('200.00')}
    for code,values,expected in [('ok',[('b','200'),('a','100.0')],(2,0,0)),
            ('swap',[('b','100'),('a','200')],(0,2,2)),
            ('duplicate',[('a','100'),('a','100'),('b','200')],(2,1,0)),
            ('no-result',[],(0,0,2))]:
        found=Counter((k,D(v)) for k,v in values)
        common=found & Counter(truth.items())
        tp=common.total()
        result=(tp,len(values)-tp,len(truth)-tp)
        assert result==expected
        print(code,'rows',len(values),'sum matches',sum(D(v) for _,v in values)==sum(truth.values()),
              'TP FP FN',result)
if __name__=='__main__':
    if not __debug__:raise RuntimeError('No -O')
    if len(sys.argv)>1:audit(Path(sys.argv[1]).resolve())
    demo()
