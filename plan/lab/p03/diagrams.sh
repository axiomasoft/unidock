#!/bin/bash
set -euo pipefail
d=$(mktemp -d)
trap 'python3 -c "import shutil,sys;shutil.rmtree(sys.argv[1])" "$d"' EXIT
node -v
npm install --prefix "$d" --offline --no-save --ignore-scripts --no-audit --no-fund mermaid@11.12.0 jsdom@26.1.0
cp plan/lab/p03/diagrams.mjs "$d/"
find plan -name '*.md' ! -path 'plan/reviews/P0*/*' ! -path 'plan/lab/reviews/*' -print0 | LC_ALL=C sort -z | xargs -0 node "$d/diagrams.mjs"
