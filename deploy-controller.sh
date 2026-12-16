#!/usr/bin/env bash
set -euo pipefail

PANEL_DOMAIN="${1:-}"
if (( EUID != 0 )); then
  echo "Usage: sudo $0 panel.example.com" >&2
  exit 1
fi
if [[ ! "$PANEL_DOMAIN" =~ ^[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?)+$ ]]; then
  echo "Provide a valid panel domain, for example radar.example.com" >&2
  exit 2
fi
if [[ ! -f compose.yaml || ! -f controller.py || ! -f Caddyfile ]]; then
  echo "Run this script from the cluster project directory." >&2
  exit 1
fi

install_packages() {
  if command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1 && command -v curl >/dev/null 2>&1; then
    return
  fi
  if command -v apt-get >/dev/null 2>&1; then
    export DEBIAN_FRONTEND=noninteractive
    apt-get update
    command -v docker >/dev/null 2>&1 || apt-get install -y docker.io
    docker compose version >/dev/null 2>&1 || apt-get install -y docker-compose-v2
    command -v curl >/dev/null 2>&1 || apt-get install -y curl
  elif command -v dnf >/dev/null 2>&1; then
    command -v docker >/dev/null 2>&1 || dnf install -y docker
    docker compose version >/dev/null 2>&1 || dnf install -y docker-compose-plugin
    command -v curl >/dev/null 2>&1 || dnf install -y curl
  elif command -v yum >/dev/null 2>&1; then
    command -v docker >/dev/null 2>&1 || yum install -y docker
    docker compose version >/dev/null 2>&1 || yum install -y docker-compose-plugin
    command -v curl >/dev/null 2>&1 || yum install -y curl
  else
    echo 'Install Docker Engine and the Compose plugin, then rerun.' >&2
    exit 1
  fi
}

install_packages
if ! command -v openssl >/dev/null 2>&1; then
  if command -v apt-get >/dev/null 2>&1; then apt-get install -y openssl
  elif command -v dnf >/dev/null 2>&1; then dnf install -y openssl
  elif command -v yum >/dev/null 2>&1; then yum install -y openssl
  else echo 'Install OpenSSL, then rerun.' >&2; exit 1; fi
fi
docker compose version >/dev/null
if command -v systemctl >/dev/null 2>&1; then
  systemctl enable --now docker
fi
docker info >/dev/null

if [[ ! -e .env ]]; then
  admin_password="$(openssl rand -hex 32)"
  database_password="$(openssl rand -hex 32)"
  umask 077
  cat > .env <<EOF
ADMIN_PASSWORD=$admin_password
PANEL_DOMAIN=$PANEL_DOMAIN
POSTGRES_DB=nexoradar
POSTGRES_USER=nexoradar
POSTGRES_PASSWORD=$database_password
LICENSE_HASH_KEY=$(openssl rand -hex 32)
BACKUP_ENCRYPTION_KEY=$(openssl rand -hex 32)
TRUSTED_PROXY_CIDRS=127.0.0.1/32,::1/128,172.30.0.2/32
CADDY_IP=172.30.0.2
CONTROLLER_EDGE_IP=172.30.0.3
EDGE_SUBNET=172.30.0.0/24
BACKEND_SUBNET=172.31.0.0/24
EOF
  chmod 600 .env
else
  echo '.env already exists. Keeping its credentials and domain settings.'
fi
chmod 600 .env
if ! grep -q '^LICENSE_HASH_KEY=' .env; then
  printf 'LICENSE_HASH_KEY=%s\n' "$(openssl rand -hex 32)" >> .env
fi
if ! grep -q '^BACKUP_ENCRYPTION_KEY=' .env; then
  printf 'BACKUP_ENCRYPTION_KEY=%s\n' "$(openssl rand -hex 32)" >> .env
fi
for key in PANEL_DOMAIN POSTGRES_DB POSTGRES_USER POSTGRES_PASSWORD LICENSE_HASH_KEY BACKUP_ENCRYPTION_KEY; do
  if ! grep -q "^${key}=" .env; then
    echo "Missing ${key} in .env. Complete the file and rerun." >&2
    exit 1
  fi
done
configured_domain="$(sed -n 's/^PANEL_DOMAIN=//p' .env | tail -n 1)"
if [[ "$configured_domain" != "$PANEL_DOMAIN" ]]; then
  echo "PANEL_DOMAIN in .env ($configured_domain) does not match the requested domain ($PANEL_DOMAIN). Update .env and rerun." >&2
  exit 1
fi
admin_password="$(sed -n 's/^ADMIN_PASSWORD=//p' .env | tail -n 1)"
admin_password_hash="$(sed -n 's/^ADMIN_PASSWORD_HASH=//p' .env | tail -n 1)"
database_password="$(sed -n 's/^POSTGRES_PASSWORD=//p' .env | tail -n 1)"
if [[ -z "$admin_password_hash" ]] && (( ${#admin_password} < 32 )); then
  echo 'Set ADMIN_PASSWORD_HASH or an ADMIN_PASSWORD with at least 32 characters.' >&2
  exit 1
fi
if (( ${#database_password} < 32 )); then
  echo 'POSTGRES_PASSWORD must be at least 32 characters.' >&2
  exit 1
fi
license_hash_key="$(sed -n 's/^LICENSE_HASH_KEY=//p' .env | tail -n 1)"
if (( ${#license_hash_key} < 32 )); then
  echo 'LICENSE_HASH_KEY must be at least 32 characters and must be backed up.' >&2
  exit 1
fi
backup_encryption_key="$(sed -n 's/^BACKUP_ENCRYPTION_KEY=//p' .env | tail -n 1)"
if (( ${#backup_encryption_key} < 32 )); then
  echo 'BACKUP_ENCRYPTION_KEY must be at least 32 characters and must be backed up securely.' >&2
  exit 1
fi

if ! docker compose up -d --build --wait --wait-timeout 180; then
  docker compose ps >&2
  docker compose logs --tail=80 postgres controller https >&2
  exit 1
fi
echo
echo "Panel: https://$configured_domain"
if [[ -n "$admin_password_hash" ]]; then
  echo 'Admin login uses the existing password hash.'
elif [[ -n "${admin_password:-}" ]]; then
  echo "Admin password: $admin_password"
else
  echo 'Read ADMIN_PASSWORD from the existing .env file.'
fi
echo 'Confirm the domain DNS points to this server and inbound ports 80 and 443 are allowed.'
