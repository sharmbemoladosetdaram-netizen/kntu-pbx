#!/usr/bin/env bash
# KPBX-50: restore (or verify) a KNTU PBX backup archive.
#
#   kntu-pbx-restore.sh --verify [ARCHIVE]   extract to a temp dir and check it (no changes)
#   kntu-pbx-restore.sh ARCHIVE              restore config + CDRs and restart the PBX
#
# ARCHIVE defaults to /var/backups/kntu-pbx/latest.tar.gz.
set -euo pipefail

CONFIG_DIR="${KNTU_BACKUP_CONFIG_DIR:-/opt/kntu-pbx-core/freeswitch}"
CDR_DIR="${KNTU_BACKUP_CDR_DIR:-/var/log/freeswitch/cdr-csv}"
BACKUP_DIR="${KNTU_BACKUP_DIR:-/var/backups/kntu-pbx}"
COMPOSE_DIR="${KNTU_COMPOSE_DIR:-/opt/kntu-pbx-core}"
CONTAINER="${KNTU_PBX_CONTAINER:-kntu_pbx_core}"

verify_only=false
if [ "${1:-}" = "--verify" ]; then verify_only=true; shift; fi
archive="${1:-$BACKUP_DIR/latest.tar.gz}"
[ -f "$archive" ] || { echo "archive $archive not found" >&2; exit 1; }

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
tar -xzf "$archive" -C "$work"

# sanity checks: the files FreeSWITCH needs to start
for f in freeswitch/freeswitch.xml freeswitch/vars.xml freeswitch/autoload_configs/modules.conf.xml \
         freeswitch/dialplan/default.xml freeswitch/directory/default.xml; do
    [ -s "$work/$f" ] || { echo "verify failed: $f missing in $archive" >&2; exit 2; }
done
files=$(find "$work" -type f | wc -l | tr -d " ")
cdrs=$( [ -d "$work/cdr-csv" ] && find "$work/cdr-csv" -type f | wc -l | tr -d " " || echo 0)

if $verify_only; then
    echo "verify OK: $archive ($files files, $cdrs CDR files)"
    exit 0
fi

echo "restoring $archive ..."
# keep the current state next to the restore target, just in case
stamp="$(date +%Y%m%d-%H%M%S)"
[ -d "$CONFIG_DIR" ] && mv "$CONFIG_DIR" "$CONFIG_DIR.before-restore-$stamp"
mkdir -p "$(dirname "$CONFIG_DIR")"
cp -a "$work/freeswitch" "$CONFIG_DIR"
if [ -d "$work/cdr-csv" ]; then
    mkdir -p "$CDR_DIR"
    # Merge the CDRs of the archive into the live files, never overwrite them: the live files usually
    # contain calls that were written after the backup was taken. A CDR row is unique (it carries the
    # call uuid), so every row of the archived file that the live file does not have is appended.
    for f in "$work"/cdr-csv/*.csv; do
        [ -f "$f" ] || continue
        dest="$CDR_DIR/$(basename "$f")"
        if [ -f "$dest" ]; then
            grep -Fxv -f "$dest" "$f" >> "$dest" || true
        else
            cp -p "$f" "$dest"
        fi
    done
fi

if [ -f "$COMPOSE_DIR/podman-compose.yml" ]; then
    podman restart "$CONTAINER" >/dev/null
    for _ in $(seq 1 30); do
        if podman exec "$CONTAINER" fs_cli -x status 2>/dev/null | grep -q UP; then
            echo "restore done, FreeSWITCH is UP (previous config kept in $CONFIG_DIR.before-restore-$stamp)"
            exit 0
        fi
        sleep 2
    done
    echo "restore copied, but FreeSWITCH did not come UP; previous config: $CONFIG_DIR.before-restore-$stamp" >&2
    exit 3
fi
echo "restore done (PBX compose dir not found, container not restarted)"
