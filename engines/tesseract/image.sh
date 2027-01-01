#!/usr/bin/env bash
# Explicit network preparation and reproducible offline assembly (Linux x86_64).
set -euo pipefail
cd "$(dirname "$0")/../.."
[[ ${TMPDIR:-} == "$PWD"/tmp/fs-*/work ]] || exec python3 -B ops/scratch.py run bash engines/tesseract/image.sh "$@"
[[ $(uname -m) == x86_64 ]]
umask 022
engine=$PWD/engines/tesseract
cache=$PWD/target/ocr-cpu
dockerfile=deploy/Dockerfile.ocr-cpu
base=$(awk '/^FROM /{ print $2; exit }' "$dockerfile")
export UNIDOCK_MODELS_DIR="$PWD/target/models" FS_TESSERACT_PROFILE=best

fetch() {
    docker pull "$base"
    bash engines/tesseract/build.sh --fetch
    mkdir -p "$cache/deb" "$cache/wheels"
    while read -r sha url; do
        file="$cache/deb/${url##*/}"
        if [[ ! -f $file ]]; then
            curl -q --proto '=https' --retry 2 -fsS --max-time 120 "$url" -o "$TMPDIR/download.deb"
            echo "$sha  $TMPDIR/download.deb" | sha256sum --quiet -c -
            mv "$TMPDIR/download.deb" "$file"
        fi
        echo "$sha  $file" | sha256sum --quiet -c -
    done < "$engine/runtime.lock"
    docker run --pull=never --rm --user "$(id -u):$(id -g)" --cap-drop=ALL --security-opt=no-new-privileges:true \
        -v "$engine/wheels.lock:/wheels.lock:ro" -v "$cache/wheels:/wheels" \
        "$base" python3 -m pip --disable-pip-version-check download --only-binary=:all: \
        --no-cache-dir --require-hashes -r /wheels.lock --dest /wheels
}

case ${1:-} in
    --fetch) [[ $# == 1 ]]; fetch; exit ;;
    "") [[ $# == 0 ]] ;;
    *) echo "usage: $0 [--fetch]" >&2; exit 2 ;;
esac
docker image inspect "$base" >/dev/null
cargo build --target-dir target --locked --offline --release -p unidock-pdf-render-worker
python3 -B -m adapters.ocr.engines.tess_profile
sha256sum --quiet -c engines/ocr/method.lock
stage=$(mktemp -d "$TMPDIR"/ocr-XXXXXXXX)
root=$stage/runtime
app=$root/opt/unidock
models=$app/target/models
mkdir -p "$app/engines" "$app/ops" "$models" "$root/opt/lang"
cp "$dockerfile" "$stage/Dockerfile"
cp -r "$cache/wheels" "$engine/wheels.lock" "$stage/"
cp -r schemas "$app/"
while read -r _ source; do
    install -Dm644 "$source" "$app/$source"
done < engines/ocr/method.lock
install -Dm644 engines/ocr/method.lock "$app/engines/ocr/method.lock"
install -m644 "$engine/probe.py" "$app/engines/tesseract/"
install -m 755 target/release/pdf-render-worker "$root/"
cc -Wall -Wextra -Werror "$engine/filter.c" -o "$TMPDIR/filter"
"$TMPDIR/filter" > "$app/engines/tesseract/recognizer.bpf"

while read -r sha url; do
    file="$cache/deb/${url##*/}"
    echo "$sha  $file" | sha256sum --quiet -c -
    dpkg-deb -x "$file" "$root"
done < "$engine/runtime.lock"
while read -r sha name; do
    file="$UNIDOCK_MODELS_DIR/${name##*/}"
    echo "$sha  $file" | sha256sum --quiet -c -
    dpkg-deb -x "$file" "$models/tess"
done < "$engine/tesseract.lock"
(cd "$models" && sha256sum --quiet -c "$engine/control.lock")
revision=$(python3 -B -c 'from adapters.ocr.engines.tess_profile import ACTIVE; print(ACTIVE.revision)')
for lang in rus eng; do
    rel=tesseract/$lang-general/$revision/$lang.traineddata
    install -Dm644 "$UNIDOCK_MODELS_DIR/$rel" "$models/$rel"
    ln -s "/opt/unidock/target/models/$rel" "$root/opt/lang/$lang.traineddata"
done
ln -s /opt/unidock/target/models/tess/usr/share/tesseract-ocr/5/tessdata/configs "$root/opt/lang/configs"
chmod -R a+rX "$app"
docker build --network none --pull=false -t "${FS_IMAGE_PREFIX:-unidock}/ocr-cpu:${FS_IMAGE_TAG:-current}" "$stage"
