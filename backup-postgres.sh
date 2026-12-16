#!/usr/bin/env bash
set -euo pipefail

destination="${1:-}"
if [[ -z "$destination" ]]; then
  echo "Usage: $0 /path/to/cluster-backup.dump.enc" >&2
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

destination_dir="$(dirname -- "$destination")"
destination_name="$(basename -- "$destination")"
if [[ ! -d "$destination_dir" ]]; then
  echo "Backup directory does not exist: $destination_dir" >&2
  exit 1
fi
destination="${destination_dir%/}/$destination_name"
signature_path="$destination.hmac"
if [[ -e "$destination" || -e "$signature_path" ]]; then
  echo 'Choose a new backup path. Existing backups are never overwritten.' >&2
  exit 1
fi

umask 077
encrypted_tmp="$(mktemp "$destination.tmp.XXXXXXXX")"
signature_tmp="$(mktemp "$signature_path.tmp.XXXXXXXX")"
installed_backup=false
installed_signature=false
cleanup() {
  rm -f -- "$encrypted_tmp" "$signature_tmp"
  if [[ "$installed_backup" == true ]]; then
    rm -f -- "$destination"
  fi
  if [[ "$installed_signature" == true ]]; then
    rm -f -- "$signature_path"
  fi
}
trap cleanup EXIT

docker compose --project-directory "$project_dir" --env-file "$project_dir/.env" exec -T postgres \
  sh -c 'exec pg_dump -Fc --no-owner --dbname="$POSTGRES_DB" --username="$POSTGRES_USER"' \
  | openssl enc -aes-256-cbc -salt -pbkdf2 -out "$encrypted_tmp" -pass env:BACKUP_ENCRYPTION_KEY
openssl dgst -sha256 -hmac "$BACKUP_ENCRYPTION_KEY" "$encrypted_tmp" | awk '{print $NF}' > "$signature_tmp"
chmod 600 "$encrypted_tmp" "$signature_tmp"

ln -- "$encrypted_tmp" "$destination"
installed_backup=true
ln -- "$signature_tmp" "$signature_path"
installed_signature=true
installed_backup=false
installed_signature=false
printf 'Encrypted PostgreSQL backup saved to %s\n' "$destination"
printf 'HMAC-SHA256 signature saved to %s\n' "$signature_path"
