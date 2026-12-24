#!/bin/bash
set -euo pipefail
export RUSTUP_TOOLCHAIN=1.99.1
lab=$(dirname "$(realpath "$0")")
rustc --version
sha256sum repo.tar.gz models/*/* extra/eslav*/* /usr/share/fonts/truetype/dejavu/DejaVuSans.ttf
python3 -c 'import PIL;print("Pillow",PIL.__version__)'
python3 "$lab/fixtures.py"
(cd probe; cargo build -q --locked --offline -j 4)
python3 - <<'PY'
import tomllib
from pathlib import Path
src=tomllib.loads(Path('src/Cargo.lock').read_text())
dst=tomllib.loads(Path('probe/Cargo.lock').read_text())
k=lambda p:(p['name'],p['version'],p.get('checksum'))
print('workspace members',len(tomllib.loads(Path('src/Cargo.toml').read_text())['workspace']['members']))
print('probe lock packages',len(dst['package']),'delta from source',sorted(set(map(k,dst['package']))-set(map(k,src['package']))))
print('path deps',sorted(x['name'] for x in dst['package'] if 'source' not in x))
PY
RAYON_NUM_THREADS=3 timeout 120 probe/target/debug/fs-test
(cd probe; cargo tree --locked --offline --prefix none --edges normal 2>/dev/null | cut -d' ' -f1 | LC_ALL=C sort -u | grep '^reader-')
(cd probe; cargo tree --locked --offline -i ureq 2>/dev/null | cut -d'(' -f1 | sed 's/ *$//')
