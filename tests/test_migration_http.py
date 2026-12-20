"""Exercise the real controller and two agent HTTP servers with isolated Docker stubs."""
from contextlib import ExitStack, closing
import hashlib
import http.client
import importlib.util
import json
import os
from pathlib import Path
import re
import socket
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import uuid4

from http.server import ThreadingHTTPServer


CLUSTER_DIR = Path(__file__).resolve().parents[1]


class DockerHost:
    def __init__(self):
        self.containers = {}
        self.ports = {}
        self.delete_requests = []

    def request(self, method, url, body=None):
        path = urlsplit(url)
        segments = path.path.split("/")
        operation = segments[2]
        if (method, operation) == ("GET", "json"):
            filters = json.loads(parse_qs(path.query).get("filters", ["{}"])[0])
            if not filters:
                return 200, b"[]"
            required = dict(label.split("=", 1) for label in filters["label"])
            matches = [
                {"Id": row["Id"]} for row in self.containers.values()
                if all(row["Config"]["Labels"].get(key) == value for key, value in required.items())
            ]
            return 200, json.dumps(matches).encode()
        if (method, operation) == ("POST", "create"):
            name = parse_qs(path.query)["name"][0]
            container_id = uuid4().hex + uuid4().hex
            port = int(body["HostConfig"]["PortBindings"]["9000/tcp"][0]["HostPort"])
            self.containers[name] = {
                "Id": container_id,
                "Config": {"Labels": body["Labels"]},
                "State": {"Status": "created", "Running": False},
                "NetworkSettings": {"Ports": {"9000/tcp": [{"HostPort": str(port)}]}},
            }
            return 201, json.dumps({"Id": container_id}).encode()
        info = self.containers.get(operation) or next((row for row in self.containers.values() if row["Id"] == operation), None)
        if not info:
            return 404, b"{}"
        if method == "GET" and segments[-1] == "json":
            return 200, json.dumps(info).encode()
        if method == "POST" and segments[-1] == "start":
            port = int(info["NetworkSettings"]["Ports"]["9000/tcp"][0]["HostPort"])
            listener = socket.socket()
            try:
                listener.bind(("127.0.0.1", port))
                listener.listen()
            except OSError:
                listener.close()
                return 500, b"port already in use"
            self.ports[info["Id"]] = listener
            info["State"] = {"Status": "running", "Running": True}
            return 204, b""
        if method == "DELETE":
            self.delete_requests.append(operation)
            listener = self.ports.pop(info["Id"], None)
            if listener:
                listener.close()
            self.containers = {name: row for name, row in self.containers.items() if row["Id"] != info["Id"]}
            return 204, b""
        raise AssertionError(f"Unexpected Docker API request {method} {url}")

    def close(self):
        for listener in self.ports.values():
            listener.close()


def load_module(name, file):
    spec = importlib.util.spec_from_file_location(name, CLUSTER_DIR / file)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def start_server(handler, resources):
    server = resources.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), handler))
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    resources.callback(server.shutdown)
    return server.server_port


def exchange(port, method, path, form=None, cookie=None):
    headers = {}
    if cookie:
        headers["Cookie"] = cookie
    if form is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=15)) as connection:
        connection.request(method, path, None if form is None else urlencode(form), headers)
        response = connection.getresponse()
        response_headers = {}
        for name, value in response.getheaders():
            if name not in response_headers or name.lower() != "set-cookie":
                response_headers[name] = value
        return response.status, response_headers, response.read().decode()


