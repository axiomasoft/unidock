#!/bin/bash
# Public packages only. Run before mounting the source collection.
set -eu
dest=$(realpath "$1")
while read -r sha path; do
    pkg="$dest/${path##*/}"
    curl -q --fail --silent --show-error --retry 2 -o "$pkg" "https://archive.ubuntu.com/ubuntu/$path"
    echo "$sha  $pkg" | sha256sum --quiet -c -
    dpkg-deb -x "$pkg" "$dest"
done < "$(dirname "$0")/packages.sha256"
