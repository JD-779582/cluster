#!/usr/bin/env bash
set -euo pipefail

# Bootstrap a radar node from the controller's one-time enrollment command.
CONTROLLER_URL="${1:?Usage: install-node.sh CONTROLLER_URL ENROLLMENT_CODE NODE_ID NODE_NAME PUBLIC_ADDRESS NODE_API_URL}"
ENROLLMENT_CODE="${2:?Missing one-time enrollment code}"
NODE_ID="${3:?Missing node ID}"
NODE_NAME="${4:?Missing node name}"
PUBLIC_ADDRESS="${5:?Missing public address}"
NODE_API_URL="${6:?Missing node API URL}"

if (( EUID != 0 )); then
  echo 'Run as root.' >&2
  exit 1
fi

if ! command -v curl >/dev/null 2>&1 || ! command -v python3 >/dev/null 2>&1; then
  if command -v apt-get >/dev/null 2>&1; then apt-get update && apt-get install -y curl python3
  elif command -v dnf >/dev/null 2>&1; then dnf install -y curl python3
  elif command -v yum >/dev/null 2>&1; then yum install -y curl python3
  else echo 'Install curl and Python 3, then rerun.' >&2; exit 1; fi
fi
if ! command -v docker >/dev/null 2>&1; then
  if command -v apt-get >/dev/null 2>&1; then
    export DEBIAN_FRONTEND=noninteractive
    if apt-get update && apt-get install -y docker.io; then :; fi
  elif command -v dnf >/dev/null 2>&1; then
    if dnf install -y docker; then :; fi
  elif command -v yum >/dev/null 2>&1; then
    if yum install -y docker; then :; fi
  fi
  if ! command -v docker >/dev/null 2>&1; then
    curl -fsSL https://get.docker.com | sh
  fi
fi
systemctl enable --now docker
docker info >/dev/null

docker_api_compatible() {
  local api_version
  api_version="$(docker version --format '{{.Server.APIVersion}}' 2>/dev/null || true)"
  python3 -c 'import sys; parts=sys.argv[1].split("."); sys.exit(0 if len(parts) == 2 and tuple(map(int, parts)) >= (1, 44) else 1)' "$api_version"
}

if ! docker_api_compatible; then
  echo 'Docker Engine API 1.44 or newer is required. Upgrading Docker.' >&2
  curl -fsSL https://get.docker.com | sh
  systemctl enable --now docker
  docker info >/dev/null
fi
if ! docker_api_compatible; then
  echo 'Docker Engine API is still older than 1.44 after installation.' >&2
  exit 1
fi

install_dir=/opt/nexoradar-cluster-node
node_api_host="$(python3 - "$NODE_API_URL" <<'PY'
from ipaddress import ip_address
from urllib.parse import urlsplit
import re
import sys

api = urlsplit(sys.argv[1])
try:
    port = api.port
except ValueError:
    raise SystemExit("Invalid node API URL")
if api.username or api.password or api.path not in ("", "/") or api.query or api.fragment:
    raise SystemExit("Node API URL cannot include credentials, paths, queries, or fragments")
if api.scheme == "https":
    if port not in (None, 443):
        raise SystemExit("Automatic Caddy setup requires the standard HTTPS port 443")
    host = (api.hostname or "").lower().rstrip(".")
    try:
        ip_address(host)
    except ValueError:
        labels = host.split(".")
        if len(labels) < 2 or not all(re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label) for label in labels):
            raise SystemExit("Public HTTPS node API must use a DNS hostname")
        print(host)
    else:
        raise SystemExit("Public HTTPS node API must use a DNS hostname, not an IP address")
elif api.scheme == "http":
    print("")
else:
    raise SystemExit("Node API URL must use HTTPS, or HTTP on a private network")
PY
)"
radar_base_image="${RADAR_BASE_IMAGE:-debian:bookworm-slim}"
radar_binary_url="${RADAR_BINARY_URL:-https://media.meilinvps.com/f.php?id=nkNmLE7eAcpc.nexoradar}"
node_bind_address="${NODE_BIND_ADDRESS:-0.0.0.0}"
if [[ -n "$node_api_host" ]]; then
  node_bind_address=127.0.0.1
fi
python3 -c 'import ipaddress,sys; ipaddress.IPv4Address(sys.argv[1])' "$node_bind_address"
install -d -m 0750 "$install_dir"

