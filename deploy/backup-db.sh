#!/usr/bin/env bash
# Safe daily online SQLite backup for AvGas Map (WAL-safe via sqlite3.Connection.backup).
# Writes gzipped, integrity-verified snapshots to the Pi NVMe SSD and mirrors an
# encrypted copy (when a public encryption cert/key is configured) to the mounted
# FahmyCloud Toshiba USB drive, pruning backups older than RETENTION_DAYS.
set -euo pipefail
umask 077

DB_PATH="${AEROFUEL_DB_PATH:-/media/georgefahmy/SSD1/apps/avgas_map/data/aerofuel.db}"
SSD_MOUNT="${AEROFUEL_SSD_MOUNT:-/media/georgefahmy/SSD1}"
SSD_BACKUP_DIR="${AEROFUEL_BACKUP_DIR:-/media/georgefahmy/SSD1/backups/avgas_map}"
MIRROR_MOUNT="${AEROFUEL_MIRROR_MOUNT:-/mnt/fahmycloud/Toshiba}"
MIRROR_BACKUP_DIR="${AEROFUEL_MIRROR_BACKUP_DIR:-/mnt/fahmycloud/Toshiba/backups/avgas_map}"
BACKUP_CERT="${AEROFUEL_BACKUP_CERT:-/media/georgefahmy/SSD1/apps/avgas_map/data/backup_pub.crt}"
BACKUP_AGE_RECIPIENT="${AEROFUEL_BACKUP_AGE_RECIPIENT:-}"
RETENTION_DAYS="${AEROFUEL_BACKUP_RETENTION_DAYS:-14}"
REQUIRE_MOUNTPOINTS="${AEROFUEL_BACKUP_REQUIRE_MOUNTPOINTS:-1}"
PYTHON_BIN="${AEROFUEL_PYTHON_BIN:-python3}"

if ! [[ "${RETENTION_DAYS}" =~ ^[0-9]+$ ]] || (( RETENTION_DAYS < 1 )); then
  echo "Invalid AEROFUEL_BACKUP_RETENTION_DAYS: '${RETENTION_DAYS}'" >&2
  exit 1
fi

if [ ! -f "${DB_PATH}" ]; then
  echo "Database not found: ${DB_PATH}" >&2
  exit 1
fi

if [ "${REQUIRE_MOUNTPOINTS}" = "1" ]; then
  if [[ "${SSD_BACKUP_DIR}" == "${SSD_MOUNT}" || "${SSD_BACKUP_DIR}" == "${SSD_MOUNT}/"* ]]; then
    if ! mountpoint -q "${SSD_MOUNT}"; then
      echo "Refusing backup: SSD mount ${SSD_MOUNT} is NOT mounted (would write to SD card!)." >&2
      exit 1
    fi
  fi
fi

mkdir -p "${SSD_BACKUP_DIR}"
chmod 750 "${SSD_BACKUP_DIR}" 2>/dev/null || true

STAMP="$(date -u +%Y%m%d-%H%M%SZ)"
BASENAME="aerofuel-${STAMP}.db"
STAGE_DB="${SSD_BACKUP_DIR}/.${BASENAME}.tmp"
FINAL_GZ="${SSD_BACKUP_DIR}/${BASENAME}.gz"
STAGE_GZ="${SSD_BACKUP_DIR}/.${BASENAME}.gz.tmp"

cleanup() {
  rm -f "${STAGE_DB}" "${STAGE_GZ}"
}
trap cleanup EXIT

# 1. Online WAL-safe snapshot + PRAGMA quick_check integrity verification
"${PYTHON_BIN}" - "${DB_PATH}" "${STAGE_DB}" <<'PY'
import sqlite3
import sys

src_path, dst_path = sys.argv[1], sys.argv[2]
src = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True, timeout=30.0)
dst = sqlite3.connect(dst_path, timeout=30.0)
try:
    src.backup(dst)
    dst.commit()
    check = dst.execute("PRAGMA quick_check").fetchall()
    if check != [("ok",)]:
        raise RuntimeError(f"SQLite quick_check failed: {check!r}")
finally:
    dst.close()
    src.close()
PY

