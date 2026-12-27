#!/usr/bin/env bash
# Reusable root verification for dm-flakey error_writes durability of anchor.json.
# Usage: sudo ./ops/verify_dm_flakey.sh
# Strictly uses managed local tmp/fs-*/work via ops/scratch.py (never /tmp or unmanaged tmp/).
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [[ "$(id -u)" -ne 0 ]]; then
  echo "ERROR: root privileges are required for dm-flakey / losetup / mount." >&2
  echo "Usage: sudo ./ops/verify_dm_flakey.sh" >&2
  exit 1
fi
[[ ${TMPDIR:-} == "${REPO_ROOT}"/tmp/fs-*/work ]] || exec python3 -B "${REPO_ROOT}/ops/scratch.py" run bash "${REPO_ROOT}/ops/verify_dm_flakey.sh" "$@"

WORK_DIR="${TMPDIR}/dm-flakey-check"
IMG_PATH="${WORK_DIR}/disk.img"
MNT_DIR="${WORK_DIR}/mnt"
REPORT_DIR="${REPO_ROOT}/target/reports"
REPORT_PATH="${REPORT_DIR}/dm-flakey-check.json"
DM_NAME="unidock_flakey_test"
IMG_SIZE_MIB=64
LOOP_DEV=""
DM_CREATED=0
MOUNTED=0

for tool in dmsetup losetup blockdev mkfs.ext4 e2fsck mount umount python3 modprobe truncate; do
  if ! command -v "${tool}" >/dev/null 2>&1; then
    echo "ERROR: required command not found: ${tool}" >&2
    exit 1
  fi
done

cleanup() {
  local rc=$?
  set +e
  if [[ "${MOUNTED}" -eq 1 ]]; then
    umount "${MNT_DIR}" >/dev/null 2>&1 || umount -l "${MNT_DIR}" >/dev/null 2>&1 || true
  fi
  if [[ "${DM_CREATED}" -eq 1 ]]; then
    dmsetup remove "${DM_NAME}" >/dev/null 2>&1 || true
  fi
  if [[ -n "${LOOP_DEV}" ]]; then
    losetup -d "${LOOP_DEV}" >/dev/null 2>&1 || true
  fi
  rm -rf "${WORK_DIR}"
  exit "${rc}"
}
trap cleanup EXIT

mkdir -p "${MNT_DIR}" "${REPORT_DIR}"

if dmsetup info "${DM_NAME}" >/dev/null 2>&1; then
  echo "ERROR: device-mapper target already exists: ${DM_NAME}" >&2
  exit 1
fi

# Phase 1: init — create sparse image, ext4 filesystem, dm-flakey (up), write anchor.json epoch=1.
truncate -s "${IMG_SIZE_MIB}M" "${IMG_PATH}"
LOOP_DEV="$(losetup --find --show "${IMG_PATH}")"
SECTORS="$(blockdev --getsz "${LOOP_DEV}")"

modprobe dm-flakey
mkfs.ext4 -q "${LOOP_DEV}"

TABLE_UP="0 ${SECTORS} flakey ${LOOP_DEV} 0 60 0 1 error_writes"
TABLE_DOWN="0 ${SECTORS} flakey ${LOOP_DEV} 0 0 60 1 error_writes"

dmsetup create "${DM_NAME}" --table "${TABLE_UP}"
DM_CREATED=1
mount "/dev/mapper/${DM_NAME}" "${MNT_DIR}"
MOUNTED=1

python3 -B - "${MNT_DIR}/anchor.json" 1 <<'PY'
import hashlib, json, os, sys
from pathlib import Path

path = Path(sys.argv[1])
epoch = int(sys.argv[2])
space, inc, tl = "dm-flakey-space", "inc-1", 1
digest = hashlib.sha256(f"pitr-anchor/1|{space}|{inc}|{tl}|{epoch}".encode("utf-8")).hexdigest()
payload = json.dumps(
    {"v": 1, "space": space, "incarnation_id": inc, "timeline_id": tl, "acl_epoch": epoch, "sha256": digest},
    indent=2,
).encode("utf-8") + b"\n"
tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
try:
    os.write(fd, payload)
    os.fsync(fd)
finally:
    os.close(fd)
os.replace(tmp, path)
dfd = os.open(str(path.parent), os.O_RDONLY)
try:
    os.fsync(dfd)
finally:
    os.close(dfd)
print(f"PHASE1_INIT_OK epoch={epoch} sha256={digest}")
PY

DM_STATUS_INIT="$(dmsetup status "${DM_NAME}")"
echo "phase1_status=${DM_STATUS_INIT}"

# Phase 2: fault — switch dm-flakey to immediate error_writes and attempt atomic epoch=2 update.
dmsetup suspend "${DM_NAME}"
dmsetup load "${DM_NAME}" --table "${TABLE_DOWN}"
dmsetup resume "${DM_NAME}"
DM_STATUS_FAULT="$(dmsetup status "${DM_NAME}")"
echo "phase2_status=${DM_STATUS_FAULT}"

