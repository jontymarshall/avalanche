#!/bin/sh
# Dump the avalanchedb database to a dated file and delete dumps older than KEEP_DAYS.
#
#   DATABASE_URL=postgresql://user:password@host/avalanchedb BACKUP_DIR=/backups scripts/backup_postgres.sh
#
# Restore into an empty database:  pg_restore --no-owner --dbname "$DATABASE_URL" <file>.dump
# Copy BACKUP_DIR off this machine (another disk, object storage): a backup beside the database is not a backup.
set -eu
umask 077  # a dump holds the password hashes of the accounts: readable by its owner only
: "${DATABASE_URL:?set DATABASE_URL}"
BACKUP_DIR="${BACKUP_DIR:-./backups}"
KEEP_DAYS="${KEEP_DAYS:-14}"
mkdir -p "$BACKUP_DIR"
file="$BACKUP_DIR/avalanchedb-$(date -u +%Y%m%dT%H%M%SZ).dump"
pg_dump --format=custom --file="$file.partial" "$DATABASE_URL"
mv "$file.partial" "$file"  # a half-written dump never has the final name
find "$BACKUP_DIR" -name 'avalanchedb-*.dump' -mtime +"$KEEP_DAYS" -delete
echo "wrote $file"
