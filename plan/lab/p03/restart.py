"""E01. Generated OOXML only. A row is not a self-contained XML document."""
import hashlib
from pathlib import Path
import tempfile
import xml.etree.ElementTree as ET
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED

N=120000
NS='http://schemas.openxmlformats.org/spreadsheetml/2006/main'
PKG='http://schemas.openxmlformats.org/package/2006/relationships'
REL='http://schemas.openxmlformats.org/officeDocument/2006/relationships'
MAIN='xl/worksheets/body.xml'
ROW='{'+NS+'}row'
def member(path):
    item=ZipInfo(path)
    item.compress_type=ZIP_DEFLATED
    return item

def generate(path):
    types='application/vnd.openxmlformats-officedocument.spreadsheetml.'
    with ZipFile(path,'w') as z:
        def write(p,s): z.writestr(member(p),s.encode())
        write('[Content_Types].xml',
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            f'<Override PartName="/xl/workbook.xml" ContentType="{types}sheet.main+xml"/>'
            f'<Override PartName="/{MAIN}" ContentType="{types}worksheet+xml"/>'
            f'<Override PartName="/xl/worksheets/other.xml" ContentType="{types}worksheet+xml"/></Types>')
        write('_rels/.rels',f'<Relationships xmlns="{PKG}"><Relationship Id="root" Type="{REL}/officeDocument" Target="xl/workbook.xml"/></Relationships>')
        write('xl/workbook.xml',f'<workbook xmlns="{NS}" xmlns:r="{REL}"><sheets>'
            '<sheet name="Grid" sheetId="17" r:id="main"/><sheet name="Aux" sheetId="32" state="veryHidden" r:id="aux"/>'
            '</sheets></workbook>')
        write('xl/_rels/workbook.xml.rels',f'<Relationships xmlns="{PKG}">'
            f'<Relationship Id="main" Type="{REL}/worksheet" Target="worksheets/body.xml"/>'
            f'<Relationship Id="aux" Type="{REL}/worksheet" Target="worksheets/other.xml"/></Relationships>')
        write('xl/worksheets/other.xml',f'<worksheet xmlns="{NS}"><sheetData><row r="1"><c r="A1"><v>2</v></c></row></sheetData></worksheet>')
        with z.open(member(MAIN),'w') as out:
            out.write(f'<x:worksheet xmlns:x="{NS}"><x:sheetData>\n'.encode())
            for i in range(1,N+1):
                attr=' hidden="1"' if i==42000 else ''
                if i==1:
                    cells='<x:c r="A1" t="inlineStr"><x:is><x:t>Title</x:t></x:is></x:c>'
                else:
                    cache='' if i==89027 else '<x:v>2.500</x:v>'
                    cells=f'<x:c r="A{i}"><x:v>1.250</x:v></x:c><x:c r="F{i}"><x:f>A{i}*Aux!A1</x:f>{cache}</x:c>'
                    if i==N: cells+='<x:c r="XFD120000"><x:v>42</x:v></x:c>'
                out.write(f'<x:row r="{i}"{attr}>{cells}</x:row>\n'.encode())
            out.write(b'</x:sheetData><x:mergeCells count="1"><x:mergeCell ref="A1:F1"/></x:mergeCells></x:worksheet>')

def main():
    with tempfile.TemporaryDirectory() as d:
        path=Path(d)/'stress.xlsx'
        generate(path)
        with ZipFile(path) as z:
            wb=ET.fromstring(z.read('xl/workbook.xml'))
            assert wb.find(".//{*}sheet[@name='Aux']").get('state')=='veryHidden'
            assert 'xl/'+ET.fromstring(z.read('xl/_rels/workbook.xml.rels')).find("{*}Relationship[@Id='main']").get('Target')==MAIN
            with z.open(MAIN) as stream:
                prefix=hashlib.sha256(stream.readline())
                for i in range(1,42000): prefix.update(stream.readline())
                at=stream.tell()
                raw=stream.readline()
                assert raw.startswith(b'<x:row r="42000"')
                try: ET.fromstring(raw)
                except ET.ParseError as error: assert 'unbound prefix' in str(error)
                else: raise AssertionError('namespace lost')
            # Reopen the ZIP entry and check the raw prefix before publishing suffix rows.
            with z.open(MAIN) as stream:
                check=hashlib.sha256()
                remaining=at
                while remaining:
                    chunk=stream.read(min(remaining,65536))
                    assert chunk
                    remaining-=len(chunk)
                    check.update(chunk)
                assert check.digest()==prefix.digest()
            count=0
            merged=False
            with z.open(MAIN) as stream:
                for ev,node in ET.iterparse(stream,events=('start','end')):
                    if ev=='start' and node.tag.endswith('}sheetData'): parent=node
                    if ev!='end': continue
                    if node.tag.endswith('}mergeCell'): merged=node.get('ref')=='A1:F1'
                    if node.tag!=ROW: continue
                    count+=1
                    assert int(node.get('r'))==count
                    if count==42000: assert node.get('hidden')=='1' and node[0][0].text=='1.250'
                    if count==89027: assert node[1].find('{*}v') is None and node[1][0].text=='A89027*Aux!A1'
                    if count==N: assert node[2].get('r')=='XFD120000'
                    parent.remove(node)
                    node.clear()
            assert count==N and merged
            misses={i for i in range(1,N+1) if 42000<=i<=42080 or 89027<=i<=89040}
            assert len(misses)==95
            print('XLSX generated sha256',hashlib.sha256(path.read_bytes()).hexdigest())
            print('unbound prefix at row 42000; prefix bytes',at,'verified; replay',count,
                  'rows; hidden, veryHidden, merge, absent, XFD OK; synthetic missing',len(misses))
if __name__=='__main__':main()
