import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


CLUSTER_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CLUSTER_DIR))
os.environ.update({
    "NODE_TOKEN": "test-node-token",
    "NODE_ID": "test-node",
    "NODE_PUBLIC_IP": "203.0.113.10",
    "CONTROLLER_URL": "https://panel.example.test",
    "NODE_LATENCY_ALLOWED_ORIGINS": "http://localhost:8080,http://127.0.0.1:8080",
})
spec = importlib.util.spec_from_file_location("cluster_node_agent_tested", CLUSTER_DIR / "node_agent.py")
agent = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = agent
spec.loader.exec_module(agent)


class HandlerHarness(agent.Handler):
    pass


class NodeAgentApiTests(unittest.TestCase):
    def make_request(self, path, token="", body=None, origin=None):
        handler = HandlerHarness.__new__(HandlerHarness)
        handler.path = path
        handler.headers = {"Authorization": token}
        if origin is not None:
            handler.headers["Origin"] = origin
        raw = json.dumps(body or {}).encode()
        handler.rfile = io.BytesIO(raw)
        handler.headers["Content-Length"] = str(len(raw))
        handler.response = None
        handler.send_json = lambda status, body: setattr(handler, "response", (status, body))
        response_headers = {}
        handler.response_headers = response_headers
        handler.send_response = lambda status: setattr(handler, "response_status", status)
        handler.send_header = lambda key, value: response_headers.__setitem__(key, value)
        handler.end_headers = lambda: None
        return handler

    def test_latency_probe_is_read_only_and_allows_only_the_configured_panel_origin(self):
        allowed = self.make_request("/v1/latency", origin="https://panel.example.test")
        agent.Handler.do_GET(allowed)
        self.assertEqual(allowed.response_status, 204)
        self.assertEqual(allowed.response_headers["Access-Control-Allow-Origin"], "https://panel.example.test")
        self.assertEqual(allowed.response_headers["Cache-Control"], "no-store, max-age=0")
        self.assertEqual(allowed.response_headers["Content-Length"], "0")

        local = self.make_request("/v1/latency", origin="http://localhost:8080")
        agent.Handler.do_GET(local)
        self.assertEqual(local.response_status, 204)
        self.assertEqual(local.response_headers["Access-Control-Allow-Origin"], "http://localhost:8080")

        denied = self.make_request("/v1/latency", origin="https://attacker.example.test")
        agent.Handler.do_GET(denied)
        self.assertEqual(denied.response, (403, {"error": "origin not allowed"}))

    def test_unauthenticated_health_request_is_rejected(self):
        handler = self.make_request("/v1/health")
        agent.Handler.do_GET(handler)
        self.assertEqual(handler.response[0], 401)

    def test_migration_cleanup_uses_only_exact_old_container_id(self):
        old_id = "a" * 64
        current_id = "b" * 64
        handler = self.make_request(f"/v1/instances/test-instance?container_id={old_id}", "Bearer test-node-token")
        with tempfile.TemporaryDirectory() as directory, patch.object(agent, "MIGRATION_STATE_DIR", Path(directory)), patch.object(agent, "Docker") as docker:
            call = docker.return_value.request
            call.return_value = (404, b"{}")
            agent.Handler.do_DELETE(handler)
            self.assertEqual(handler.response, (200, {"deleted": False}))
            call.assert_called_once_with("GET", f"/containers/{old_id}/json")
            self.assertNotIn(current_id, str(call.mock_calls))

    def test_cancelled_migration_cannot_create_after_cleanup_wins_race(self):
        job_id = "c" * 32
        token = "Bearer test-node-token"
        cleanup = self.make_request(f"/v1/instances/test-instance?migration_id={job_id}", token)
        delayed = self.make_request("/v1/instances", token, {"instance_id": "test-instance", "migration_id": job_id})
        with tempfile.TemporaryDirectory() as directory, patch.object(agent, "MIGRATION_STATE_DIR", Path(directory)), patch.object(agent, "Docker") as docker:
            call = docker.return_value.request
            call.side_effect = [(404, b"{}"), (200, b"[]")]
            agent.Handler.do_DELETE(cleanup)
            agent.Handler.do_POST(delayed)
            self.assertEqual(cleanup.response, (200, {"deleted": False}))
            self.assertEqual(delayed.response[0], 409)
            self.assertEqual(call.call_count, 2)
            self.assertTrue(call.call_args_list[1].args[1].startswith("/containers/json?"))

    def test_node_api_requires_bearer_authorization_scheme(self):
        for authorization in ("test-node-token", "Basic test-node-token", "Bearer "):
            with self.subTest(authorization=authorization):
                handler = self.make_request("/v1/health", authorization)
                agent.Handler.do_GET(handler)
                self.assertEqual(handler.response[0], 401)

    def test_health_endpoint_reports_active_containers(self):
        class Docker:
            def request(self, method, path):
                return 200, json.dumps([
                    {"Labels": {"nexoradar.node_id": "test-node", "nexoradar.instance_id": "one"}, "Ports": [{"PublicPort": 12345}]},
                    {"Labels": {}, "Ports": [{"PublicPort": 8080}]},
                ]).encode()

        handler = self.make_request("/v1/health", "Bearer test-node-token")
        with patch.object(agent, "Docker", Docker):
            agent.Handler.do_GET(handler)
        self.assertEqual(handler.response[0], 200)
        self.assertEqual(handler.response[1]["active_instances"], 1)

    def test_instance_lookup_rejects_container_that_is_not_running(self):
        class Docker:
            def request(self, method, path):
                return 200, json.dumps({
                    "Id":"container-stopped",
                    "State":{"Status":"created","Running":False},
                    "NetworkSettings":{"Ports":{"9000/tcp":[{"HostPort":"24001"}]}},
                }).encode()

        handler = self.make_request("/v1/instances/stopped-instance", "Bearer test-node-token")
        with patch.object(agent, "Docker", Docker):
            agent.Handler.do_GET(handler)

        self.assertEqual(handler.response[0], 503)
        self.assertEqual(handler.response[1]["error"], "container is not running")

    def test_start_and_stop_require_token_and_verify_container_identity(self):
        instance_id = "instance-test"
        info = {
            "Id": "container-test",
            "State": {"Running": True},
            "Config": {"Labels": {"nexoradar.node_id": "test-node", "nexoradar.instance_id": instance_id}},
        }
        for operation in ("start", "stop"):
            path = f"/v1/instances/{instance_id}/{operation}"
            unauthorized = self.make_request(path)
            agent.Handler.do_POST(unauthorized)
            self.assertEqual(unauthorized.response[0], 401)
            calls = []

            class Docker:
                def request(self, method, path):
                    calls.append((method, path))
                    return (304, b"") if method == "POST" else (200, json.dumps(info).encode())

            authorized = self.make_request(path, "Bearer test-node-token")
            with patch.object(agent, "Docker", Docker):
                agent.Handler.do_POST(authorized)
            self.assertEqual(authorized.response, (200, {"instance_id": instance_id, "container_id": "container-test"}))
            self.assertIn(("POST", f"/containers/container-test/{operation}"), calls)
        info["Config"]["Labels"] = {}
        wrong_identity = self.make_request(f"/v1/instances/{instance_id}/stop", "Bearer test-node-token")
        with patch.object(agent, "Docker", Docker):
            agent.Handler.do_POST(wrong_identity)
        self.assertEqual(wrong_identity.response[0], 409)

    def test_free_port_skips_stopped_container_binding_not_in_list(self):
        class Docker:
            def request(self, method, path):
                if path == "/containers/json?all=1":
                    return 200, b'[{"Id":"paused-id","State":"exited","Ports":[]}]'
                return 200, b'{"HostConfig":{"PortBindings":{"9000/tcp":[{"HostPort":"23001"}]}}}'

        with (
            patch.object(agent, "PORT_MIN", 23001),
            patch.object(agent, "PORT_MAX", 23002),
            patch.object(agent, "Docker", Docker),
            patch.object(agent.random, "shuffle"),
            patch.object(agent.socket, "socket"),
        ):
            self.assertEqual(agent.free_port(), 23002)

    def test_free_port_prefers_requested_migration_port_when_available(self):
        bound_ports = []

        class ProbeSocket:
            def bind(self, address):
                bound_ports.append(address[1])

            def close(self):
                pass

        class Docker:
            def request(self, method, path):
                return 200, b'[]'

        with (
            patch.object(agent, "PORT_MIN", 23001),
            patch.object(agent, "PORT_MAX", 23003),
            patch.object(agent, "Docker", Docker),
            patch.object(agent.socket, "socket", side_effect=ProbeSocket),
            patch.object(agent.random, "shuffle"),
        ):
            self.assertEqual(agent.free_port(23003), 23003)
        self.assertEqual(bound_ports, [23003])

    def test_free_port_falls_back_when_requested_migration_port_is_occupied(self):
        bound_ports = []

        class ProbeSocket:
            def bind(self, address):
                bound_ports.append(address[1])
                if address[1] == 23001:
                    raise OSError("address already in use")

            def close(self):
                pass

        class Docker:
            def request(self, method, path):
                return 200, b'[]'

        with (
            patch.object(agent, "PORT_MIN", 23001),
            patch.object(agent, "PORT_MAX", 23002),
            patch.object(agent, "Docker", Docker),
            patch.object(agent.socket, "socket", side_effect=ProbeSocket),
            patch.object(agent.random, "shuffle"),
        ):
            self.assertEqual(agent.free_port(23001), 23002)
        self.assertEqual(bound_ports, [23001, 23001, 23002])

    def test_active_radar_count_ignores_unrelated_port_containers(self):
        containers = [
            {"Labels": {"nexoradar.node_id": "test-node", "nexoradar.instance_id": "one"}, "Ports": [{"PublicPort": 9001}]},
            {"Labels": {"nexoradar.node_id": "other-node", "nexoradar.instance_id": "two"}, "Ports": [{"PublicPort": 9002}]},
            {"Labels": {"nexoradar.node_id": "test-node", "nexoradar.instance_id": "three"}, "Ports": []},
        ]
        self.assertEqual(agent.active_radar_count(containers), 1)

    def test_docker_timeout_returns_structured_unavailable_response(self):
        class Docker:
            def request(self, method, path):
                raise TimeoutError("Docker socket timed out")

        handler = self.make_request("/v1/health", "Bearer test-node-token")
        with patch.object(agent, "Docker", Docker):
            with self.assertLogs(level="ERROR"):
                agent.Handler.do_GET(handler)
        self.assertEqual(handler.response[0], 503)
        self.assertEqual(handler.response[1]["error"], "node operation failed")

    def test_port_conflict_retries_with_next_candidate(self):
        class Docker:
            def __init__(self):
                self.create_calls = 0

            def request(self, method, path, body=None):
                if method == "GET":
                    if path.startswith("/containers/json?"):
                        return 200, b"[]"
                    if path == "/containers/container-test/json":
                        return 200, json.dumps({
                            "Id":"container-test",
                            "State":{"Status":"running","Running":True},
                            "NetworkSettings":{"Ports":{"9000/tcp":[{"HostPort":"9002"}]}},
                        }).encode()
                    return 404, b"not found"
                if path.startswith("/containers/create?name=nexoradar-"):
                    self.create_calls += 1
                    if self.create_calls == 1:
                        return 500, b'{"message":"driver failed programming external connectivity: failed to bind host port"}'
                    self.selected_port = body["HostConfig"]["PortBindings"]["9000/tcp"][0]["HostPort"]
                    return 201, json.dumps({"Id": "container-test"}).encode()
                if path.endswith("/containers/container-test/start"):
                    return 204, b""
                raise AssertionError((method, path))

        docker = Docker()
        handler = self.make_request("/v1/instances", "Bearer test-node-token", {"instance_id": "instance-test"})
        with patch.object(agent, "Docker", lambda: docker), patch.object(agent, "free_port", side_effect=[9001, 9002]):
            agent.Handler.do_POST(handler)
        self.assertEqual(handler.response[0], 201)
        self.assertEqual(handler.response[1]["port"], 9002)
        self.assertEqual(docker.create_calls, 2)

    def test_container_that_exits_during_start_is_removed(self):
        class Docker:
            def __init__(self):
                self.deleted = False

            def request(self, method, path, body=None):
                if method == "GET" and path == "/containers/radar-instance-crashes/json":
                    return 404, b"not found"
                if method == "GET" and path.startswith("/containers/json?"):
                    return 200, b"[]"
                if method == "GET" and path == "/containers/container-crashes/json":
                    return 200, json.dumps({"State":{"Status":"exited","Running":False,"Error":"exec format error"}}).encode()
                if method == "POST" and path == "/containers/create?name=nexoradar-9017":
                    return 201, json.dumps({"Id":"container-crashes"}).encode()
                if method == "POST" and path == "/containers/container-crashes/start":
                    return 204, b""
                if method == "DELETE" and path.startswith("/containers/container-crashes?"):
                    self.deleted = True
                    return 204, b""
                raise AssertionError((method, path))

        docker = Docker()
        handler = self.make_request("/v1/instances", "Bearer test-node-token", {"instance_id":"instance-crashes"})
        with patch.object(agent, "Docker", lambda: docker), patch.object(agent, "free_port", return_value=9017):
            with self.assertLogs(level="ERROR"):
                agent.Handler.do_POST(handler)

        self.assertEqual(handler.response[0], 503)
        self.assertTrue(docker.deleted)


if __name__ == "__main__":
    unittest.main()
