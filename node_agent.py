#!/usr/bin/env python3
"""Small per-host agent. Control operations require a bearer token."""
import hmac
import http.client
import urllib.request
import urllib.error
import json
import logging
import os
import random
import re
import socket
import threading
import time
import shutil
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse, urlsplit

TOKEN = os.environ["NODE_TOKEN"]
NODE_ID = os.environ.get("NODE_ID", socket.gethostname())
PUBLIC_IP = os.environ.get("NODE_PUBLIC_IP", "")
PUBLIC_HOST = os.environ.get("NODE_PUBLIC_HOST", PUBLIC_IP)
PORT_MIN = max(9000, int(os.environ.get("NODE_PORT_MIN", "9000")))
PORT_MAX = min(25000, int(os.environ.get("NODE_PORT_MAX", "25000")))
if PORT_MIN > PORT_MAX:
    raise ValueError("Node port range must overlap 9000–25000")
HTTP_PORT = int(os.environ.get("NODE_API_PORT", "8081"))
BIND_ADDRESS = os.environ.get("NODE_BIND_ADDRESS", "0.0.0.0")
IMAGE = os.environ.get("RADAR_IMAGE", "nexoradar:latest")
RADAR_CPUS = float(os.environ.get("RADAR_CPUS", "1"))
RADAR_MEMORY_MB = int(os.environ.get("RADAR_MEMORY_MB", "512"))
RADAR_PIDS = int(os.environ.get("RADAR_PIDS", "128"))
if not 0 < RADAR_CPUS <= (os.cpu_count() or 1) or RADAR_MEMORY_MB < 64 or RADAR_PIDS < 8:
    raise ValueError("Invalid radar container resource limits")
CONTROLLER_URL = os.environ.get("CONTROLLER_URL", "").rstrip("/")
API_VERSION = "/v1.44"
DOCKER_SOCKET = os.environ.get("DOCKER_SOCKET", "/var/run/docker.sock")


def web_origin(value):
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        return ""
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if scheme not in ("http", "https") or not host or parsed.username or parsed.password:
        return ""
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        return ""
    default_port = 443 if scheme == "https" else 80
    if port == default_port:
        port = None
    if ":" in host:
        host = f"[{host}]"
    return f"{scheme}://{host}" + (f":{port}" if port is not None else "")


LATENCY_ALLOWED_ORIGINS = {
    origin for origin in (
        web_origin(CONTROLLER_URL),
        *(web_origin(value.strip()) for value in os.environ.get("NODE_LATENCY_ALLOWED_ORIGINS", "").split(",")),
    ) if origin
}
allocation_lock = threading.Lock()
MIGRATION_STATE_DIR = Path(os.environ.get("NODE_MIGRATION_STATE_DIR", "/opt/nexoradar-cluster-node/migrations"))
LEGACY_MAP = os.environ.get("NODE_LEGACY_MAP", "/opt/nexoradar-cluster-node/legacy-instances.json")


def migration_marker(marker_id):
    return MIGRATION_STATE_DIR / marker_id


def mark_migration_cancelled(marker_id):
    MIGRATION_STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    migration_marker(marker_id).touch(mode=0o600, exist_ok=True)


def legacy_instances():
    try:
        with open(LEGACY_MAP, encoding="utf-8") as stream:
            entries = json.load(stream)
    except FileNotFoundError:
        return {}
    return {
        instance_id: container_id for instance_id, container_id in entries.items()
        if re.fullmatch(r"legacy-[a-f0-9]{24}", instance_id)
        and isinstance(container_id, str) and re.fullmatch(r"[a-f0-9]{64}", container_id)
    }


def instance_container_ref(instance_id):
    return legacy_instances().get(instance_id)


def instance_inspection(docker, instance_id, *, include_legacy=True):
    # Existing cluster deployments used a deterministic name. It remains a
    # lookup path so those containers continue to work after upgrading.
    status, content = docker.request("GET", f"/containers/radar-{instance_id}/json")
    if status != 404:
        return status, content
    filters = {"label": [f"nexoradar.node_id={NODE_ID}", f"nexoradar.instance_id={instance_id}"]}
    query = urlencode({"all": "1", "filters": json.dumps(filters)})
    status, content = docker.request("GET", f"/containers/json?{query}")
    if status != 200:
        return status, content
    matches = json.loads(content)
    if len(matches) > 1:
        return 409, b'{"error":"multiple containers match this instance"}'
    container_id = matches[0]["Id"] if matches else instance_container_ref(instance_id) if include_legacy else None
    return docker.request("GET", f"/containers/{container_id}/json") if container_id else (404, b"{}")


