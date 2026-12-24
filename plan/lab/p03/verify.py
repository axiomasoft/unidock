"""Offline checks from the fasynthes root. Snapshots are applied solely to temporary copies."""
import argparse, hashlib, re, sys, tempfile, subprocess, shutil, unicodedata
from pathlib import Path
from urllib.parse import unquote

root=Path.cwd()
plan=root/'plan'
hist=plan/'reviews'
sha=lambda p: hashlib.sha256(p.read_bytes()).hexdigest()

def active(p):
    return p.is_file() and not p.relative_to(plan).as_posix().startswith(('reviews/P0','lab/reviews/'))

def slug(s):
    return ''.join(c for c in s.lower() if c in '-_ ' or unicodedata.category(c)[0] in 'LMN').replace(' ','-')

def check_links():
    count=n=0
    errors=[]
    nav=[root/'README.md',root/'DECISIONS.md',*sorted((root/'docs').glob('*.md')),
         root/'research/p03-assignment.md',root/'research/gemini/README.md',
         root/'research/gemini/review/README.md']
    for p in sorted(plan.rglob('*.md'))+nav:
        if p not in nav and not active(p) and p.parent!=hist/'P04':continue
        n+=1
        doc=p.read_text()
        assert len(re.findall(r'^```',doc,re.M))%2==0,p
        for line in doc.splitlines():
            for href in re.findall(r'\[[^\]]+\]\(([^)]+)\)',line):
                if '://' in href:continue
                path,_,frag=unquote(href).partition('#')
                dst=(p.parent/path).resolve() if path else p
                count+=1
                if not dst.exists():
                    errors.append((p.name,href,'missing'))
                elif frag and dst.is_file():
                    body=dst.read_text()
                    heads=[slug(h) for h in re.findall(r'^#+ (.+)$',body,re.M)]
                    if re.fullmatch('L[0-9]+(-L[0-9]+)?',frag):
                        if not 1<=int(frag.split('-')[0][1:])<=int(frag.split('-')[-1][1:])<=len(body.splitlines()):errors.append((p.name,href,'line'))
                    elif frag not in heads: errors.append((str(p.relative_to(root)),href,'fragment'))
    print('markdown',n,'local links',count,'errors',errors)
    if errors: raise SystemExit(1)

def manifest(version):
    s=hist/version/'SHA256SUMS'
    table={f:h for h,f in (ln.split('  ',1) for ln in s.read_text().splitlines())}
    assert all(f.startswith('plan/') and '..' not in Path(f).parts for f in table)
    return table

def check_steps():
    labels={'done':'✅ Готово','current':'▶ Сейчас','todo':'☐ Далее'}
    entries=sorted(p for p in plan.glob('*.md') if p.name!='README.md')
    table=re.findall(r'^\| ([^|]+) \| \[(\d+) · [^]]+\]\(([^)]+)\)', (plan/'README.md').read_text(), re.M)
    assert entries and len(table)==len(entries), 'plan index and step count disagree'
    current=None
    for i,(p,(label,num,link)) in enumerate(zip(entries,table),1):
        m=re.fullmatch(r'(\d{2})-(done|current|todo)-[a-z0-9-]+\.md',p.name)
        assert m and not p.is_symlink() and m[1]==num==f'{i:02}' and link==p.name, p
        assert label==labels[m[2]], f'wrong index status for {p}'
        body=p.read_text()
        assert body.startswith(f'# {num} · ') and re.search(r'^- \[[x ]\] ',body,re.M),p
        if m[2]=='done':
            assert not current and not re.search(r'^- \[ \] ',body,re.M), f'unfinished step {p}'
        elif m[2]=='current':
            assert not current, 'multiple current steps'
            current=p.name
        else:
            assert current, 'missing current step'
    print('steps',len(entries),'current',current or 'all done')