download_file() {
  local url="$1"
  local destination="$2"
  local cache_by_source="${3:-false}"
  local partial="${destination}.part"
  local attempt=1
  local curl_status
  local source_hash=""

  if [[ "$cache_by_source" == true ]]; then
    source_hash="$(printf '%s' "$url" | sha256sum | cut -d ' ' -f 1)"
    if [[ -s "$destination" && -s "${destination}.source" ]] && [[ "$(cat "${destination}.source")" == "$source_hash" ]]; then
      echo "$(basename "$destination") is already downloaded from this source"
      return 0
    fi
  fi

  while (( attempt <= 5 )); do
    echo "Downloading $(basename "$destination") (attempt $attempt/5)"
    if [[ -s "$partial" ]]; then
      if curl -fL --connect-timeout 20 --continue-at - "$url" -o "$partial"; then
        mv -f "$partial" "$destination"
        if [[ "$cache_by_source" == true ]]; then
          printf '%s\n' "$source_hash" > "${destination}.source"
          chmod 0600 "${destination}.source"
        fi
        return 0
      else
        curl_status=$?
      fi
    else
      if curl -fL --connect-timeout 20 "$url" -o "$partial"; then
        mv -f "$partial" "$destination"
        if [[ "$cache_by_source" == true ]]; then
          printf '%s\n' "$source_hash" > "${destination}.source"
          chmod 0600 "${destination}.source"
        fi
        return 0
      else
        curl_status=$?
      fi
    fi

    if (( curl_status == 33 )); then
      echo 'The download server refused to resume. Retrying from the beginning.' >&2
      rm -f "$partial"
    else
      echo "Download failed with curl exit code $curl_status. A partial file will be resumed on retry." >&2
    fi
    sleep $((attempt * 3))
    ((attempt += 1))
  done

  echo "Download failed after five attempts. Partial file retained at $partial" >&2
  return 1
}

install_node_api_proxy() {
  [[ -n "$node_api_host" ]] || return 0

  python3 - "$node_api_host" <<'PY'
import socket
import sys

try:
    socket.getaddrinfo(sys.argv[1], 443, type=socket.SOCK_STREAM)
except OSError as error:
    raise SystemExit(f"Node API domain does not resolve: {error}")
PY

  local caddy_image="${CADDY_IMAGE:-caddy:2-alpine}"
  local proxy_name="nexoradar-node-api-proxy"
  local proxy_dir="$install_dir/api-proxy"
  local caddyfile="$proxy_dir/Caddyfile"
  local expected_file
  local existing_proxy

  existing_proxy="$(docker inspect --format '{{ index .Config.Labels "nexoradar.node-api-proxy" }}' "$proxy_name" 2>/dev/null || true)"
  if [[ -n "$existing_proxy" && "$existing_proxy" != "true" ]]; then
    echo "A Docker container named $proxy_name already exists and is not managed by this installer" >&2
    exit 1
  fi

  install -d -m 0750 "$proxy_dir"
  expected_file="$(mktemp "$proxy_dir/Caddyfile.XXXXXX")"
  printf '%s\n' "$node_api_host {" '    tls {' '        issuer acme {' '            disable_tlsalpn_challenge' '        }' '    }' '    reverse_proxy 127.0.0.1:8081' '}' > "$expected_file"
  chmod 0640 "$expected_file"
  if [[ -e "$caddyfile" ]] && ! cmp -s "$expected_file" "$caddyfile"; then
    if [[ "$existing_proxy" == "true" ]]; then
      cp -a "$caddyfile" "$caddyfile.backup.$(date +%Y%m%d-%H%M%S)"
      mv -f "$expected_file" "$caddyfile"
    else
      rm -f "$expected_file"
      echo "Refusing to replace the existing node API proxy configuration at $caddyfile" >&2
      exit 1
    fi
  elif [[ ! -e "$caddyfile" ]]; then
    mv "$expected_file" "$caddyfile"
  else
    rm -f "$expected_file"
  fi

  if [[ -z "$existing_proxy" ]]; then
    if command -v ss >/dev/null 2>&1; then
      if ss -H -ltn | awk '{print $4}' | grep -Eq ':(80|443)$'; then
        echo 'Ports 80 or 443 are already in use on this node. Stop or reconfigure that web server before enabling automatic Caddy.' >&2
        exit 1
      fi
    else
      python3 - <<'PY'
import socket

for port in (80, 443):
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("0.0.0.0", port))
    except OSError as error:
        raise SystemExit(f"TCP port {port} is unavailable: {error}")
    finally:
        sock.close()
