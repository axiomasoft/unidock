"""Additional discriminating checks on the same fixtures, no extra files or output strings."""
from corpus import *
import posixpath

def fixture(t,i):
    a=json.loads(read(d/'manifest.json'))['fixtures']
    x=sorted((x for x in a if x['source_format']==t),key=lambda x:x['code'])[i]
    return get(d,x)
def book(i):
    # Relate every sheet through OPC, test independent title evidence and shared formula links.
    with zipfile.ZipFile(io.BytesIO(fixture('xlsx',i))) as z:
        def xml(p):return ET.fromstring(z.read(p))
        rels={r.get('Id'):posixpath.normpath(posixpath.join('xl',r.get('Target'))).lstrip('/')
              for r in xml('xl/_rels/workbook.xml.rels') if r.get('TargetMode')!='External'}
        sst=[''.join(t.text or '' for t in s.iterfind('.//{*}t')) for s in xml('xl/sharedStrings.xml')] if 'xl/sharedStrings.xml' in z.namelist() else []
        counts=collections.Counter()
        for sheet in xml('xl/workbook.xml').findall('.//{*}sheet'):
            uri=rels[next(v for k,v in sheet.attrib.items() if k.endswith('}id'))]
            assert uri.startswith('xl/worksheets/')
            counts['resolved']+=1
            w=xml(uri)
            title=False
            masters=collections.Counter()
            followers=[]
            for cell in w.findall('.//{*}c'):
                f,v=cell.find('{*}f'),cell.findtext('{*}v')
                value=sst[int(v)] if cell.get('t')=='s' else ''.join(cell.itertext())
                if re.search('локальн.{0,12}смет',value,re.I):title=True
                if f is None:continue
                if f.get('t')=='shared':
                    if f.text:masters[f.get('si')]+=1
                    else:followers.append(f.get('si'))
                if cell.get('t')=='e' and not v:counts['emptyError']+=1
                if not v and f.get('t')=='shared':counts['sharedEmpty']+=1
            counts.update(dict(title=int(title),groups=len(masters),followers=len(followers),
                               ambiguous=sum(masters[k]!=1 for k in followers)))
        print('xlsx',1 if i==8 else 2,'resolved/titleSheets/groups/followers/unresolved/sharedEmpty/emptyError',
              *(counts[k] for k in 'resolved title groups followers ambiguous sharedEmpty emptyError'.split()))
def layers():
    b=fixture('pdf',4)
    for i in [1,2]:
        args=f'-f {i} -l {i}'
        rows=run(f'pdfimages {args} -list -',b).splitlines()[2:]
        with tempfile.TemporaryDirectory() as td:
            run(f'pdfimages {args} -png - {td}/i',b)
            images=sorted(Path(td).glob('*.png'))
            assert len(images)==len(rows)
            for row,p in zip(rows,images):
                a=row.split()
                im=Image.open(p)
                assert im.size==(int(a[3]),int(a[4]))
                im.thumbnail((1800,1800))
                buf=io.BytesIO()
                im.convert('L').save(buf,format='PPM')
                print('pdf3 page/isMask/cw/score',i,a[2]==b'mask',*osd(buf.getvalue()))
def static():
    # Predicate locations only, corroborating the interpretation in D18.
    for name,pairs in [
      ('ExpandArchiveEntryAction',{59:'hash sha',61:'stream hash',76:'put blob',81:'return write',83:'parent version',84:'path',85:'ordinal'}),
      ('StoredDocumentWriter',{117:'transaction',118:'lock',125:'parent version current !==',127:'throw',136:'budget',137:'throw'}),
      ('DocumentVersionRepository',{105:'parent version path',107:'ordinal blob !==',108:'throw',111:'return',114:'current blob ===',115:'return current'}),
      ('ArchiveEntryRepository',{106:'parent version',107:'order ordinal'}),
      ('SourceVisibility',{21:'depth',35:'parent version',42:'return'}),
      ('FlowTableGeometry',{100:'поворот'})]:
        lines=next((root/'app').rglob(name+'.php')).read_text().lower().splitlines()
        assert all(all(term in lines[i-1] for term in words.split()) for i,words in pairs.items())
        print('line predicates',name,len(pairs))
if __name__=='__main__':
    assert __debug__
    static()
    book(8)
    book(0)
    layers()
