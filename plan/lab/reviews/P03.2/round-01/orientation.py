"""Known synthetic pixels only. Angles clockwise except PIL.rotate, all boxes on pixel edges."""
import math,io,zlib,subprocess,time,json
from PIL import Image,ImageDraw,ImageFont,ImageChops,ImageOps
DPI=173
W,H=443,293
X,Y=11,17
N=400
slots=[(22,126,180),(258,32,180)]
digits=['371425','854123']
angles=(0,90,180,270)
def tile(i,angle,skew,loss=False):
    im=Image.new('L',(N,N),255)
    num=im.copy()
    font='/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf'
    ImageDraw.Draw(im).text((200,138),'TOTAL',0,ImageFont.truetype(font,51),anchor='mm')
    ImageDraw.Draw(num).text((200,233),digits[i],0,ImageFont.truetype(font,67),anchor='mm')
    def transform(x):
        return x.rotate(-angle-skew,resample=Image.Resampling.BICUBIC,fillcolor=255)
    # Independent ink mask made before insertion, no OCR or page matrices.
    mask=transform(num).point(lambda x:255 if x<128 else 0)
    return transform(ImageChops.darker(im,num)),mask
def stream(data,attrs=''):
    return ('<< '+attrs+' /Length '+str(len(data))+' >>\nstream\n').encode()+data+b'\nendstream'