FAULT_RC=0
FAULT_OUT="$(python3 -B - "${MNT_DIR}/anchor.json" 2 <<'PY' 2>&1
import hashlib, json, os, sys
from pathlib import Path

path = Path(sys.argv[1])
epoch = int(sys.argv[2])
space, inc, tl = "dm-flakey-space", "inc-1", 1
digest = hashlib.sha256(f"pitr-anchor/1|{space}|{inc}|{tl}|{epoch}".encode("utf-8")).hexdigest()
payload = json.dumps(
    {"v": 1, "space": space, "incarnation_id": inc, "timeline_id": tl, "acl_epoch": epoch, "sha256": digest},
    indent=2,
).encode("utf-8") + b"\n"
tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
try:
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, payload)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)
    dfd = os.open(str(path.parent), os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)
    print(f"WRITE_SUCCEEDED_EPOCH_{epoch}")
except OSError as exc:
    try:
        if tmp.exists():
            tmp.unlink()
    except OSError:
        pass
    print(f"WRITE_FAILED_ERRNO_{exc.errno}:{exc.strerror}")
    sys.exit(42)
PY
)" || FAULT_RC=$?
sync || true
echo "phase2_attempt_rc=${FAULT_RC} detail=${FAULT_OUT}"

# Phase 3: recover — restore up mode, unmount, fsck, remount, and validate anchor.json integrity.
umount "${MNT_DIR}"
MOUNTED=0
dmsetup suspend "${DM_NAME}"
dmsetup load "${DM_NAME}" --table "${TABLE_UP}"
dmsetup resume "${DM_NAME}"

FSCK_RC=0
e2fsck -pf "/dev/mapper/${DM_NAME}" >/dev/null 2>&1 || FSCK_RC=$?
echo "phase3_e2fsck_rc=${FSCK_RC}"

mount "/dev/mapper/${DM_NAME}" "${MNT_DIR}"
MOUNTED=1

VERIFY_JSON="$(python3 -B - "${MNT_DIR}/anchor.json" <<'PY'
import hashlib, json, sys
from pathlib import Path

path = Path(sys.argv[1])
raw = path.read_bytes()
obj = json.loads(raw.decode("utf-8"))
assert set(obj.keys()) == {"v", "space", "incarnation_id", "timeline_id", "acl_epoch", "sha256"}
assert obj["v"] == 1
assert obj["space"] == "dm-flakey-space"
assert obj["incarnation_id"] == "inc-1"
assert obj["timeline_id"] == 1
assert obj["acl_epoch"] in (1, 2), f"unexpected epoch: {obj['acl_epoch']}"
expected = hashlib.sha256(
    f"pitr-anchor/1|{obj['space']}|{obj['incarnation_id']}|{obj['timeline_id']}|{obj['acl_epoch']}".encode("utf-8")
).hexdigest()
assert obj["sha256"] == expected, "sha256 mismatch"
print(json.dumps({"valid": True, "acl_epoch": obj["acl_epoch"], "sha256": obj["sha256"]}))
PY
)"

umount "${MNT_DIR}"
MOUNTED=0
dmsetup remove "${DM_NAME}"
DM_CREATED=0
losetup -d "${LOOP_DEV}"
LOOP_DEV=""

python3 -B - "${REPORT_PATH}" "${FAULT_RC}" "${FAULT_OUT}" "${FSCK_RC}" "${VERIFY_JSON}" "${DM_STATUS_INIT}" "${DM_STATUS_FAULT}" <<'PY'
import json, sys, time
from pathlib import Path

report_path = Path(sys.argv[1])
fault_rc = int(sys.argv[2])
fault_detail = sys.argv[3]
fsck_rc = int(sys.argv[4])
verify_obj = json.loads(sys.argv[5])
dm_init = sys.argv[6]
dm_fault = sys.argv[7]

ok = bool(verify_obj.get("valid")) and fsck_rc in (0, 1)
report = {
    "schema": "dm-flakey-check/1",
    "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    "ok": ok,
    "profile": "error_writes",
    "dm_status_init": dm_init,
    "dm_status_fault": dm_fault,
    "fault_write_rc": fault_rc,
    "fault_write_detail": fault_detail,
    "e2fsck_rc": fsck_rc,
    "anchor_recovery": verify_obj,
    "outcome": "previous_or_new_valid_json_never_partial" if ok else "failed",
}
report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
print(json.dumps(report, ensure_ascii=False))
if not ok:
    sys.exit(1)
PY

if [[ -n "${SUDO_USER:-}" ]] && id "${SUDO_USER}" >/dev/null 2>&1; then
  chown "${SUDO_USER}:${SUDO_USER}" "${REPORT_PATH}" 2>/dev/null || chown "${SUDO_USER}" "${REPORT_PATH}" 2>/dev/null || true
fi
echo "OK: dm-flakey report written to ${REPORT_PATH}"
