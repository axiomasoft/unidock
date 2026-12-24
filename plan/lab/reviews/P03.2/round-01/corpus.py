"""Read-only narrow local audit. Nothing from a document may be printed verbatim."""
import collections, gzip, hashlib, io, json, re, struct, subprocess, tempfile, zipfile
from pathlib import Path
import xml.etree.ElementTree as ET
import xlrd
from PIL import Image
root=Path('/input')
c=root/'resources/corpus'
d=c/'estimates'
def run(cmd,b):
    return subprocess.run(cmd.split(),input=b,capture_output=True,timeout=22,check=True).stdout
def read(p):
    assert not p.is_symlink() and p.resolve().is_relative_to(c)
    with (gzip.open(p) if p.suffix=='.gz' else p.open('rb')) as f:
        b=f.read(64*1024*1024+1)
        assert len(b)<=64*1024*1024
        return b
def get(path,x):
    files=list((path/'sources').glob(x['code']+'*.gz'))
    assert len(files)==1
    b=read(files[0])
    assert (hashlib.sha256(b).hexdigest(),len(b))==(x['sha256'],x['size_bytes'])
    return b
def osd(b):
    r=subprocess.run(['tesseract','stdin','stdout','--psm','0','--dpi','150'],input=b,capture_output=True,timeout=20)
    m=re.search(rb'Rotate: (0|90|180|270)\s+Orientation confidence: ([0-9.]+)',r.stdout)
    return (int(m[1]),float(m[2])) if m else (-1,0.)
def words(b):
    rows=run('tesseract stdin stdout -l rus --psm 6 --dpi 150 tsv',b).splitlines()
    return sum(len(x)==12 and x[0]==b'5' and float(x[10])>=60 and len(re.findall('[а-яА-Я]',x[11].decode()))>=3
               for x in (r.split(b'\t') for r in rows))
def pdf(b):
    texts=run('pdftotext - -',b).split(b'\x0c')[:-1]
    rot=list(map(int,re.findall(rb'^Page\s+\d+ rot:\s+(-?\d+)',run('pdfinfo -f 1 -l 100 -',b),re.M)))
    assert len(rot)==len(texts)
    imgs=collections.Counter()
    for line in run('pdfimages -list -',b).splitlines()[2:]:
        a=line.split()
        if a[2]==b'image' and int(a[3])*int(a[4])>=300000:imgs[int(a[0])]+=1
    print('pages/native_nonempty/large_images/large_pages/with_native',len(rot),sum(bool(t.strip()) for t in texts),
          sum(imgs.values()),len(imgs),sum(bool(texts[i-1].strip()) for i in imgs))
    for i,angle in enumerate(rot,1):
        pg=run(f'pdftoppm -f {i} -l {i} -singlefile -scale-to 1800 -gray -',b)
        a,score=osd(pg)
        raw=collections.Counter()
        if imgs[i]:
            with tempfile.TemporaryDirectory() as td:
                run(f'pdfimages -f {i} -l {i} -png - {td}/i',b)
                for p in Path(td).glob('*.png'):
                    with Image.open(p) as im:
                        if im.width*im.height<300000:continue
                        im.thumbnail((1800,1800))
                        buf=io.BytesIO()
                        im.convert('L').save(buf,format='PPM')
                        raw[osd(buf.getvalue())[0]]+=1
        counts=[]
        if i==1 or angle or a>0 or any(k>0 for k in raw):
            for deg in (0,90,180,270):
                im=Image.open(io.BytesIO(pg)).rotate(-deg,expand=True)
                buf=io.BytesIO()
                im.save(buf,format='PPM')
                counts.append(words(buf.getvalue()))
        print('p/rotate/display_cw/score/raw_cw_counts/word_votes',i,angle,a,score,sorted(raw.items()),counts)
def office(b,t):
    with zipfile.ZipFile(io.BytesIO(b)) as z:
        assert sum(p.file_size for p in z.infolist())<96*1024**2
        if t=='docx':
            w=ET.fromstring(z.read('word/document.xml'))
            print('tables/rows/page_breaks/rendered_breaks/repeat_headers',len(w.findall('.//{*}tbl')),len(w.findall('.//{*}tr')),
                 sum('page' in el.attrib.values() for el in w.findall('.//{*}br')),len(w.findall('.//{*}lastRenderedPageBreak')),len(w.findall('.//{*}tblHeader')))
            return
        sheets=ET.fromstring(z.read('xl/workbook.xml')).findall('.//{*}sheet')
        n=collections.Counter()
        n['hiddenSheets']=sum(x.get('state','visible')!='visible' for x in sheets)
        for p in z.infolist():
            if not re.fullmatch('xl/worksheets/[^/]+.xml',p.filename):continue
            w=ET.fromstring(z.read(p))
            n['sheets']+=1
            n['merge']+=len(w.findall('.//{*}mergeCell'))
            for tag in ('row','col'):
                n[tag]+=sum(r.get('hidden') in ('1','true') for r in w.findall('.//{*}'+tag))
            for cell in w.findall('.//{*}c'):
                f,v=cell.find('{*}f'),cell.find('{*}v')
                if f is not None:
                    n['formula']+=1
                    n['absent' if v is None else 'empty' if not v.text else 'error' if cell.get('t')=='e' else 'present']+=1
                    n['shared']+=f.get('t')=='shared'
                if v is not None and cell.get('t','n')=='n' and re.search(r'\.\d*0$',v.text or ''):n['scale']+=1
        assert n['sheets']==len(sheets)
        print('sheets/hiddenSheets/hiddenRows/hiddenColSpans/merge/formula/shared/absent/empty/error/present/trailingZero',
              *(n[k] for k in 'sheets hiddenSheets row col merge formula shared absent empty error present scale'.split()))
