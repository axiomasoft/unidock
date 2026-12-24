"""Generate PDF test bytes locally. Only synthetic strings, no external inputs."""
import hashlib,sys,zlib
from pathlib import Path
from PIL import Image,ImageFont,ImageDraw
sys.dont_write_bytecode=True
sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'p03'))
from process import make_pdf
def stream(meta,data):
    return b'<< '+meta+b' /Length '+str(len(data)).encode()+b' >>\nstream\n'+data+b'\nendstream'
def pdf():
    bitmap=Image.new('L',(1200,640),255)
    pen=ImageDraw.Draw(bitmap)
    font=ImageFont.truetype('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',53)
    for i,line in enumerate(['СМЕТА 317','Кирпич   0,8 м3','Цена   1 234,56 руб.','Итого   987,65']):
        pen.text((80,45+i*135),line,fill=0,font=font)
    def text(t,y,x=12,mode=0):
        return f'BT /F 10 Tf {mode} Tr {x} {y} Td ({t}) Tj ET '
    scan='q 360 0 0 192 0 24 cm /S Do Q '
    header='Header ABCDEFGHIJKLMN'
    table=''.join(f'{x} 60 m {x} 180 l S ' for x in [20,130,220,330])
    table+=''.join(f'20 {y} m 330 {y} l S ' for y in range(60,181,30))
    for j,row in enumerate([('Item','Quantity','Price'),('Test A','0,8','1 234,56'),('Test B','3','125,00'),('Test C','7','42,00')]):
        for x,t in zip((25,135,225),row):table+=text(t,160-j*30,x)
    pages=[scan,scan+text('Stamp',224),scan+text(header[:-1],224),scan+text(header,224),
        scan+text('FAKE OCR LAYER WRONG NUMBER 8000',128,30,3),
        'q 180 0 0 96 10 60 cm /S Do Q '+text('Only small scan',220),table,'']
    objects=[b'<< /Type /Catalog /Pages 2 0 R /Names << /EmbeddedFiles << /Names [(a) 21 0 R (b) 23 0 R] >> >> /AF [25 0 R] >>',
        b'<< /Type /Pages /Count 8 /Kids ['+b' '.join(f'{5+i*2} 0 R'.encode() for i in range(len(pages)))+b'] >>',
        b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',
        stream(b'/Type /XObject /Subtype /Image /ColorSpace /DeviceGray /Width 1200 /Height 640 /BitsPerComponent 8 /Filter /FlateDecode',zlib.compress(bitmap.tobytes()))]
    for i,commands in enumerate(pages):
        objects.extend([(f'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 360 240] /Contents {6+2*i} 0 R '
            '/Resources << /Font << /F 3 0 R >> /XObject << /S 4 0 R >> >> >>').encode(),stream(b'',commands.encode())])
    assert len(objects)==20
    for i,body in enumerate((b'one',b'two',b'onlyAF')):
        spec=f'<< /Type /Filespec /F (same.txt) /UF (same.txt) /AFRelationship /Data /EF << /F {22+i*2} 0 R >> >>'
        objects.extend([spec.encode(),stream(b'/Type /EmbeddedFile /Subtype /text#2Fplain',body)])
    doc=bytearray(b'%PDF-2.0\n')
    offsets=[]
    for i,o in enumerate(objects,1):
        offsets.append(len(doc))
        doc+=f'{i} 0 obj\n'.encode()+o+b'\nendobj\n'
    end=len(doc)
    doc+=f'xref\n0 {len(objects)+1}\n0000000000 65535 f \n'.encode()
    for off in offsets:doc+=f'{off:010d} 00000 n \n'.encode()
    doc+=f'trailer << /Size {len(objects)+1} /Root 1 0 R >>\nstartxref\n{end}\n%%EOF\n'.encode()
    return doc
for name,data in [('mixed.pdf',pdf()),('long.pdf',make_pdf())]:
    Path(name).write_bytes(data)
    print(name,len(data),hashlib.sha256(data).hexdigest())
