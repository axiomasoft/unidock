#!/usr/bin/env bash
# The explicit fetch mode is the only networked step. No corpus mounts or inference.
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
[[ ${TMPDIR:-} == "$PWD"/tmp/fs-*/work ]] || exec python3 -B ops/scratch.py run bash experiments/build-pdf.sh "$@"
root=$PWD
engine="$root/engines/darkline"
mkdir -p target/e05
work="$root/target/e05"
exec 9>"$work/build.lock"
flock -n 9
cd "$work"
if [[ ${1:-} == --fetch ]]; then
    [[ $# == 1 ]]
    if [[ ! -d src ]]; then
        scratch=$(mktemp -d "$TMPDIR/source-XXXXXXXX")
        (cd "$scratch" && bash "$root/plan/lab/p031/darkline/fetch.sh")
        mv "$scratch"/{repo.tar.gz,models,extra,src} .
        rmdir "$scratch"
    fi
    while read -r sha name; do
        file=${name##*/}
        if [[ ! -f $file ]]; then
            curl -fsSL --retry 2 "https://archive.ubuntu.com/ubuntu/$name" -o "$file.part"
            echo "$sha  $file.part" | sha256sum -c -
            mv "$file.part" "$file"
        fi
        echo "$sha  $file" | sha256sum -c -
        dpkg-deb -x "$file" tess
    done < "$engine/tesseract.lock"
    python3 -B "$root/experiments/pdf/tess_profile.py" --fetch
else
    [[ $# == 0 ]]
    python3 -B "$root/experiments/pdf/tess_profile.py"
fi
sha256sum --quiet -c "$engine/upstream.lock"
sha256sum --quiet -c "$engine/control.lock"
tree_sha() {
    find "$1" -type f -print0 | LC_ALL=C sort -z | xargs -0 sha256sum | sha256sum | cut -d' ' -f1
}
[[ $(tree_sha src) == 81b11ee8e0ef8262f63399468acf4cbe7d6871836d806f9a328fcd2af2d292d7 ]]
[[ $(tree_sha src/vendor) == 043fd4e77116688e174a25d8e3b50cc89aca1d037577072b090cf7cd88d90cb5 ]]
cd "$engine"
if [[ ${1:-} == --fetch ]]; then cargo fetch --locked --target x86_64-unknown-linux-gnu; fi
cargo build --target-dir "$work/build" --locked --offline -j 4
cargo tree --locked --offline -e normal >"$work/dependencies.txt"
cd "$root"
if [[ ${1:-} == --fetch ]]; then cargo fetch --locked --target x86_64-unknown-linux-gnu; fi
cargo build --target-dir target --locked --offline --example pdf
sha256sum target/e05/build/debug/fs-darkline target/debug/examples/pdf >target/e05/binaries.sha