def biff(b):
    assert b.startswith(b'\xd0\xcf')
    log=io.StringIO()
    wb=xlrd.open_workbook(file_contents=b,formatting_info=True,logfile=log)
    s=wb.sheets()
    ole=xlrd.compdoc.CompDoc(b,logfile=log)
    data=ole.get_named_stream('Workbook') or ole.get_named_stream('Book')
    off=count=0
    while off+4<=len(data):
        code,size=struct.unpack_from('<HH',data,off)
        if code==0 and size==0:break
        assert code!=0x2f and off+4+size<=len(data)
        count+=code in (6,0x206,0x406)
        off+=4+size
    print('BIFF/sheets/hiddenSheets/hiddenRows/hiddenCols/merge/formulaRecords',wb.biff_version,len(s),sum(bool(x.visibility) for x in s),
          sum(bool(i.hidden) for x in s for i in x.rowinfo_map.values()),sum(bool(i.hidden) for x in s for i in x.colinfo_map.values()),
          sum(len(x.merged_cells) for x in s),count)
def audit():
    assert __debug__
    for name,l,h,terms in [
      ('ExpandArchiveEntryAction',38,121,'parent ordinal blob path'),
      ('StoredDocumentWriter',117,145,'transaction lock parent current version budget throw'),
      ('DocumentVersionRepository',104,113,'parent path ordinal blob throw return'),
      ('DocumentVersionRepository',114,116,'current blob === return'),
      ('ArchiveEntryRepository',101,107,'parent version order ordinal'),
      ('SourceVisibility',18,44,'depth parent version return'),
      ('PageBatchOcr',1,378,'batch page rotation'),
      ('PdfPageGeometry',1,222,'page rotation'),
      ('FlowTableGeometry',1,414,'page'),
      ('XlsxCellIndex',1,9999,'crc'),
      ('DocumentIrRepository',1,9999,'version')]:
        p,=list((root/'app').rglob(name+'.php'))
        s='\n'.join(p.read_text().splitlines()[l-1:h]).lower()
        print('static',name,l,h,*(int(k in s) for k in terms.split()))
    s=(root/'tools/estimates-kit/src/excel_prepare.rs').read_text().lower()
    print('static spreadsheet by_index/merge/trim/formula/hidden',*(int(k in s) for k in 'by_index merge trim formula hidden'.split()))
    s=(root/'docs/dev/corpus-discovery.md').read_text().splitlines()[77].replace(' ','')
    print('historical rotation counts present',int(all(k in s for k in ('519','5045','270','21'))))
    for path in (d,c/'common'):
        print('counts manifest/samples(pdf,xlsx)/sources.gz',len(json.loads(read(path/'manifest.json'))['fixtures']),
              *(len(list((path/'samples').rglob('*.'+e))) for e in ('pdf','xlsx')),len(list((path/'sources').glob('*.gz'))))
    print('other local files of target types',sum(p.is_file() and p.suffix.lower() in {'.pdf','.xls','.xlsx','.docx','.gz'}
          and not {'common','estimates'}.intersection(p.parts) for p in c.rglob('*')))
    raw=read(d/'manifest.json')
    assert hashlib.sha256(raw).hexdigest()=='6e36a31e16a61d4ff9ec2a3a75e7d570d1a9396b116768726abc3eba6885ae6f'
    a=json.loads(raw)['fixtures']
    seen=set()
    clusters=set()
    for t,idx in [('xlsx',[8,0,13]),('xls',[0,6]),('docx',[0]),('pdf',[1,2,4,7])]:
        group=sorted((x for x in a if x['source_format']==t),key=lambda x:x['code'])
        for j,i in enumerate(idx,1):
            x=group[i]
            b=get(d,x)
            seen.add(hashlib.sha256(b).digest())
            clusters.add(x['cluster_id'])
            print(t,j,'gold/syntheticTag/derivedTag/multi',bool(x['gold_path']),'synth' in str(x).lower(),'derived' in str(x).lower(),(x.get('expected_estimates') or 0)>1)
            if t=='pdf':pdf(b)
            elif t=='xls':biff(b)
            else:office(b,t)
    for k in ('EST-PDF-PILOT-001','DRAW-PDF-001'):
        path=c/'common'
        print(k)
        b=read(d/'samples'/(k+'.pdf')) if k.startswith('EST') else get(path,next(x for x in json.loads(read(path/'manifest.json'))['fixtures'] if x['code']==k))
        seen.add(hashlib.sha256(b).digest())
        pdf(b)
    print('unique bytes / clusters in estimates subset',len(seen),len(clusters))
if __name__=='__main__':
    try:audit()
    except Exception as e:
        tb=e.__traceback__
        while tb.tb_next and tb.tb_next.tb_frame.f_code.co_filename==__file__:tb=tb.tb_next
        print('aborted',type(e).__name__,tb.tb_lineno)
        raise SystemExit(1)
