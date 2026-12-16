#!/usr/bin/env bash
set -euo pipefail

backup="${1:-}"
if [[ -z "$backup" || ! -f "$backup" || ! -f "$backup.hmac" ]]; then
  echo "Usage: $0 /path/to/cluster-backup.dump.enc" >&2
  echo 'The encrypted backup and its .hmac sidecar are both required.' >&2
  exit 2
fi

project_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
if [[ ! -f "$project_dir/.env" ]]; then
  echo "Missing $project_dir/.env" >&2
  exit 1
fi
if ! command -v openssl >/dev/null 2>&1 || ! command -v docker >/dev/null 2>&1; then
  echo 'OpenSSL and Docker with the Compose plugin are required.' >&2
  exit 1
fi

set -a
. "$project_dir/.env"
set +a
backup_key="${BACKUP_ENCRYPTION_KEY:-}"
if (( ${#backup_key} < 32 )); then
  echo 'BACKUP_ENCRYPTION_KEY is missing or too short.' >&2
  exit 1
fi

expected="$(tr -d '\r\n' < "$backup.hmac")"
if [[ ! "$expected" =~ ^[a-fA-F0-9]{64}$ ]]; then
  echo 'Backup HMAC file is malformed.' >&2
  exit 1
fi
actual="$(openssl dgst -sha256 -hmac "$backup_key" "$backup" | awk '{print $NF}')"
if [[ "$actual" != "$expected" ]]; then
  echo 'Backup authentication failed. No database changes were made.' >&2
  exit 1
fi

compose=(docker compose --project-directory "$project_dir" --env-file "$project_dir/.env")
running_controller="$("${compose[@]}" ps --status running --services controller)"
if [[ -n "$running_controller" ]]; then
  echo 'Stop the controller service before restoring so it cannot write to the database.' >&2
  exit 1
fi

object_count="$("${compose[@]}" exec -T postgres psql \
  -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atqc \
  "select count(*) from pg_class c join pg_namespace n on n.oid=c.relnamespace where n.nspname not like 'pg_%' and n.nspname <> 'information_schema' and c.relkind in ('r','p','v','m','S','f')")"
if [[ "$object_count" != 0 ]]; then
  echo "Target database contains $object_count objects. Restore only into an empty database." >&2
  exit 1
fi

set -o pipefail
openssl enc -d -aes-256-cbc -pbkdf2 -in "$backup" -pass env:BACKUP_ENCRYPTION_KEY \
  | "${compose[@]}" exec -T postgres sh -c '
      set -eu
      umask 077
      restore_file="$(mktemp /tmp/nexoradar-restore.XXXXXX)"
      trap "rm -f $restore_file" EXIT HUP INT TERM
      cat > "$restore_file"
      pg_restore --single-transaction --exit-on-error --no-owner \
        -U "$POSTGRES_USER" -d "$POSTGRES_DB" "$restore_file"
    '
echo 'Database restore completed.'
