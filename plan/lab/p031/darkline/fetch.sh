#!/bin/bash
# Run only in fresh scratch. Public sources and local OCR weights, no inference calls.
set -euo pipefail
rev=05faabdbdf6af3b15dfc3bfebca7211cd1a78c75
curl -fLsS --retry 2 -o repo.tar.gz "https://codeload.github.com/anomalyco/darkline/tar.gz/$rev"
echo '7dec29711fe6b4eca6879e951f1f616124abfb7bd17d2c7c0bd3eed84262b566  repo.tar.gz' | sha256sum -c -
mkdir src
tar -xzf repo.tar.gz -C src --strip-components=1
mkdir models
while IFS=$'\t' read -r target name kind hash url original; do
  [[ "$kind" = upstream && "$name" = PP-OCRv6_small_* ]] || continue
  [[ "$url" = https://github.com/anomalyco/darkline/releases/download/ocr-models-source-1.0.0/* ]]
  base="models/${name%.*}"
  mkdir -p "$base"
  output="$base/inference.${name##*.}"
  curl -fLsS --retry 2 -o "$output" "$url"
  echo "$hash  $output" | sha256sum -c -
done <src/models/ocr/manifest.tsv
mkdir extra
(cd extra && ln -s ../models/PP-OCRv6_small_{det,rec} .)
mkdir extra/eslav_PP-OCRv5_mobile_rec
for f in inference.onnx inference.yml; do
  curl -LfSs --retry 2 -o extra/eslav_PP-OCRv5_mobile_rec/$f https://huggingface.co/PaddlePaddle/eslav_PP-OCRv5_mobile_rec_onnx/resolve/9a32171fc5718746875e1a261818884517975013/$f
done
sha256sum -c - <<'HASH'
b3018ef2b09a0250b6e0c8e871c927098363e5fd4df890cc68e8358eb0aaf1bd  extra/eslav_PP-OCRv5_mobile_rec/inference.onnx
025039bac23eb4a308efcefa4d58eab3af440767815c6ba6938468bf6353ee5a  extra/eslav_PP-OCRv5_mobile_rec/inference.yml
HASH