def restore_p04(d):
    # Rebuild the frozen tree independently of progress edits in plan/*.md.
    now=manifest('P04')
    group=hist/'P04/REVIEW-SHA256SUMS'
    table={f:h for h,f in (ln.split('  ',1) for ln in group.read_text().splitlines())}
    patch=hist/'P04/restore-plan.patch'
    assert sha(hist/'P04/SHA256SUMS')=='5778252a9225e42a34284f7a31efebc1bdb5d7f909658556e2501b2b58dc4cf0'
    assert sha(group)=='83116f46dd686c17d7246320fab6b887913585f912f6fc79582487dc597eea4d'
    assert sha(patch)=='5c407564f26215fb8f68562cc424b164d6a8ca6fabcd6b671e5562bccf398d01'
    frozen={**now,**table}
    outputs={hist/'P04/SHA256SUMS',group,patch}
    actual={str(p.relative_to(root)) for p in plan.rglob('*') if p.is_file()
            and p not in outputs and not (p.parent==plan and p.suffix=='.md')}
    expected=set(frozen)-{'plan/README.md','plan/phases/first.md'}
    assert actual==expected,actual.symmetric_difference(expected)
    target=d/'P04'
    target.mkdir()
    for f in actual-{'plan/lab/p03/verify.py'}:
        assert not (root/f).is_symlink(),f
        (target/f).parent.mkdir(exist_ok=True,parents=True)
        shutil.copyfile(root/f,target/f)
    subprocess.run(['git','apply','--no-index','--whitespace=nowarn',patch],cwd=target,check=True)
    assert set(frozen)=={str(p.relative_to(target)) for p in target.rglob('*') if p.is_file()}
    for f,h in frozen.items():
        assert sha(target/f)==h,f
    print('P04',len(now),'reviews',len(table),'all hashes match')
    for base,digest in [
        ('P03.2','efb0ea0133dd06a38e140700f3c1107a9b0cf03939bc4d86f98d1f80891a2e8f'),
        ('P03.1/chain','402b783e2bb0ad071520ab3753554f129f44686de51cd33e66233e2b52338ae1'),
        ('P03.2/round-01/01-codex','bf8fbb8362cf21b69d9275e09041f32427327ed526c82fc536908d1c079c803d'),
        ('P03.2/round-01/02-antigravity','42b66abcb7c6637c324b627b9419ec1225fdde30a194447bbeafce595f91da38')]:
        assert sha(hist/base/'SHA256SUMS')==digest,base
        if base!='P03.2':
            for f,h in manifest(base).items():assert sha(root/f)==h,f
    print('P03.2, chain, S, R fingerprints OK')

def versions(d):
    restore_p04(d)
    src=d/"P04"
    for old,new in [('P03.2','P04'),('P03.1','P03.2'),('P03','P03.1'),('P02','P03'),('P01','P02')]:
        target=d/old
        target.mkdir()
        files=manifest(old)
        for f in files:
            (target/f).parent.mkdir(exist_ok=True,parents=True)
            if (src/f).is_file():shutil.copyfile(src/f,target/f)
        subprocess.run(['git','apply','--no-index','--whitespace=nowarn',
                        hist/old/f'{new}-to-{old}.patch'],cwd=target,check=True)
        assert set(files)=={str(p.relative_to(target)) for p in target.rglob('*') if p.is_file()}
        for f,h in files.items():assert sha(target/f)==h,f
        print(old,len(files),'all hashes match')
        if old=='P02':
            chk=hashlib.sha256(''.join(sorted(f'{h}  {f}\n' for f,h in files.items()
              if not f.startswith('plan/reviews/'))).encode()).hexdigest()
            print('P02 historical fingerprint',chk)
            assert chk=='fc994a19675c8d2cf9408a096eab4950db429fd873f63c3d69629aa352ca6ed1'
        src=target

if __name__=='__main__':
    if not __debug__: raise RuntimeError('No -O')
    cli=argparse.ArgumentParser()
    args=cli.add_mutually_exclusive_group()
    args.add_argument('--links-only',action='store_true')
    args.add_argument('--restore-to',type=Path)
    opt=cli.parse_args()
    check_steps()
    check_links()
    if not opt.links_only:
        if opt.restore_to:
            d=opt.restore_to.resolve()
            if d.is_relative_to(root):cli.error('use a new directory outside the workspace')
            d.mkdir(mode=0o700)
            versions(d)
        else:
            with tempfile.TemporaryDirectory() as tmp:versions(Path(tmp))