def build(rot,placement,pixels,skew,invisible):
    content=''
    images=[]
    truth=[]
    regions=[]
    for i,angle in enumerate(pixels):
        im,mask=tile(i,angle,skew)
        x,y,n=slots[i]
        # Independent source polygon envelope in PDF points, from the digit-only mask.
        l,t,r,b=mask.rotate(-placement).getbbox()
        truth.append((x+n*l/N,y+n*(N-b)/N,x+n*r/N,y+n*(N-t)/N))
        regions.append((x,y,x+n,y+n))
        images.append(stream(zlib.compress(im.tobytes()),f'/Type /XObject /Subtype /Image /Width {N} /Height {N} /ColorSpace /DeviceGray /BitsPerComponent 8 /Filter /FlateDecode'))
        c={0:(n,0,0,n,x,y),90:(0,-n,n,0,x,y+n),180:(-n,0,0,-n,x+n,y+n),270:(0,n,-n,0,x+n,y)}[placement]
        content+='q '+' '.join(map(str,c))+f' cm /I{i} Do Q\n'
    if invisible:content+='BT /F 26 Tf 3 Tr 45 196 Td (999999) Tj ET'
    page=f'''<< /Type /Page /Parent 2 0 R /MediaBox [0 0 480 338] /CropBox [{X} {Y} {X+W} {Y+H}] /Rotate {rot}
    /Resources << /XObject << /I0 6 0 R /I1 7 0 R >> /Font << /F 4 0 R >> >> /Contents 5 0 R >>'''
    out=bytearray(b'%PDF-1.6\n')
    offsets=[]
    for rec in [b'<< /Type /Catalog /Pages 2 0 R >>',b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',page.encode(),
                b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',stream(content.encode()),*images]:
        offsets.append(len(out))
        out+=f'{len(offsets)} 0 obj\n'.encode()+rec+b'\nendobj\n'
    end=len(out)
    out+=b'xref\n0 8\n0000000000 65535 f \n'+b''.join(b'%010d 00000 n \n'%n for n in offsets)
    out+=b'trailer << /Size 8 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n'%end
    def pop(args):return subprocess.run(args.split(),input=out,capture_output=True,check=True,timeout=10).stdout
    assert (b'999999' in pop('pdftotext - -'))==invisible
    raster=pop(f'pdftoppm -singlefile -cropbox -gray -r {DPI} -')
    return Image.open(io.BytesIO(raster)).copy(),truth,regions
# (a,b,c,d,e,f) maps x,y to ax+cy+e, bx+dy+f.
def pt(m,p):
    a,b,c,d,e,f=m
    x,y=p
    return a*x+c*y+e,b*x+d*y+f
def chain(*ms):
    a,b,c,d,e,f=ms[0]
    for g,h,i,j,k,l in ms[1:]:
        a,b,c,d,e,f=g*a+i*b,h*a+j*b,g*c+i*d,h*c+j*d,g*e+i*f+k,h*e+j*f+l
    return a,b,c,d,e,f
def inv(m):
    a,b,c,d,e,f=m
    q=a*d-b*c
    assert abs(q)>1e-8
    return d/q,-b/q,-c/q,a/q,(c*f-d*e)/q,(b*e-a*f)/q
def move(x,y):return 1,0,0,1,x,y
def scale(x,y):return x,0,0,y,0,0
def turn(deg,size,out):
    a=math.radians(deg)
    c,s=math.cos(a),math.sin(a)
    return chain(move(-size[0]/2,-size[1]/2),(c,s,-s,c,0,0),move(out[0]/2,out[1]/2))
def corners(r):
    l,t,w,h=r
    return [(l,t),(l,h),(w,h),(w,t)]
def box(m,r):
    x,y=zip(*(pt(m,p) for p in corners(r)))
    return min(x),min(y),max(x),max(y)
def overlap(a,b):
    def area(r):return max(0,r[2]-r[0])*max(0,r[3]-r[1])
    i=area((max(a[0],b[0]),max(a[1],b[1]),min(a[2],b[2]),min(a[3],b[3])))
    return i/(area(a)+area(b)-i)
def page(rot,im):
    w,h=(H,W) if rot%180 else (W,H)
    return chain((1,0,0,-1,-X,H+Y),turn(rot,(W,H),(w,h)),scale(im.width/w,im.height/h))
def ocr(im):
    buf=io.BytesIO()
    im.save(buf,format='PPM')
    rows=subprocess.run('tesseract stdin stdout --dpi 173 -l eng --psm 6 tsv'.split(),
          input=buf.getvalue(),capture_output=True,check=True,timeout=10).stdout.splitlines()
    labels=0
    tokens=[]
    for line in rows:
        a=line.split(b'\t')
        if a[0]!=b'5' or len(a)!=12:continue
        l,t,w,h=map(int,a[6:10])
        word=a[11].strip()
        labels+=word==b'TOTAL' and w>h
        if word.isdigit():tokens.append((word.decode(),(l,t,l+w,t+h)))
    return labels,tokens
def select(im,m,roi,skew,force=None):
    before=time.monotonic()
    size=im.size
    crop=im.crop(roi)
    step=chain(m,move(-roi[0],-roi[1]))
    runs=[]
    for a in angles if force is None else [force]:
        oriented=crop.rotate(-a,expand=True)
        upright=oriented.rotate(skew,resample=Image.Resampling.BICUBIC,expand=True,fillcolor=255)
        new=tuple(round(n*.87) for n in upright.size)
        small=upright.resize(new,Image.Resampling.LANCZOS)
        padded=ImageOps.expand(small,border=(13,9,17,11),fill=255)
        mat=chain(step,turn(a,crop.size,oriented.size),turn(-skew,oriented.size,upright.size),
                  scale(new[0]/upright.width,new[1]/upright.height),move(13,9))
        score,tokens=ocr(padded)
        runs.append((score,a,tokens,mat,padded.width*padded.height))
    best=max(runs,key=lambda r:r[0])
    scores=[r[0] for r in runs]
    amb=best[0]==0 or scores.count(best[0])>1
    _,a,tokens,fwd,_=best
    back=inv(fwd)
    data=dict(crop=roi,cw=a,votes=scores,ambiguous=amb,
              forward=fwd,inverse=back,pixels=sum(r[4] for r in runs),ms=round(1000*(time.monotonic()-before)))
    return data,[(value,box(back,r)) for value,r in tokens]
def run(name,rot=0,ctm=0,pix=(0,0),skew=0,hidden=False):
    im,truth,regions=build(rot,ctm,pix,skew,hidden)
    m=page(rot,im)
    print(json.dumps(dict(case=name,size=im.size,rotate=rot,ctm=ctm,pixelsCW=pix,skew=skew,falseNative=hidden,page=m,ink=truth)))
    strategies=['page','regions']
    if name=='rotate90':strategies+=['double']
    if name=='base':strategies+=['clipped','bad-address']
    for mode in strategies:
        logs=[]
        results=[]
        err=0
        for region in regions if mode in ('regions','clipped') else [(X,Y,X+W,Y+H)]:
            l,t,r,b=box(m,region)
            if mode=='clipped' and not logs:b=t+.45*(b-t)
            roi=(max(0,math.floor(l)),max(0,math.floor(t)),min(im.width,math.ceil(r)),min(im.height,math.ceil(b)))
            log,tokens=select(im,m,roi,skew,rot if mode=='double' else None)
            for p in corners(region):
                err=max(err,math.dist(pt(m,p),pt(m,pt(log['inverse'],pt(log['forward'],p)))))
            logs.append(log)
            results.extend(tokens)
        assert err<1e-6
        if mode=='bad-address':results=[(v,box(move(0,55),r)) for v,r in results]
        # Attribute by physical slot, never match by target number.
        exact=hit=joint=correct=miss=extras=0
        ious=[]
        for i,slot in enumerate(regions):
            items=[(s,r) for s,r in results if overlap(r,slot)>0]
            miss+=not items
            if len(items)!=1:continue
            val,rect=items[0]
            v=overlap(rect,truth[i])
            ious.append(round(v,3))
            hit+=v>=.65
            exact+=val==digits[i]
            joint+=val==digits[i] and v>=.65
            if len(val)==6:correct+=sum(a==b for a,b in zip(val,digits[i]))
        extras=len(results)-(2-miss)
        print(json.dumps(dict(mode=mode,attempts=logs,roundtripPx=err,digit12=correct,exact2=exact,hit2=hit,joint2=joint,
                              missing=miss,extra=extras,iou=ious)))
        if mode=='bad-address':assert exact==2 and hit==0
        if mode=='clipped':assert miss>=1
if __name__=='__main__':
    assert __debug__
    run('base')
    for deg in angles[1:]:
        run('rotate'+str(deg),rot=deg)
        run('placement'+str(deg),ctm=deg)
        run('inside'+str(deg),pix=(deg,deg))
    run('mixed',pix=(0,90))
    run('opposed',pix=(0,180))
    run('cancel',rot=270,ctm=90)
    run('hidden',hidden=True)
    run('deskew',rot=90,ctm=180,pix=(0,90),skew=2.5,hidden=True)