PY
    fi
  fi

  echo "Installing Caddy HTTPS proxy for $node_api_host"
  docker pull "$caddy_image"
  docker volume create nexoradar-node-caddy-data >/dev/null
  docker volume create nexoradar-node-caddy-config >/dev/null
  if [[ -n "$existing_proxy" ]]; then
    if ! docker inspect --format '{{.State.Running}}' "$proxy_name" | grep -q true; then
      docker start "$proxy_name" >/dev/null
    fi
    docker exec "$proxy_name" caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
    docker exec "$proxy_name" caddy reload --config /etc/caddy/Caddyfile --adapter caddyfile
  else
    docker run -d \
      --name "$proxy_name" \
      --network host \
      --restart unless-stopped \
      --label nexoradar.node-api-proxy=true \
      --cap-add NET_BIND_SERVICE \
      --security-opt no-new-privileges \
      --mount "type=bind,source=$proxy_dir,target=/etc/caddy,readonly" \
      --mount type=volume,source=nexoradar-node-caddy-data,target=/data \
      --mount type=volume,source=nexoradar-node-caddy-config,target=/config \
      "$caddy_image"
    if [[ "$(docker inspect --format '{{.State.Running}}' "$proxy_name")" != "true" ]]; then
      docker logs --tail=40 "$proxy_name" >&2 || true
      echo 'Caddy did not start. Check the domain DNS and TCP ports 80 and 443.' >&2
      exit 1
    fi
  fi
  echo 'Caddy is configured to proxy HTTPS to the node Agent on 127.0.0.1:8081.'
}

download_file "$CONTROLLER_URL/node-agent.py" "$install_dir/node_agent.py"
download_file "$radar_binary_url" "$install_dir/nexoradar" true
chmod 0755 "$install_dir/nexoradar"
cat > "$install_dir/Dockerfile" <<'DOCKERFILE'
ARG RADAR_BASE_IMAGE=debian:bookworm-slim
FROM ${RADAR_BASE_IMAGE}
WORKDIR /opt/nexoradar
COPY nexoradar ./nexoradar
RUN chmod 0755 ./nexoradar
EXPOSE 9000
CMD ["./nexoradar"]
DOCKERFILE
docker build --build-arg "RADAR_BASE_IMAGE=$radar_base_image" -t nexoradar:latest "$install_dir"
install_node_api_proxy
unit_file=/etc/systemd/system/nexoradar-node.service
temporary_unit="$unit_file.tmp"
printf '%s\n' '[Unit]' 'Description=NexoRadar cluster node agent' 'After=docker.service network-online.target' 'Requires=docker.service' '' '[Service]' 'EnvironmentFile=/opt/nexoradar-cluster-node/node.env' 'ExecStart=/usr/bin/python3 /opt/nexoradar-cluster-node/node_agent.py' 'Restart=always' 'RestartSec=3' 'User=root' '' '[Install]' 'WantedBy=multi-user.target' > "$temporary_unit"
payload=$(python3 -c 'import json,sys; print(json.dumps(dict(code=sys.argv[1],node_id=sys.argv[2],name=sys.argv[3],public_ip=sys.argv[4],api_url=sys.argv[5])))' "$ENROLLMENT_CODE" "$NODE_ID" "$NODE_NAME" "$PUBLIC_ADDRESS" "$NODE_API_URL")
temporary_env="$install_dir/node.env.tmp"
registration=$(curl -fsS "$CONTROLLER_URL/api/node-enroll" -H 'Content-Type: application/json' --data "$payload")
printf '%s' "$registration" | python3 -c 'import json,shlex,sys; d=json.load(sys.stdin); print("\n".join("{}={}".format(k,shlex.quote(str(v))) for k,v in d.items()))' > "$temporary_env"
cat >> "$temporary_env" <<EOF
NODE_API_PORT=8081
NODE_BIND_ADDRESS=$node_bind_address
RADAR_IMAGE=nexoradar:latest
EOF
chmod 0600 "$temporary_env"
mv -f "$temporary_env" "$install_dir/node.env"
mv -f "$temporary_unit" "$unit_file"
systemctl daemon-reload
systemctl enable nexoradar-node
if systemctl is-active --quiet nexoradar-node; then
  systemctl restart nexoradar-node
else
  systemctl start nexoradar-node
fi

if [[ -n "$node_api_host" ]]; then
  echo "Waiting for the HTTPS API at $NODE_API_URL"
  api_status=""
  for attempt in {1..30}; do
    api_status="$(curl --silent --show-error --connect-timeout 3 --max-time 5 \
      --resolve "$node_api_host:443:127.0.0.1" --output /dev/null --write-out '%{http_code}' \
      "$NODE_API_URL/v1/health" 2>/dev/null || true)"
    if [[ "$api_status" == 401 ]]; then
      break
    fi
    sleep 3
  done
  if [[ "$api_status" != 401 ]]; then
    docker logs --tail=40 nexoradar-node-api-proxy >&2 || true
    echo 'The HTTPS node API did not become ready. Check DNS, external TCP ports 80/443, and the Caddy logs.' >&2
    exit 1
  fi
fi
