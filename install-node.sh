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
radar_base_image="${RADAR_BASE_IMAGE:-debian:bookworm-slim}"
radar_binary_url="${RADAR_BINARY_URL:-https://media.meilinvps.com/f.php?id=nkNmLE7eAcpc.nexoradar}"
node_bind_address="${NODE_BIND_ADDRESS:-0.0.0.0}"
python3 -c 'import ipaddress,sys; ipaddress.IPv4Address(sys.argv[1])' "$node_bind_address"
install -d -m 0750 "$install_dir"

download_file() {
  local url="$1"
  local destination="$2"
  local partial="${destination}.part"
  local attempt=1
  local curl_status

  if [[ ! -e "$partial" && -s "$destination" ]]; then
    mv "$destination" "$partial"
  fi

  while (( attempt <= 5 )); do
    echo "Downloading $(basename "$destination") (attempt $attempt/5)"
    if [[ -s "$partial" ]]; then
      if curl -fL --connect-timeout 20 --continue-at - "$url" -o "$partial"; then
        mv -f "$partial" "$destination"
        return 0
      else
        curl_status=$?
      fi
    else
      if curl -fL --connect-timeout 20 "$url" -o "$partial"; then
        mv -f "$partial" "$destination"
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

download_file "$CONTROLLER_URL/node-agent.py" "$install_dir/node_agent.py"
download_file "$radar_binary_url" "$install_dir/nexoradar"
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