def managed_instance_id(container, legacy_ids):
    labels = container.get("Labels", {})
    if labels.get("nexoradar.node_id") == NODE_ID:
        return labels.get("nexoradar.instance_id")
    return legacy_ids.get(container.get("Id"))


def host_metrics():
    cpu = 0.0
    try:
        cpu = min(100.0, max(0.0, float(os.getloadavg()[0]) / max(1, os.cpu_count() or 1) * 100))
    except (AttributeError, OSError):
        pass
    memory = 0.0
    try:
        values = {}
        with open('/proc/meminfo', encoding='ascii') as stream:
            for line in stream:
                key, value = line.split(':', 1)
                values[key] = int(value.strip().split()[0])
        total = values.get('MemTotal', 0)
        available = values.get('MemAvailable', values.get('MemFree', 0))
        memory = ((total - available) / total * 100) if total else 0.0
    except (OSError, ValueError):
        pass
    disk = 0.0
    usage = shutil.disk_usage('/')
    if usage.total:
        disk = (usage.used / usage.total) * 100
    return round(cpu, 2), round(memory, 2), round(disk, 2)


def active_radar_count(containers):
    legacy_ids = {container_id: instance_id for instance_id, container_id in legacy_instances().items()}
    return sum(
        1 for container in containers
        if managed_instance_id(container, legacy_ids)
        and any(port.get("PublicPort") for port in container.get("Ports", []))
    )


def heartbeat_loop():
    while True:
        if CONTROLLER_URL:
            try:
                status, content = Docker().request("GET", "/containers/json?all=0")
                if status == 200:
                    active = active_radar_count(json.loads(content))
                    cpu, memory, disk = host_metrics()
                    request = urllib.request.Request(CONTROLLER_URL + "/api/node-heartbeat", data=json.dumps({"node_id":NODE_ID,"active_instances":active,"cpu_usage":cpu,"memory_usage":memory,"disk_usage":disk}).encode(), method="POST", headers={"Authorization":"Bearer "+TOKEN,"Content-Type":"application/json"})
                    with urllib.request.urlopen(request, timeout=10):
                        pass
            except (OSError, urllib.error.URLError, ValueError):
                pass
        threading.Event().wait(30)


class Docker:
    def request(self, method, path, body=None):
        request = f"{method} {API_VERSION}{path} HTTP/1.1\r\nHost: docker\r\nConnection: close\r\n"
        payload = b""
        if body is not None:
            payload = json.dumps(body).encode()
            request += f"Content-Type: application/json\r\nContent-Length: {len(payload)}\r\n"
        raw = (request + "\r\n").encode() + payload
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(20)
        try:
            sock.connect(DOCKER_SOCKET)
            sock.sendall(raw)
            response = http.client.HTTPResponse(sock)
            response.begin()
            return response.status, response.read()
        finally:
            sock.close()


def free_port(preferred_port=None):
    docker = Docker()
    status, content = docker.request("GET", "/containers/json?all=1")
    if status != 200:
        raise RuntimeError(content.decode(errors="replace"))
    occupied = set()
    for container in json.loads(content):
        for mapping in container.get("Ports", []):
            port = mapping.get("PublicPort")
            if port:
                occupied.add(port)
        if container.get("State") == "running":
            continue
        # A stopped instance keeps its published port for renewal, even when
        # Docker omits its port mappings from the container list.
        status, content = docker.request("GET", f"/containers/{container['Id']}/json")
        if status == 404:
            continue
        if status != 200:
            raise RuntimeError("Could not read stopped container port bindings")
        bindings = json.loads(content).get("HostConfig", {}).get("PortBindings") or {}
        for key, mappings in bindings.items():
            if key.endswith("/tcp"):
                occupied.update(int(item["HostPort"]) for item in mappings or [] if item.get("HostPort"))
    if (type(preferred_port) is int and PORT_MIN <= preferred_port <= PORT_MAX
            and preferred_port not in occupied):
        probe = socket.socket()
        try:
            probe.bind(("0.0.0.0", preferred_port))
            return preferred_port
        except OSError:
            pass
        finally:
            probe.close()

    ports = list(range(PORT_MIN, PORT_MAX + 1))
    random.shuffle(ports)
    for port in ports:
        probe = socket.socket()
        try:
            probe.bind(("0.0.0.0", port))
            if port not in occupied:
                return port
        except OSError:
            pass
        finally:
            probe.close()
    raise RuntimeError("No free host port in configured range")


