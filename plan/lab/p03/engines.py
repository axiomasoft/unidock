"""Pinned development fixtures only. Byte cuts isolate compression overhead, not final row boundaries."""
from pathlib import Path
import tempfile,hashlib,subprocess,gzip,json,sys
sys.dont_write_bytecode=True
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from corpus import PIN

root=Path(sys.argv[1]).resolve()
manifest=(root/'manifest.json').read_bytes()
assert hashlib.sha256(manifest).hexdigest()==PIN
with tempfile.TemporaryDirectory() as d:
    p=Path(d)
    for x in json.loads(manifest)['fixtures']:
        if x['code'] not in ['MIX-XLSX-001','RATE-XLSX-001','SPEC-XLSX-002']: continue
        file=(root/x['source_path']).resolve()
        assert file.is_relative_to(root)
        with gzip.open(file) as s: data=s.read(x['size_bytes']+1)
        assert hashlib.sha256(data).hexdigest()==x['sha256']
        (p/(x['code']+'.xlsx')).write_bytes(data)
    with (p/'rows').open('wb') as out:
        for i in range(1,120001):
            out.write(('{"row":%d,"v":"%d.250","formula":"D%d*E%d"}\n'%(i,i%337,i,i)).encode())
    (p/'Cargo.toml').write_text("""[package]
name="engine-probe"
version="0.0.0"
edition="2024"
[dependencies]
calamine="=0.40.0"
zstd="=0.13.6"
""")
    (p/'src').mkdir()
    (p/'src/main.rs').write_bytes(Path(__file__).with_suffix('.rs').read_bytes())
    subprocess.run(['cargo','+1.99.1','run','--quiet','--offline'],cwd=p,check=True)