# 2. Compress with gzip -9 and atomically publish on SSD
gzip -9 -c "${STAGE_DB}" > "${STAGE_GZ}"
chmod 600 "${STAGE_GZ}" 2>/dev/null || true
mv "${STAGE_GZ}" "${FINAL_GZ}"
rm -f "${STAGE_DB}"

# 3. Prune SSD backups older than RETENTION_DAYS
find "${SSD_BACKUP_DIR}" -maxdepth 1 -type f -name 'aerofuel-*.db.gz' -mtime +"${RETENTION_DAYS}" -delete

BACKUP_SIZE="$(wc -c < "${FINAL_GZ}" | tr -d ' ')"
echo "[backup-db] Verified & saved SSD backup: ${FINAL_GZ} (${BACKUP_SIZE} bytes)"

# 4. Mirror copy to FahmyCloud USB drive (exFAT-safe: encrypted when public cert/key present, atomic temp+mv)
if [ -n "${MIRROR_BACKUP_DIR}" ]; then
  MIRROR_OK=1
  if [ "${REQUIRE_MOUNTPOINTS}" = "1" ] && [ -n "${MIRROR_MOUNT}" ]; then
    if [[ "${MIRROR_BACKUP_DIR}" == "${MIRROR_MOUNT}" || "${MIRROR_BACKUP_DIR}" == "${MIRROR_MOUNT}/"* ]]; then
      if ! mountpoint -q "${MIRROR_MOUNT}"; then
        echo "[backup-db] WARNING: Mirror mount ${MIRROR_MOUNT} is not mounted; skipping mirror copy." >&2
        MIRROR_OK=0
      fi
    fi
  fi

  if [ "${MIRROR_OK}" = "1" ]; then
    mkdir -p "${MIRROR_BACKUP_DIR}"
    if [ -n "${BACKUP_AGE_RECIPIENT}" ] && command -v age >/dev/null 2>&1; then
      MIRROR_STAGE="${MIRROR_BACKUP_DIR}/.${BASENAME}.gz.age.tmp"
      MIRROR_FINAL="${MIRROR_BACKUP_DIR}/${BASENAME}.gz.age"
      age -r "${BACKUP_AGE_RECIPIENT}" -o "${MIRROR_STAGE}" "${FINAL_GZ}"
      test -s "${MIRROR_STAGE}"
      mv "${MIRROR_STAGE}" "${MIRROR_FINAL}"
      echo "[backup-db] Mirrored age-encrypted backup to FahmyCloud: ${MIRROR_FINAL}"
    elif [ -n "${BACKUP_CERT}" ] && [ -f "${BACKUP_CERT}" ] && command -v openssl >/dev/null 2>&1; then
      MIRROR_STAGE="${MIRROR_BACKUP_DIR}/.${BASENAME}.gz.p7m.tmp"
      MIRROR_FINAL="${MIRROR_BACKUP_DIR}/${BASENAME}.gz.p7m"
      openssl cms -encrypt -aes256 -binary -outform DER -in "${FINAL_GZ}" -out "${MIRROR_STAGE}" "${BACKUP_CERT}"
      test -s "${MIRROR_STAGE}"
      mv "${MIRROR_STAGE}" "${MIRROR_FINAL}"
      echo "[backup-db] Mirrored OpenSSL-encrypted backup to FahmyCloud: ${MIRROR_FINAL}"
    else
      MIRROR_STAGE="${MIRROR_BACKUP_DIR}/.${BASENAME}.gz.tmp"
      MIRROR_FINAL="${MIRROR_BACKUP_DIR}/${BASENAME}.gz"
      cp "${FINAL_GZ}" "${MIRROR_STAGE}"
      mv "${MIRROR_STAGE}" "${MIRROR_FINAL}"
      echo "[backup-db] WARNING: No encryption cert/key configured; mirrored plaintext backup to FahmyCloud: ${MIRROR_FINAL}" >&2
    fi
    find "${MIRROR_BACKUP_DIR}" -maxdepth 1 -type f \( -name 'aerofuel-*.db.gz' -o -name 'aerofuel-*.db.gz.p7m' -o -name 'aerofuel-*.db.gz.age' \) -mtime +"${RETENTION_DAYS}" -delete
  fi
fi
