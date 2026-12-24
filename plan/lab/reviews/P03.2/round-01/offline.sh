#!/bin/bash
# offline.sh extracted_packages [checkout]
set -euo pipefail
ulimit -c 0
ulimit -v 1800000
ulimit -t 160
args=()
if [[ $# = 2 ]]; then
    for p in resources/corpus app tools/estimates-kit/src docs/dev; do
        args+=(--ro-bind "$2/$p" "/input/$p")
    done
    task=/lab/corpus.py
    if [[ ${DETAIL:-} = 1 ]]; then task=/lab/detail.py; fi
else
    task=/lab/orientation.py
    if [[ ${MEASURE:-} = 1 ]]; then task=/lab/measure.py; fi
fi
exec bwrap --die-with-parent --unshare-net --unshare-pid --clearenv \
 --ro-bind /usr /usr --symlink usr/lib /lib --symlink usr/lib64 /lib64 --symlink usr/bin /bin \
 --ro-bind /etc/fonts /etc/fonts --ro-bind /etc/ld.so.cache /etc/ld.so.cache \
 --dev /dev --proc /proc --tmpfs /tmp --chdir /tmp \
 --ro-bind "$1/usr" /opt/usr --ro-bind "$(dirname "$0")" /lab "${args[@]}" \
 --setenv HOME /tmp --setenv LC_ALL C.UTF-8 --setenv OMP_THREAD_LIMIT 1 \
 --setenv PATH /opt/usr/bin:/usr/bin --setenv LD_LIBRARY_PATH /opt/usr/lib/x86_64-linux-gnu \
 --setenv TESSDATA_PREFIX /opt/usr/share/tesseract-ocr/5/tessdata \
 --setenv PYTHONPATH /opt/usr/lib/python3/dist-packages:/lab \
 bash -c 'if [[ $1 = /lab/orientation.py ]]; then exec python3 -B -u "$1"; else exec python3 -B -u "$1" 2>/dev/null; fi' _ "$task"
