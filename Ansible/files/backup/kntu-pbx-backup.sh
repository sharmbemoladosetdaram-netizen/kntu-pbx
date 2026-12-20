#!/usr/bin/env bash
# KPBX-50: archive the FreeSWITCH configuration (/etc/freeswitch in the container,
# /opt/kntu-pbx-core/freeswitch on the host) and the CSV CDRs.
# Run daily by kntu-pbx-backup.timer; settings in /etc/default/kntu-pbx-backup.
set -euo pipefail

CONFIG_DIR="${KNTU_BACKUP_CONFIG_DIR:-/opt/kntu-pbx-core/freeswitch}"
CDR_DIR="${KNTU_BACKUP_CDR_DIR:-/var/log/freeswitch/cdr-csv}"
BACKUP_DIR="${KNTU_BACKUP_DIR:-/var/backups/kntu-pbx}"
KEEP="${KNTU_BACKUP_KEEP:-14}"   # number of archives to keep

[ -d "$CONFIG_DIR" ] || { echo "config dir $CONFIG_DIR not found" >&2; exit 1; }
mkdir -p "$BACKUP_DIR"
chmod 0700 "$BACKUP_DIR"

stamp="$(date +%Y%m%d-%H%M%S)"
archive="$BACKUP_DIR/kntu-pbx-$stamp.tar.gz"
tmp="$archive.partial"

# paths are stored as  freeswitch/...  and  cdr-csv/...
sources=(-C "$(dirname "$CONFIG_DIR")" "$(basename "$CONFIG_DIR")")
if [ -d "$CDR_DIR" ]; then
    sources+=(-C "$(dirname "$CDR_DIR")" "$(basename "$CDR_DIR")")
else
    echo "warning: CDR dir $CDR_DIR not found, backing up configuration only" >&2
fi

tar -czf "$tmp" "${sources[@]}"
tar -tzf "$tmp" > /dev/null           # archive must be readable before it replaces anything
mv "$tmp" "$archive"
chmod 0600 "$archive"
ln -sfn "$(basename "$archive")" "$BACKUP_DIR/latest.tar.gz"

# keep the newest $KEEP archives
ls -1t "$BACKUP_DIR"/kntu-pbx-*.tar.gz 2>/dev/null | tail -n +"$((KEEP + 1))" | xargs -r rm -f --

# KPBX-58: retention of the call detail records. logrotate (/etc/logrotate.d/kntu-pbx-cdr) renames
# Master.csv every day to Master.csv-<date> and keeps those files for $RETENTION_DAYS days; files
# that FreeSWITCH rotated itself (Master.csv.<date>, from before "rotate-on-hup" was switched
# off) are removed here. Only rotated files older than the retention period are deleted - never
# the live *.csv files, never anything younger.
RETENTION_DAYS="${KNTU_CDR_RETENTION_DAYS:-180}"
if [ -d "$CDR_DIR" ] && [ "$RETENTION_DAYS" -gt 0 ]; then
    find "$CDR_DIR" -maxdepth 1 -type f \( -name '*.csv-2*' -o -name '*.csv.2*' \) -mtime +"$RETENTION_DAYS" -print -delete
fi

echo "backup written: $archive ($(du -h "$archive" | cut -f1))"