@unittest.skipUnless(os.environ.get("NEXORADAR_PG_INTEGRATION") == "1", "requires an isolated PostgreSQL database")
class MigrationHttpTests(unittest.TestCase):
    def test_redemption_migration_and_retrieval_use_current_node_domain(self):
        password = uuid4().hex
        code = "http-migration-" + uuid4().hex
        license_id = uuid4().hex
        real_docker = os.environ.get("NEXORADAR_CLUSTER_E2E") == "1"
        with ExitStack() as resources:
            directory = Path(resources.enter_context(TemporaryDirectory()))
            environment = {"ADMIN_PASSWORD": password, "ADMIN_PASSWORD_HASH": "", "LICENSE_HASH_KEY": "http-migration-card-hash-key-at-least-32-characters", "PUBLIC_URL": "http://localhost:8080",
                           "NODE_SECRETS_FILE": str(directory / "secrets.json")}
            with patch.dict(os.environ, environment):
                app = load_module("http_migration_controller", "controller.py")
            resources.callback(app.db.close)
            resources.callback(sys.modules.pop, "http_migration_controller", None)
            stamp = app.now_utc().isoformat(timespec="seconds")
            nodes = {}
            node_agents = {}
            for label in ("source", "target"):
                node_id, token = label + "-" + uuid4().hex, uuid4().hex
                host_name = f"{label}.example.test"
                agent_env = {"NODE_ID": node_id, "NODE_TOKEN": token, "NODE_PUBLIC_IP": "127.0.0.1", "NODE_PUBLIC_HOST": host_name,
                             "NODE_MIGRATION_STATE_DIR": str(directory / label), "NODE_LEGACY_MAP": str(directory / "no-legacy.json")}
                module_name = f"http_migration_agent_{label}"
                with patch.dict(os.environ, agent_env):
                    agent = load_module(module_name, "node_agent.py")
                resources.callback(sys.modules.pop, module_name, None)
                if real_docker:
                    docker = agent.Docker()
                    agent.PORT_MIN, agent.PORT_MAX = (23000, 23999) if label == "source" else (24000, 25000)
                else:
                    docker = DockerHost()
                    resources.callback(docker.close)
                    agent.Docker = lambda docker=docker: docker
                agent_port = start_server(agent.Handler, resources)
                nodes[label] = (node_id, host_name, docker)
                node_agents[label] = agent
                app.NODE_SECRETS[node_id] = token
                app.db.execute("""insert into nodes(id,name,api_url,token_hash,public_ip,public_host,capacity,enabled,last_seen,api_ok,api_checked_at,created_at)
                    values(%s,%s,%s,%s,'127.0.0.1',%s,10,%s,%s,true,%s,%s)""",
                    (node_id, label, f"http://127.0.0.1:{agent_port}", hashlib.sha256(token.encode()).hexdigest(), host_name,
                     int(label == "source"), stamp, stamp, stamp))

            def clean_database():
                with app.db_lock, app.db.transaction():
                    instance = app.db.execute("select id from instances where license_id=%s", (license_id,)).fetchone()
                    if instance and real_docker:
                        for label, (_, _, docker) in nodes.items():
                            status, content = node_agents[label].instance_inspection(docker, instance[0])
                            if status == 200:
                                docker.request("DELETE", f"/containers/{json.loads(content)['Id']}?force=true&v=true")
                    app.db.execute("delete from audit_logs where target_id in (select id from instances where license_id=%s)", (license_id,))
                    app.db.execute("delete from jobs where instance_id in (select id from instances where license_id=%s)", (license_id,))
                    app.db.execute("delete from instances where license_id=%s", (license_id,))
                    app.db.execute("delete from licenses where id=%s", (license_id,))
                    app.db.execute("delete from nodes where id in (%s,%s)", (nodes["source"][0], nodes["target"][0]))

            resources.callback(clean_database)

            def current_container(label, instance_id):
                status, content = node_agents[label].instance_inspection(nodes[label][2], instance_id)
                return json.loads(content) if status == 200 else None

            with app.db_lock:
                app.db.execute(
                    "insert into licenses(id,code_hash,code_prefix,days,status,created_at) values(%s,%s,%s,30,'new',%s)",
                    (license_id,app.license_digest(code),app.license_prefix(code),stamp),
                )
            port = start_server(app.Handler, resources)
            status, headers, _ = exchange(port, "POST", "/redeem", {"codes": code})
            self.assertEqual(status, 303)
            _, _, page = exchange(port, "GET", headers["Location"])
            self.assertIn("source.example.test:", page)
            with app.db_lock:
                instance_id, old_id = app.db.execute("select id,container_id from instances where license_id=%s", (license_id,)).fetchone()
                app.db.execute("update nodes set enabled=1 where id=%s", (nodes["target"][0],))

            status, headers, _ = exchange(port, "POST", "/admin", {"password": password})
            self.assertEqual(status, 303)
            cookie = headers["Set-Cookie"].split(";", 1)[0]
            status, _, page = exchange(port, "GET", "/admin", cookie=cookie)
            self.assertEqual(status, 200)
            csrf = re.search(r"name=['\"]csrf_token['\"] value=['\"]([^'\"]+)", page)[1]
            move = {"action": "migrate_instance", "license_id": license_id, "source_node_id": nodes["source"][0],
                    "target_node_id": nodes["target"][0], "csrf_token": csrf}
            self.assertEqual(exchange(port, "POST", "/admin", move, cookie)[0], 303)
            self.assertEqual(exchange(port, "POST", "/admin", move, cookie)[0], 409)
            for _ in range(2):
                with app.connect_database() as connection:
                    app.process_migration_jobs(connection)
            status, headers, _ = exchange(port, "POST", "/redeem", {"codes": code})
            self.assertEqual(status, 303)
            _, _, page = exchange(port, "GET", headers["Location"])
            self.assertIn("target.example.test:", page)
            self.assertNotIn("source.example.test:", page)
            self.assertIsNone(current_container("source", instance_id))
            self.assertTrue(current_container("target", instance_id)["State"]["Running"])
            if not real_docker:
                self.assertEqual(nodes["source"][2].delete_requests, [old_id])

            # Reusing the original node allocates a distinct physical container.
            move.update(source_node_id=nodes["target"][0], target_node_id=nodes["source"][0])
            self.assertEqual(exchange(port, "POST", "/admin", move, cookie)[0], 303)
            for _ in range(2):
                with app.connect_database() as connection:
                    app.process_migration_jobs(connection)
            new_source = current_container("source", instance_id)["Id"]
            self.assertNotEqual(new_source, old_id)
            self.assertIsNone(current_container("target", instance_id))
