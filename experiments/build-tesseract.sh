#!/usr/bin/env bash
# Prepare pinned CPU Tesseract binaries/models without legacy Darkline dependencies.
# The explicit --fetch mode is the only networked step.
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
[[ ${TMPDIR:-} == "$PWD"/tmp/fs-*/work ]] || exec python3 -B ops/scratch.py run bash experiments/build-tesseract.sh "$@"
root=$PWD
engine="$root/engines/tesseract"
mkdir -p target/e05
work="$root/target/e05"
exec 9>"$work/build.lock"
flock -n 9
cd "$work"
if [[ ${1:-} == --fetch ]]; then
    [[ $# == 1 ]]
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
    (cd "$root" && python3 -B -m adapters.ocr.engines.tess_profile --fetch)
else
    [[ $# == 0 ]]
    (cd "$root" && python3 -B -m adapters.ocr.engines.tess_profile)
fi
sha256sum --quiet -c "$engine/control.lock"