def wait_until_running(docker, container_id):
    for attempt in range(20):
        status, content = docker.request("GET", f"/containers/{container_id}/json")
        if status != 200:
            raise RuntimeError(content.decode(errors="replace"))
        info = json.loads(content)
        state = info.get("State", {})
        if state.get("Running"):
            return info
        if state.get("Status") in ("exited", "dead"):
            detail = state.get("Error") or state.get("Status")
            raise RuntimeError(f"Radar container failed to start: {detail}")
        time.sleep(0.25)
    raise RuntimeError("Radar container did not reach running state within 5 seconds")


def wait_until_port_ready(port):
    for attempt in range(20):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.25):
                return
        except OSError:
            time.sleep(0.25)
    raise RuntimeError("Radar service port is not accepting TCP connections")


class Handler(BaseHTTPRequestHandler):
    def send_json(self, status, value):
        body = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def authorized(self):
        authorization = self.headers.get("Authorization", "")
        scheme, separator, supplied = authorization.partition(" ")
        return bool(separator and scheme.lower() == "bearer" and supplied) and hmac.compare_digest(supplied, TOKEN)

    def send_latency_response(self):
        origin = web_origin(self.headers.get("Origin", ""))
        if origin not in LATENCY_ALLOWED_ORIGINS:
            return self.send_json(403, {"error": "origin not allowed"})
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", origin)
        self.send_header("Vary", "Origin")
        self.send_header("Cache-Control", "no-store, max-age=0")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        try:
            self.handle_get()
        except (OSError, RuntimeError, ValueError, KeyError) as error:
            logging.exception("Node GET request failed")
            self.send_json(503, {"error": "node operation failed", "detail": str(error)})

    def handle_get(self):
        path = urlparse(self.path).path
        if path == "/v1/latency":
            return self.send_latency_response()
        if not self.authorized():
            return self.send_json(401, {"error": "unauthorized"})
        if path == "/v1/health":
            status, content = Docker().request("GET", "/containers/json?all=0")
            if status != 200:
                return self.send_json(503, {"error": "docker unavailable"})
            active = active_radar_count(json.loads(content))
            cpu, memory, disk = host_metrics()
            return self.send_json(200, {"node_id": NODE_ID, "public_ip": PUBLIC_IP, "public_host": PUBLIC_HOST, "port_min": PORT_MIN, "port_max": PORT_MAX, "active_instances": active, "cpu_usage": cpu, "memory_usage": memory, "disk_usage": disk})
        if path == "/v1/traffic":
            status, content = Docker().request("GET", "/containers/json?all=0")
            if status != 200:
                return self.send_json(503, {"error": "docker unavailable"})
            traffic = {}
            legacy_ids = {container_id: instance_id for instance_id, container_id in legacy_instances().items()}
            for container in json.loads(content):
                instance_id = managed_instance_id(container, legacy_ids)
                if not instance_id:
                    continue
                status, stats = Docker().request("GET", f"/containers/{container['Id']}/stats?stream=false&one-shot=true")
                if status != 200:
                    continue
                payload = json.loads(stats)
                rx = sum(int(item.get("rx_bytes", 0)) for item in payload.get("networks", {}).values())
                tx = sum(int(item.get("tx_bytes", 0)) for item in payload.get("networks", {}).values())
                traffic[instance_id] = {"container_id": container["Id"], "rx_bytes": rx, "tx_bytes": tx}
            return self.send_json(200, traffic)
        prefix = "/v1/instances/"
        if path.startswith(prefix):
            instance_id = path.removeprefix(prefix)
            if not instance_id or not all(c.isalnum() or c in "-_" for c in instance_id):
                return self.send_json(400, {"error": "invalid instance_id"})
            status, content = instance_inspection(Docker(), instance_id)
            if status != 200:
                return self.send_json(status, {"error": content.decode(errors="replace")})
            info = json.loads(content)
            if info.get("State", {}).get("Status") != "running":
                return self.send_json(503, {"error":"container is not running"})
            labels = info.get("Config", {}).get("Labels") or {}
            if info["Id"] != instance_container_ref(instance_id) and (
                labels.get("nexoradar.instance_id"), labels.get("nexoradar.node_id")
            ) != (instance_id, NODE_ID):
                return self.send_json(409, {"error": "container identity mismatch"})
            mappings = info.get("NetworkSettings", {}).get("Ports", {}).get("9000/tcp") or []
            host_port = int(mappings[0]["HostPort"]) if mappings else None
            return self.send_json(200, {"instance_id": instance_id, "container_id": info["Id"], "container_name": info.get("Name", "").lstrip("/"), "status": info.get("State", {}).get("Status", "unknown"), "port": host_port, "address": f"{PUBLIC_HOST}:{host_port}" if host_port else None})
        self.send_json(404, {"error": "not found"})

    def do_POST(self):
        try:
            self.handle_post()
        except (OSError, RuntimeError, ValueError, KeyError) as error:
            logging.exception("Node POST request failed")
            self.send_json(503, {"error": "node operation failed", "detail": str(error)})

    def handle_post(self):
        if not self.authorized():
            return self.send_json(401, {"error": "unauthorized"})
        path = urlparse(self.path).path
        if path.startswith("/v1/instances/"):
            instance_id, _, operation = path.removeprefix("/v1/instances/").partition("/")
            if operation in ("start", "stop"):
                if not instance_id or not instance_id.isascii() or not all(c.isalnum() or c in "-_" for c in instance_id):
                    return self.send_json(400, {"error": "invalid instance_id"})
                return self.change_instance_state(instance_id, operation)
        size = int(self.headers.get("Content-Length", "0"))
        try:
            data = json.loads(self.rfile.read(size) or b"{}")
        except json.JSONDecodeError:
            return self.send_json(400, {"error": "invalid JSON"})
        if path != "/v1/instances":
            return self.send_json(404, {"error": "not found"})
        instance_id = str(data.get("instance_id", ""))
        if not instance_id or not instance_id.isascii() or not all(c.isalnum() or c in "-_" for c in instance_id):
            return self.send_json(400, {"error": "invalid instance_id"})
        migration_id = data.get("migration_id")
        if migration_id is not None and (not isinstance(migration_id, str) or not re.fullmatch(r"[0-9a-f]{32}", migration_id)):
            return self.send_json(400, {"error": "invalid migration_id"})
        preferred_port = data.get("preferred_port")
        if preferred_port is not None and (type(preferred_port) is not int or not 1 <= preferred_port <= 65535):
            return self.send_json(400, {"error": "invalid preferred_port"})
        docker = Docker()
        with allocation_lock:
            if migration_marker(migration_id or f"retired-{instance_id}").exists():
                return self.send_json(409, {"error": "migration has been cancelled"})
            status, content = instance_inspection(docker, instance_id, include_legacy=not migration_id)
            if status == 200:
                info = json.loads(content)
                labels = info.get("Config", {}).get("Labels") or {}
                if info["Id"] != instance_container_ref(instance_id) and (
                    labels.get("nexoradar.instance_id"), labels.get("nexoradar.node_id")
                ) != (instance_id, NODE_ID):
                    return self.send_json(409, {"error": "container identity mismatch"})
                if migration_id and labels.get("nexoradar.migration_id") != migration_id:
                    return self.send_json(409, {"error": "container belongs to another operation"})
                mappings = info.get("NetworkSettings", {}).get("Ports", {}).get("9000/tcp") or []
                host_port = int(mappings[0]["HostPort"]) if mappings else None
                if info.get("State", {}).get("Status") != "running":
                    started, detail = docker.request("POST", f"/containers/{info['Id']}/start")
                    if started not in (204, 304):
                        return self.send_json(started, {"error": detail.decode(errors="replace")})
                    info = wait_until_running(docker, info["Id"])
                    mappings = info.get("NetworkSettings", {}).get("Ports", {}).get("9000/tcp") or []
                    host_port = int(mappings[0]["HostPort"]) if mappings else None
                if migration_id:
                    if host_port is None:
                        raise RuntimeError("Radar container has no published port")
                    wait_until_port_ready(host_port)
                return self.send_json(200, {"instance_id": instance_id, "container_id": info["Id"], "container_name": info.get("Name", "").lstrip("/"), "port": host_port, "address": f"{PUBLIC_HOST}:{host_port}"})
            if status != 404:
                raise RuntimeError("Cannot inspect the radar container")
            for attempt in range(10):
                port = free_port(preferred_port if attempt == 0 and migration_id else None)
                config = {
                    "Image": IMAGE,
                    "ExposedPorts": {"9000/tcp": {}},
                    "Labels": {"nexoradar.instance_id": instance_id, "nexoradar.node_id": NODE_ID},
                    "HostConfig": {
                        "PortBindings": {"9000/tcp": [{"HostPort": str(port)}]},
                        "RestartPolicy": {"Name": "unless-stopped"},
                        "NanoCpus": int(RADAR_CPUS * 10**9),
                        "Memory": RADAR_MEMORY_MB * 1024**2,
                        "PidsLimit": RADAR_PIDS,
                        "SecurityOpt": ["no-new-privileges"],
                    },
                }
                if migration_id:
                    config["Labels"]["nexoradar.migration_id"] = migration_id
                status, content = docker.request("POST", f"/containers/create?name=nexoradar-{port}", config)
                if status == 201:
                    container_id = json.loads(content)["Id"]
                    break
                detail = content.decode(errors="replace")
                conflict = detail.lower()
                if status == 409 or (status == 500 and any(message in conflict for message in ("port is already allocated", "address already in use", "failed to bind host port"))):
                    continue
                return self.send_json(status, {"error": detail})
            else:
                return self.send_json(503, {"error": "could not reserve an available port after 10 attempts"})
            status, content = docker.request("POST", f"/containers/{container_id}/start")
            if status not in (204, 304):
                docker.request("DELETE", f"/containers/{container_id}?force=true&v=true")
                return self.send_json(status, {"error": content.decode(errors="replace")})
            try:
                wait_until_running(docker, container_id)
                if migration_id:
                    wait_until_port_ready(port)
            except (OSError, RuntimeError, ValueError):
                docker.request("DELETE", f"/containers/{container_id}?force=true&v=true")
                raise
        return self.send_json(201, {"instance_id": instance_id, "container_id": container_id, "container_name": f"nexoradar-{port}", "port": port, "address": f"{PUBLIC_HOST}:{port}"})

    def change_instance_state(self, instance_id, operation):
        docker = Docker()
        with allocation_lock:
            status, content = instance_inspection(docker, instance_id)
            if status == 404:
                return self.send_json(404, {"code": "instance_not_found", "error": "instance container not found"})
            if status != 200:
                return self.send_json(503, {"error": "cannot inspect container"})
            info = json.loads(content)
            labels = info.get("Config", {}).get("Labels") or {}
            container_id = info["Id"]
            if container_id != instance_container_ref(instance_id) and (
                labels.get("nexoradar.instance_id"), labels.get("nexoradar.node_id")
            ) != (instance_id, NODE_ID):
                return self.send_json(409, {"error": "container identity mismatch"})
            status, _ = docker.request("POST", f"/containers/{container_id}/{operation}")
            if status == 404:
                return self.send_json(404, {"code": "instance_not_found", "error": "instance container not found"})
            if status not in (204, 304):
                return self.send_json(503, {"error": f"could not {operation} instance"})
            if operation == "start":
                wait_until_running(docker, container_id)
        return self.send_json(200, {"instance_id": instance_id, "container_id": container_id})

    def do_DELETE(self):
        try:
            self.handle_delete()
        except (OSError, RuntimeError, ValueError, KeyError) as error:
            logging.exception("Node DELETE request failed")
            self.send_json(503, {"error": "node operation failed", "detail": str(error)})

    def handle_delete(self):
        if not self.authorized():
            return self.send_json(401, {"error": "unauthorized"})
        url = urlparse(self.path)
        path = url.path
        prefix = "/v1/instances/"
        if not path.startswith(prefix):
            return self.send_json(404, {"error": "not found"})
        instance_id = path.removeprefix(prefix)
        if not instance_id or not instance_id.isascii() or not all(c.isalnum() or c in "-_" for c in instance_id):
            return self.send_json(400, {"error": "invalid instance_id"})
        if url.query:
            return self.cleanup_migration(instance_id, parse_qs(url.query, keep_blank_values=True))
        docker = Docker()
        with allocation_lock:
            status, content = instance_inspection(docker, instance_id)
            if status == 404:
                return self.send_json(200, {"deleted": False})
            if status != 200:
                return self.send_json(503, {"error": "container inspection failed"})
            info = json.loads(content)
            labels = info.get("Config", {}).get("Labels") or {}
            container_id = info["Id"]
            if container_id != instance_container_ref(instance_id) and (
                labels.get("nexoradar.instance_id"), labels.get("nexoradar.node_id")
            ) != (instance_id, NODE_ID):
                return self.send_json(409, {"error": "container identity mismatch"})
            status, content = docker.request("DELETE", f"/containers/{container_id}?force=true&v=true")
        if status in (204, 404):
            return self.send_json(200, {"deleted": True})
        self.send_json(status, {"error": content.decode(errors="replace")})

    def cleanup_migration(self, instance_id, query):
        if set(query) == {"container_id"} and len(query["container_id"]) == 1:
            ref = query["container_id"][0]
            if not re.fullmatch(r"[0-9a-f]{64}", ref):
                return self.send_json(400, {"error": "invalid container_id"})
            return self.delete_migration_container(instance_id, ref)
        if set(query) == {"migration_id"} and len(query["migration_id"]) == 1:
            migration_id = query["migration_id"][0]
            if not re.fullmatch(r"[0-9a-f]{32}", migration_id):
                return self.send_json(400, {"error": "invalid migration_id"})
            return self.delete_migration_container(instance_id, None, migration_id)
        return self.send_json(400, {"error": "invalid migration cleanup selector"})

    def delete_migration_container(self, instance_id, ref, migration_id=None):
        docker = Docker()
        with allocation_lock:
            if migration_id:
                mark_migration_cancelled(migration_id)
                status, content = instance_inspection(docker, instance_id, include_legacy=False)
            else:
                status, content = docker.request("GET", f"/containers/{ref}/json")
            if status == 404:
                if not migration_id:
                    mark_migration_cancelled(f"retired-{instance_id}")
                return self.send_json(200, {"deleted": False})
            if status != 200:
                return self.send_json(503, {"error": "cannot inspect migration container"})
            info = json.loads(content)
            container_id = info["Id"]
            labels = info.get("Config", {}).get("Labels") or {}
            container_migration = labels.get("nexoradar.migration_id")
            if migration_id and container_migration != migration_id:
                return self.send_json(200, {"deleted": False})
            if container_id != instance_container_ref(instance_id) and (
                labels.get("nexoradar.instance_id"), labels.get("nexoradar.node_id")
            ) != (instance_id, NODE_ID):
                return self.send_json(409, {"error": "container identity mismatch"})
            if not migration_id:
                mark_migration_cancelled(f"retired-{instance_id}")
                if container_migration and re.fullmatch(r"[0-9a-f]{32}", container_migration):
                    mark_migration_cancelled(container_migration)
            status, _ = docker.request("DELETE", f"/containers/{container_id}?force=true&v=true")
            if status not in (204, 404):
                return self.send_json(503, {"error": "cannot delete migration container"})
        return self.send_json(200, {"deleted": status == 204})


if __name__ == "__main__":
    threading.Thread(target=heartbeat_loop, daemon=True).start()
    ThreadingHTTPServer((BIND_ADDRESS, HTTP_PORT), Handler).serve_forever()
