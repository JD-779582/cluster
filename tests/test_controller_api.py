import hashlib
import copy
import importlib.util
import io
import json
import os
import re
import sys
import tempfile
import threading
import types
import unittest
import unittest.mock
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

os.environ.setdefault("LICENSE_HASH_KEY", "unit-test-license-hash-key-at-least-thirty-two")
from card_codes import digest as card_digest, generate as generate_card_code


CLUSTER_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CLUSTER_DIR))


class FakeResult:
    def __init__(self, row=None, rowcount=1, rows=None):
        self.row = row
        self.rowcount = rowcount
        self.rows = rows or []

    def fetchone(self):
        return self.row

    def fetchall(self):
        return self.rows


class FakeTransaction:
    STATE_FIELDS = (
        "enrollment_used", "token_hash", "enabled", "active_instances", "api_ok", "registered_node_api_url",
        "node_exists", "node_state", "node_instances_count", "node_pending_jobs",
        "enrollment_tokens_deleted", "node_deleted",
        "api_checked_at", "state_updates", "licenses", "license_ids", "instances",
        "jobs",
    )

    def __init__(self, database):
        self.database = database
        self.snapshot = None

    def __enter__(self):
        self.snapshot = {field:copy.deepcopy(getattr(self.database, field)) for field in self.STATE_FIELDS}
        return self

    def __exit__(self, error_type, error, traceback):
        if error_type:
            for field, value in self.snapshot.items():
                setattr(self.database, field, value)
        return False


class FakeDatabase:
    def __init__(self):
        self.enrollment_hash = ""
        self.enrollment_node = ""
        self.enrollment_api_url = "https://node.example.test"
        self.registered_node_api_url = None
        self.node_exists = True
        self.node_state = "online"
        self.node_instances_count = 0
        self.node_pending_jobs = 0
        self.enrollment_tokens_deleted = False
        self.node_deleted = False
        self.enrollment_bandwidth_mbps = 100
        self.enrollment_insert_params = None
        self.node_insert_params = None
        self.statements = []
        self.enrollment_used_at = None
        self.enrollment_used = False
        self.token_hash = ""
        self.enabled = 1
        self.active_instances = 0
        self.api_ok = False
        self.api_checked_at = None
        self.expired_rows = []
        self.host_update = None
        self.state_updates = []
        self.node_bandwidth_update = None
        self.node_priority_update = None
        self.node_priority_value = 1
        self.licenses = {}
        self.license_ids = {}
        self.active_instances = {}
        self.instances = {}
        self.jobs = []
        self.sched_instance_counts = []
        self.sched_migration_counts = []
        self.node_traffic_rows = []
        self.active_traffic_counts = []
        self.overview_counts = (1, 2)
        self.transaction_count = 0
        self.connection_context_exits = 0

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def transaction(self):
        self.transaction_count += 1
        return FakeTransaction(self)

    def __exit__(self, *_):
        self.connection_context_exits += 1
        return False

    def execute(self, query, params=None):
        self.statements.append(query)
        if query == "select 1":
            return FakeResult((1,))
        if query.startswith("select name,state from nodes where id="):
            return FakeResult(("Node A", self.node_state) if self.node_exists else None)
        if query.startswith("select count(*) from instances where node_id="):
            return FakeResult((self.node_instances_count,))
        if query.startswith("select count(*) from jobs where (node_id="):
            return FakeResult((self.node_pending_jobs,))
        if query.startswith("delete from enrollment_tokens where node_id="):
            self.enrollment_tokens_deleted = True
            return FakeResult()
        if query.startswith("delete from nodes where id="):
            self.node_deleted = self.node_exists
            self.node_exists = False
            return FakeResult(rowcount=1 if self.node_deleted else 0)
        if query.startswith("update enrollment_tokens"):
            now, supplied_hash, node_id, _ = params
            if supplied_hash != self.enrollment_hash or node_id != self.enrollment_node or self.enrollment_used:
                return FakeResult()
            self.enrollment_used = True
            self.enrollment_used_at = now
            return FakeResult(("Node A", "203.0.113.10", 20, self.enrollment_bandwidth_mbps, 9000, 25000, [], self.enrollment_api_url))
        if query.startswith("select e.used_at,e.api_url,n.token_hash,n.public_ip,n.port_min,n.port_max"):
            if not self.enrollment_used:
                return FakeResult()
            return FakeResult((self.enrollment_used_at,self.enrollment_api_url,self.token_hash,"203.0.113.10",9000,25000))
        if query.startswith("select api_url from nodes where id="):
            return FakeResult((self.registered_node_api_url,) if self.registered_node_api_url is not None else None)
        if query.startswith("insert into nodes"):
            self.token_hash = params[3]
            self.registered_node_api_url = params[2]
            self.node_insert_params = params
            return FakeResult()
        if query.startswith("insert into enrollment_tokens"):
            self.enrollment_insert_params = params
            self.enrollment_hash, self.enrollment_node = params[:2]
            self.enrollment_api_url = params[4]
            self.enrollment_bandwidth_mbps = params[6]
            return FakeResult()
        if query.startswith("select token_hash,enabled from nodes"):
            return FakeResult((self.token_hash, self.enabled) if self.token_hash else None)
        if query.startswith("select id,api_url,capacity,active_instances"):
            stamp = "9999-12-31T00:00:00+00:00"
            return FakeResult((params[0], "http://127.0.0.1:8081", 100, 0, 1, "online", stamp, True, stamp))
        if query.startswith(("select count(*) from instances", "select count(*) from jobs")):
            return FakeResult((0,))
        if query.startswith("select node_id,count(*) from instances where status in"):
            return FakeResult(rows=self.sched_instance_counts)
        if query.startswith("select node_id,count(*) from jobs where job_type='migrate'"):
            return FakeResult(rows=self.sched_migration_counts)
        if query.startswith("select node_id,sum(traffic_upload_rate)"):
            return FakeResult(rows=self.node_traffic_rows)
        if query.startswith("select node_id,count(*) from instances where node_id=any"):
            return FakeResult(rows=self.active_traffic_counts)
        if " ".join(query.lower().split()).startswith("select (select count(*) from licenses l join instances i on i.license_id=l.id"):
            return FakeResult(self.overview_counts)
        if query.startswith("update nodes set last_seen"):
            self.active_instances = params[1]
            return FakeResult()
        if query.startswith("update nodes set api_ok"):
            self.api_ok, self.api_checked_at, self.active_instances = params[:3]
            return FakeResult()
        if query.startswith("select id,license_id,node_id,status from instances"):
            return FakeResult(rows=self.expired_rows)
        if query.startswith("select node_id,status from instances where id="):
            return FakeResult(next(((row[2], row[3]) for row in self.expired_rows if row[0] == params[0]), None))
        if query.startswith("update nodes set public_host"):
            self.host_update = params
            return FakeResult()
        if query.startswith("update nodes set bandwidth_mbps"):
            self.node_bandwidth_update = params
            return FakeResult(rowcount=1)
        if query.startswith("update nodes set priority="):
            self.node_priority_update = params
            self.node_priority_value = params[0]
            return FakeResult(rowcount=1)
        if query.startswith("update instances set public_host=") and "where node_id" in query:
            self.state_updates.append((query, params))
            return FakeResult()
        if query.startswith("update instances set status='expired'") or query.startswith("update instances set status='expired',cleanup_after=") or query.startswith("update instances set status=%s") or query.startswith("update licenses set status='expired'"):
            self.state_updates.append((query, params))
            return FakeResult()
        if query.startswith("select id,days,status from licenses where code_hash="):
            raw = next((code for code in self.licenses if card_digest(code) == params[0]), None)
            return FakeResult((self.license_ids.setdefault(raw, raw), *self.licenses[raw]) if raw is not None else None)
        if query.startswith("select days,status from licenses"):
            return FakeResult(self.licenses.get(params[0]))
        if query.startswith("update licenses set status='creating'"):
            code = params[0]
            license_row = self.licenses.get(code)
            if not license_row or license_row[1] != "new":
                return FakeResult(rowcount=0)
            self.licenses[code] = (license_row[0], "creating")
            return FakeResult(rowcount=1)
        if query.startswith("insert into instances"):
            instance_id, license_id, node_id, expires_at, created_at = params
            code = next((raw for raw, value in self.license_ids.items() if value == license_id), license_id)
            self.instances[code] = {"id":instance_id,"node_id":node_id,"status":"creating","expires_at":expires_at,"created_at":created_at}
            return FakeResult()
        if query.startswith("update instances set create_attempts="):
            instance = next(row for row in self.instances.values() if row["id"] == params[0])
            return FakeResult((1,)) if instance["status"] == "creating" else FakeResult()
        if query.startswith("update instances set container_id="):
            container_id, port, address, host, container_name, expiry, instance_id, attempts = params
            instance = next(row for row in self.instances.values() if row["id"] == instance_id)
            instance.update(container_id=container_id,port=port,address=address,status="active",public_host=host,expires_at=expiry)
            return FakeResult((instance["expires_at"],), rowcount=1)
        if query.startswith("update licenses set status='used'"):
            code = params[0]
            self.licenses[code] = (self.licenses[code][0], "used")
            return FakeResult(rowcount=1)
        if query.startswith("select address,expires_at"):
            return FakeResult(self.active_instances.get(params[0]))
        if query.startswith("update licenses set status='revoked'"):
            code = params[0]
            license_row = self.licenses.get(code)
            if not license_row or license_row[1] != "new":
                return FakeResult(rowcount=0)
            self.licenses[code] = (license_row[0], "revoked")
            return FakeResult(rowcount=1)
        return FakeResult()


class HandlerHarness:
    pass


class ControllerApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.original_environment = {
            name:os.environ.get(name)
            for name in ("ADMIN_PASSWORD", "ADMIN_PASSWORD_HASH", "ADMIN_PASSWORD_FILE", "ADMIN_LOGIN_PATH_FILE", "ADMIN_LOGIN_PATH_PENDING_FILE", "NODE_SECRETS_FILE", "DATABASE_URL", "LICENSE_HASH_KEY")
        }
        cls.tempdir = tempfile.TemporaryDirectory()
        os.environ["ADMIN_PASSWORD"] = "test-only"
        os.environ["ADMIN_PASSWORD_FILE"] = str(Path(cls.tempdir.name) / "admin-password.hash")
        os.environ["ADMIN_LOGIN_PATH_FILE"] = str(Path(cls.tempdir.name) / "admin-login-path")
        os.environ["ADMIN_LOGIN_PATH_PENDING_FILE"] = str(Path(cls.tempdir.name) / "admin-login-path.pending")
        os.environ["LICENSE_HASH_KEY"] = "test-only-card-hash-key-with-at-least-32-characters"
        os.environ.pop("ADMIN_PASSWORD_HASH", None)
        os.environ["NODE_SECRETS_FILE"] = str(Path(cls.tempdir.name) / "node-secrets.json")
        os.environ["DATABASE_URL"] = "postgresql://test"
        fake_psycopg = types.ModuleType("psycopg")
        fake_psycopg.connect = lambda *args, **kwargs: FakeDatabase()
        sys.modules["psycopg"] = fake_psycopg
        spec = importlib.util.spec_from_file_location("cluster_controller_tested", CLUSTER_DIR / "controller.py")
        cls.controller = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = cls.controller
        spec.loader.exec_module(cls.controller)
        cls.initial_database = cls.controller.db

    @classmethod
    def tearDownClass(cls):
        cls.tempdir.cleanup()
        sys.modules.pop("psycopg", None)
        sys.modules.pop("cluster_controller_tested", None)
        for name, value in cls.original_environment.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    def setUp(self):
        self.controller.ADMIN_LOGIN_PATH = "/admin"
        self.controller.ADMIN_PENDING_LOGIN_PATH = ""
        self.controller.login_attempts.clear()
        Path(self.controller.ADMIN_LOGIN_PATH_FILE).unlink(missing_ok=True)
        Path(self.controller.ADMIN_LOGIN_PATH_PENDING_FILE).unlink(missing_ok=True)

    def make_request(self, path, data, authorization=""):
        harness = HandlerHarness()
        harness.path = path
        raw = json.dumps(data).encode()
        harness.rfile = io.BytesIO(raw)
        harness.headers = {"Content-Length": str(len(raw)), "Authorization": authorization}
        harness.response = None
        harness.send_json = lambda status, body: setattr(harness, "response", (status, body))
        return harness

    def make_admin_form(self, values):
        app = self.controller
        request = app.Handler.__new__(app.Handler)
        request.path = "/admin"
        raw = "&".join(f"{key}={value}" for key, value in values.items()).encode()
        request.rfile = io.BytesIO(raw)
        request.headers = {"Content-Length": str(len(raw))}
        request.is_admin = lambda: True
        request.redirect_admin = lambda message: setattr(request, "redirected", message)
        request.send_page = lambda body, status=200: setattr(request, "response", (status, body))
        return request

    def make_health_request(self):
        request = self.controller.Handler.__new__(self.controller.Handler)
        request.path = "/health"
        request.response_headers = {}
        request.send_response = lambda status: setattr(request, "status", status)
        request.send_header = lambda key, value: request.response_headers.__setitem__(key, value)
        request.end_headers = lambda: None
        request.wfile = io.BytesIO()
        return request

    def test_enrollment_code_is_consumed_once_and_token_is_saved(self):
        app = self.controller
        app.db = FakeDatabase()
        app.NODE_SECRETS.clear()
        code = "short-lived-code"
        app.db.enrollment_api_url = "https://node.example.test:8443"
        app.db.enrollment_hash = hashlib.sha256(code.encode()).hexdigest()
        app.db.enrollment_node = "radar-a"
        request_data = {"code": code, "node_id": "radar-a", "api_url": "https://node.example.test:8443"}

        first = self.make_request("/api/node-enroll", request_data)
        app.Handler.do_POST(first)
        self.assertEqual(first.response[0], 201)
        token = first.response[1]["NODE_TOKEN"]
        self.assertEqual(app.db.token_hash, hashlib.sha256(token.encode()).hexdigest())
        self.assertEqual(app.NODE_SECRETS["radar-a"], token)
        self.assertEqual(app.db.transaction_count, 1)
        self.assertEqual(app.db.node_insert_params[7], 100)

        second = self.make_request("/api/node-enroll", request_data)
        app.Handler.do_POST(second)
        self.assertEqual(second.response[0], 200)
        self.assertEqual(second.response[1]["NODE_TOKEN"], token)

        wrong_api = self.make_request("/api/node-enroll", {**request_data,"api_url":"https://attacker.example"})
        app.Handler.do_POST(wrong_api)
        self.assertEqual(wrong_api.response[0], 403)

    def test_consumed_enrollment_code_cannot_retrieve_token_after_retry_window(self):
        app = self.controller
        app.db = FakeDatabase()
        code = "retry-window-code"
        app.db.enrollment_hash = hashlib.sha256(code.encode()).hexdigest()
        app.db.enrollment_node = "radar-a"
        app.NODE_SECRETS["radar-a"] = "already-issued-token"
        app.db.token_hash = hashlib.sha256(app.NODE_SECRETS["radar-a"].encode()).hexdigest()
        app.db.enrollment_used = True
        app.db.enrollment_used_at = app.now_utc() - app.timedelta(seconds=121)
        request = self.make_request("/api/node-enroll", {"code":code,"node_id":"radar-a","api_url":app.db.enrollment_api_url})

        try:
            app.Handler.do_POST(request)
            self.assertEqual(request.response[0], 403)
        finally:
            app.NODE_SECRETS.pop("radar-a", None)

    def test_invalid_node_api_url_does_not_consume_enrollment_code(self):
        app = self.controller
        app.db = FakeDatabase()
        code = "code-survives-invalid-url"
        app.db.enrollment_hash = hashlib.sha256(code.encode()).hexdigest()
        app.db.enrollment_node = "radar-a"
        request = self.make_request("/api/node-enroll", {"code":code,"node_id":"radar-a","api_url":"file:///etc/passwd"})
        app.Handler.do_POST(request)
        self.assertEqual(request.response[0], 400)
        self.assertFalse(app.db.enrollment_used)

    def test_enrollment_code_is_bound_to_its_registered_api_address(self):
        app = self.controller
        app.db = FakeDatabase()
        code = "api-address-bound-code"
        app.db.enrollment_hash = hashlib.sha256(code.encode()).hexdigest()
        app.db.enrollment_node = "radar-a"
        request = self.make_request("/api/node-enroll", {"code":code,"node_id":"radar-a","api_url":"https://attacker.example"})

        app.Handler.do_POST(request)

        self.assertEqual(request.response[0], 400)
        self.assertFalse(app.db.enrollment_used)
        self.assertEqual(app.db.token_hash, "")
        self.assertNotIn("radar-a", app.NODE_SECRETS)

    def test_controller_health_endpoint_checks_database_connection(self):
        app = self.controller
        app.db = FakeDatabase()
        request = self.make_health_request()

        app.Handler.do_GET(request)

        self.assertEqual(request.status, 200)
        self.assertEqual(json.loads(request.wfile.getvalue()), {"status":"ok"})

        with unittest.mock.patch.object(app.db, "execute", side_effect=OSError("database unavailable")), unittest.mock.patch.object(app, "reconnect_database", side_effect=OSError("database still unavailable")):
            failed_request = self.make_health_request()
            with self.assertLogs(level="ERROR"):
                app.Handler.do_GET(failed_request)

        self.assertEqual(failed_request.status, 503)
        self.assertEqual(json.loads(failed_request.wfile.getvalue()), {"status":"unavailable"})

    def test_controller_health_endpoint_recovers_after_database_reconnect(self):
        app = self.controller
        old_database = FakeDatabase()
        app.db = old_database
        with unittest.mock.patch.object(old_database, "execute", side_effect=OSError("stale connection")):
            with unittest.mock.patch.object(app, "reconnect_database", side_effect=lambda: setattr(app, "db", FakeDatabase())) as reconnect:
                request = self.make_health_request()
                with self.assertLogs(level="ERROR"):
                    app.Handler.do_GET(request)

        reconnect.assert_called_once()
        self.assertEqual(request.status, 200)
        self.assertEqual(json.loads(request.wfile.getvalue()), {"status":"ok"})

    def test_node_api_url_requires_tls_or_private_http_target(self):
        app = self.controller
        self.assertTrue(app.valid_node_api_url("https://node.example.test"))
        self.assertTrue(app.valid_node_api_url("https://node.example.test:8443"))
        self.assertTrue(app.valid_node_api_url("https://node.example.test:10443"))
        self.assertTrue(app.valid_node_api_url("http://10.8.0.2:8081"))
        self.assertTrue(app.valid_node_api_url("http://[fd00::2]:8081"))
        self.assertFalse(app.valid_node_api_url("http://203.0.113.8:8081"))
        self.assertFalse(app.valid_node_api_url("http://public.example.test:8081"))
        self.assertFalse(app.valid_node_api_url("https://203.0.113.8:8081"))
        self.assertFalse(app.valid_node_api_url("https://node.example.test:80"))
        self.assertFalse(app.valid_node_api_url("https://node.example.test:0"))
        self.assertFalse(app.valid_node_api_url("https://node.example.test:65536"))
        self.assertFalse(app.valid_node_api_url("https://node.example.test/api"))

    def test_node_request_rejects_legacy_public_http_url_before_sending_token(self):
        app = self.controller
        node = {"id":"legacy-node", "api_url":"http://203.0.113.9:8081"}
        with unittest.mock.patch.object(app.urllib.request, "urlopen") as urlopen:
            with self.assertRaises(RuntimeError):
                app.node_request(node, "GET", "/v1/health")
        urlopen.assert_not_called()

    def test_admin_rejects_legacy_node_api_url_change_action(self):
        app = self.controller
        app.db = FakeDatabase()
        app.sessions["readonly-api-session"] = "readonly-api-csrf"
        request = self.make_admin_form({
            "action": "set_node_api_url", "csrf_token": "readonly-api-csrf",
            "node_id": "legacy-node", "api_url": "https://changed-api.example.test",
        })
        request.token_from_cookie = lambda: "readonly-api-session"
        request.send_admin_page = lambda message, status=200: setattr(request, "response", (status, message))

        app.Handler.do_POST(request)

        self.assertEqual(request.response, (409, "节点控制 API 仅允许查看，不能在面板中修改"))
        self.assertFalse(any(query.lower().startswith("update nodes set api_url=") for query in app.db.statements))

    def test_node_deletion_requires_draining_and_no_instances_or_pending_jobs(self):
        app = self.controller
        app.db = FakeDatabase()
        with self.assertRaisesRegex(ValueError, "先将节点调度状态"):
            app.delete_node("node-a")

        app.db.node_state = "draining"
        app.db.node_instances_count = 2
        with self.assertRaisesRegex(ValueError, "2 条卡密/实例记录"):
            app.delete_node("node-a")

        app.db.node_instances_count = 0
        app.db.node_pending_jobs = 1
        with self.assertRaisesRegex(ValueError, "未完成任务"):
            app.delete_node("node-a")
        self.assertFalse(app.db.node_deleted)

    def test_node_deletion_removes_panel_registration_and_saved_token(self):
        app = self.controller
        app.db = FakeDatabase()
        app.db.node_state = "disabled"
        app.NODE_SECRETS["node-a"] = "node-secret"
        try:
            with unittest.mock.patch.object(app, "save_node_secrets") as save_secrets:
                self.assertEqual(app.delete_node("node-a"), "Node A")
            self.assertTrue(app.db.node_deleted)
            self.assertTrue(app.db.enrollment_tokens_deleted)
            self.assertNotIn("node-a", app.NODE_SECRETS)
            save_secrets.assert_called_once_with()
        finally:
            app.NODE_SECRETS.pop("node-a", None)

    def test_existing_node_enrollment_cannot_change_control_api_address(self):
        app = self.controller
        app.db = FakeDatabase()
        app.db.enrollment_hash = hashlib.sha256(b"fixed-api-enrollment").hexdigest()
        app.db.enrollment_node = "radar-a"
        app.db.enrollment_api_url = "https://new-api.example.test"
        app.db.registered_node_api_url = "https://original-api.example.test"
        request = self.make_request("/api/node-enroll", {
            "code": "fixed-api-enrollment", "node_id": "radar-a",
            "api_url": "https://new-api.example.test",
        })

        app.Handler.do_POST(request)

        self.assertEqual(request.response[0], 400)
        self.assertIn("control API address cannot be changed", request.response[1]["error"])
        self.assertFalse(app.db.enrollment_used)
        self.assertFalse(any(query.startswith("insert into nodes") for query in app.db.statements))

    def test_renewal_instance_lookup_requires_used_activation_card(self):
        app = self.controller
        app.db = FakeDatabase()
        with unittest.mock.patch.object(app, "find_license", return_value=("activation-id", 30, "used")), \
             unittest.mock.patch.object(app.db, "execute", return_value=FakeResult((
                 "instance-id", "hk1.example.test:24000", "2027-01-01T00:00:00+00:00", "active", "香港1",
             ))) as query:
            instance = app.renewal_instance_details("CRE30AA-AAAA-BBBB-CCCC")
        self.assertEqual(instance["id"], "instance-id")
        self.assertEqual(instance["address"], "hk1.example.test:24000")
        query.assert_called_once()

        with unittest.mock.patch.object(app, "find_license", return_value=("activation-id", 30, "new")):
            with self.assertRaisesRegex(ValueError, "无效或尚未开通"):
                app.renewal_instance_details("CRE30AA-AAAA-BBBB-CCCC")

    def test_public_renew_route_redirects_to_online_renewal(self):
        app = self.controller
        get_request = app.Handler.__new__(app.Handler)
        get_request.path = "/renew"
        get_request.response_headers = {}
        get_request.send_response = lambda status: setattr(get_request, "status", status)
        get_request.send_header = lambda key, value: get_request.response_headers.__setitem__(key, value)
        get_request.end_headers = lambda: None
        app.Handler.do_GET(get_request)
        self.assertEqual(get_request.status, 303)
        self.assertEqual(get_request.response_headers["Location"], "/renew/pay")

        post_request = app.Handler.__new__(app.Handler)
        post_request.path = "/renew"
        raw = b"activation_code=CRE30AA-AAAA-BBBB-CCCC&renewal_code=REN30AA-AAAA-BBBB-CCCC"
        post_request.rfile = io.BytesIO(raw)
        post_request.headers = {"Content-Length": str(len(raw))}
        post_request.response_headers = {}
        post_request.send_response = lambda status: setattr(post_request, "status", status)
        post_request.send_header = lambda key, value: post_request.response_headers.__setitem__(key, value)
        post_request.end_headers = lambda: None
        app.Handler.do_POST(post_request)
        self.assertEqual(post_request.status, 303)
        self.assertEqual(post_request.response_headers["Location"], "/renew/pay")

    def test_heartbeat_requires_token_and_updates_instance_count(self):
        app = self.controller
        app.db = FakeDatabase()
        token = "node-secret"
        app.db.token_hash = hashlib.sha256(token.encode()).hexdigest()
        request = self.make_request("/api/node-heartbeat", {"node_id": "radar-a", "active_instances": 7}, "Bearer " + token)
        app.Handler.do_POST(request)
        self.assertEqual(request.response[0], 200)
        self.assertEqual(app.db.active_instances, 7)
        denied = self.make_request("/api/node-heartbeat", {"node_id": "radar-a", "active_instances": 2}, "Bearer wrong")
        app.Handler.do_POST(denied)
        self.assertEqual(denied.response[0], 403)
        self.assertEqual(app.db.active_instances, 7)

    def test_node_api_probe_marks_node_schedulable_and_syncs_capacity(self):
        app = self.controller
        app.db = FakeDatabase()
        secret = "probe-token"
        app.NODE_SECRETS["radar-probe"] = secret
        node = {"id": "radar-probe", "api_url": "http://10.8.0.2:8081", "token_hash": hashlib.sha256(secret.encode()).hexdigest(), "active_instances": 0}
        health = {"node_id": "radar-probe", "active_instances": 6}
        with unittest.mock.patch.object(app, "node_request", return_value=(200, health)):
            app.probe_node(node)
        self.assertTrue(app.db.api_ok)
        self.assertEqual(app.db.active_instances, 6)
        self.assertIsNotNone(app.db.api_checked_at)

    def test_bulk_migration_reserves_capacity_and_enqueues_each_instance_atomically(self):
        app = self.controller
        self.addCleanup(setattr, app, "db", app.db)
        database = FakeDatabase()
        app.db = database
        future = (app.now_utc() + app.timedelta(days=10)).isoformat(timespec="seconds")
        valid_rows = [
            ("license-a", "instance-a", "source-a", "used", "active", future, "a" * 64, 23001),
            ("license-b", "instance-b", "source-b", "used", "active", future, "b" * 64, 23002),
        ]
        original_execute = database.execute

        def execute(query, params=None):
            normalized = " ".join(query.lower().split())
            if normalized.startswith("select l.id,i.id,i.node_id,l.status,i.status,i.expires_at,i.container_id,i.port"):
                return FakeResult(rows=valid_rows)
            if normalized.startswith("insert into jobs("):
                database.jobs.append(params)
                return FakeResult((params[0],))
            return original_execute(query, params)

        with unittest.mock.patch.object(database, "execute", side_effect=execute):
            job_ids = app.enqueue_migration_batch(["license-b", "license-a"], "target")

        self.assertEqual(len(job_ids), 2)
        self.assertEqual(len(database.jobs), 2)
        self.assertEqual({job[2] for job in database.jobs}, {"license-a", "license-b"})
        self.assertEqual({job[3] for job in database.jobs}, {"instance-a", "instance-b"})
        self.assertEqual({job[4] for job in database.jobs}, {"target"})
        self.assertEqual({job[5] for job in database.jobs}, {"source-a", "source-b"})
        self.assertEqual({job[7] for job in database.jobs}, {23001, 23002})
        self.assertEqual(database.transaction_count, 1)

        database.jobs.clear()
        valid_rows[1] = ("license-b", "instance-b", "source-b", "used", "paused", future, "b" * 64, 23002)
        with unittest.mock.patch.object(database, "execute", side_effect=execute):
            with self.assertRaisesRegex(ValueError, "正在运行"):
                app.enqueue_migration_batch(["license-a", "license-b"], "target")
        self.assertEqual(database.jobs, [])

    def test_bulk_migration_form_submits_selected_licenses_and_target(self):
        app = self.controller
        request = app.Handler.__new__(app.Handler)
        request.path = "/admin"
        raw = ("action=bulk_migrate_instances&csrf_token=test-csrf&return_to=%2Fadmin%2Flicenses"
               "&target_node_id=target&license_ids=license-a&license_ids=license-b").encode()
        request.rfile = io.BytesIO(raw)
        request.headers = {"Content-Length": str(len(raw))}
        request.is_admin = lambda: True
        request.csrf_valid = lambda form: form.get("csrf_token") == ["test-csrf"]
        request.redirect_admin = lambda message: setattr(request, "redirected", message)
        request.send_admin_page = lambda message, status=200: setattr(request, "response", (status, message))

        with unittest.mock.patch.object(app, "enqueue_migration_batch", return_value=["job-a", "job-b"]) as enqueue:
            app.Handler.do_POST(request)

        enqueue.assert_called_once_with(["license-a", "license-b"], "target")
        self.assertIn("已提交 2 个迁移任务", request.redirected)

    def test_bulk_extend_instances_deduplicates_and_reports_per_item_failures(self):
        app = self.controller
        calls = []

        def extend(license_id, days):
            calls.append((license_id, days))
            if license_id == "license-b":
                raise ValueError("实例正在更换节点")
            return ("radar.example.test:24000", "2027-02-01T00:00:00+00:00", days)

        with unittest.mock.patch.object(app, "extend_instance_by_id", side_effect=extend):
            successes, failures = app.bulk_extend_instances(
                ["license-a", "license-b", "license-a"], "45",
            )

        self.assertEqual(calls, [("license-a", 45), ("license-b", 45)])
        self.assertEqual([item[0] for item in successes], ["license-a"])
        self.assertEqual(failures, [("license-b", "实例正在更换节点")])

    def test_bulk_extend_instances_rejects_invalid_days_and_batch_size(self):
        app = self.controller
        for days in ("0", "3651", "abc", ""):
            with self.subTest(days=days):
                with self.assertRaisesRegex(ValueError, "1 到 3650"):
                    app.bulk_extend_instances(["license-a"], days)
        with self.assertRaisesRegex(ValueError, "1 到 100"):
            app.bulk_extend_instances([], 30)
        with self.assertRaisesRegex(ValueError, "1 到 100"):
            app.bulk_extend_instances([f"license-{index}" for index in range(101)], 30)

    def test_bulk_extend_form_submits_selected_licenses_and_days(self):
        app = self.controller
        request = app.Handler.__new__(app.Handler)
        request.path = "/admin"
        raw = ("action=bulk_extend_instances&csrf_token=test-csrf&return_to=%2Fadmin%2Flicenses"
               "&days=45&license_ids=license-a&license_ids=license-b").encode()
        request.rfile = io.BytesIO(raw)
        request.headers = {"Content-Length": str(len(raw))}
        request.is_admin = lambda: True
        request.csrf_valid = lambda form: form.get("csrf_token") == ["test-csrf"]
        request.redirect_admin = lambda message: setattr(request, "redirected", message)
        request.send_admin_page = lambda message, status=200: setattr(request, "response", (status, message))

        with unittest.mock.patch.object(
            app, "bulk_extend_instances",
            return_value=(
                [("12345678-license-a", "radar-a:9001", "2027-01-01T00:00:00+00:00", 45)],
                [("12345678-license-b", "实例正在迁移")],
            ),
        ) as extend:
            app.Handler.do_POST(request)

        extend.assert_called_once_with(["license-a", "license-b"], "45")
        self.assertIn("已为 1 个实例各增加 45 天", request.redirected)
        self.assertIn("12345678：实例正在迁移", request.redirected)

    def test_bulk_migration_checks_total_target_capacity_before_loading_instances(self):
        app = self.controller
        self.addCleanup(setattr, app, "db", app.db)
        database = FakeDatabase()
        app.db = database
        with unittest.mock.patch.object(app, "locked_node_capacity", return_value=False) as capacity:
            with self.assertRaisesRegex(ValueError, "容量不足"):
                app.enqueue_migration_batch(["license-a", "license-b"], "target")
        capacity.assert_called_once_with(database, "target", requested_slots=2)
        self.assertEqual(database.jobs, [])

    def test_node_api_probe_failure_marks_node_unavailable(self):
        app = self.controller
        app.db = FakeDatabase()
        app.db.api_ok = True
        secret = "probe-token"
        app.NODE_SECRETS["radar-probe"] = secret
        node = {"id": "radar-probe", "api_url": "http://10.8.0.2:8081", "token_hash": hashlib.sha256(secret.encode()).hexdigest(), "active_instances": 2}
        with unittest.mock.patch.object(app, "node_request", side_effect=OSError("unreachable")):
            app.probe_node(node)
        self.assertFalse(app.db.api_ok)

    def test_node_health_requires_recent_heartbeat_and_successful_api_probe(self):
        app = self.controller
        now = app.datetime(2026, 12, 3, tzinfo=app.timezone.utc)
        base = {"enabled":1,"last_seen":now.isoformat(),"api_ok":True,"api_checked_at":now.isoformat()}
        with unittest.mock.patch.object(app, "now_utc", return_value=now):
            self.assertTrue(app.is_healthy(base))
            self.assertFalse(app.is_healthy({**base,"api_ok":False}))
            self.assertFalse(app.is_healthy({**base,"last_seen":app.datetime(2026,12,3,tzinfo=app.timezone.utc).replace(year=2020).isoformat()}))

    def test_untrusted_peer_cannot_spoof_forwarded_client_ip(self):
        app = self.controller
        handler = app.Handler.__new__(app.Handler)
        handler.client_address = ("198.51.100.8", 5000)
        handler.headers = {"X-Forwarded-For": "203.0.113.99"}
        self.assertEqual(handler.client_ip(), "198.51.100.8")

    def test_trusted_proxy_forwarded_chain_resolves_original_client(self):
        app = self.controller
        handler = app.Handler.__new__(app.Handler)
        handler.client_address = ("127.0.0.1", 5000)
        handler.headers = {"X-Forwarded-For": "203.0.113.99"}
        trusted_loopback = [app.ipaddress.ip_network("127.0.0.1/32")]
        with unittest.mock.patch.object(app, "TRUSTED_PROXY_NETWORKS", trusted_loopback):
            self.assertEqual(handler.client_ip(), "203.0.113.99")

    def test_used_license_retrieval_returns_saved_address_without_creating(self):
        app = self.controller
        app.db = FakeDatabase()
        code = "used-license"
        app.db.licenses[code] = (30, "used")
        app.db.active_instances[code] = ("radar.example.test:21455", "2030-01-01T00:00:00+00:00", "active")
        raw = f"codes={code}".encode()
        request = app.Handler.__new__(app.Handler)
        request.path = "/redeem"
        request.rfile = io.BytesIO(raw)
        request.headers = {"Content-Length": str(len(raw))}
        response_headers = {}
        request.send_response = lambda status: setattr(request, "status", status)
        request.send_header = lambda key, value: response_headers.__setitem__(key, value)
        request.end_headers = lambda: None
        with unittest.mock.patch.object(app, "node_request") as node_call:
            app.Handler.do_POST(request)
        node_call.assert_not_called()
        self.assertEqual(request.status, 303)
        result_token = response_headers["Location"].removeprefix("/redeem-result/")
        self.assertEqual(app.REDEEM_RESULTS[result_token][1][0].address, "radar.example.test:21455")

    def test_redeem_node_options_include_only_schedulable_nodes_and_fresh_rates(self):
        app = self.controller
        app.db = FakeDatabase()
        now = app.now_utc()
        stamp = now.isoformat(timespec="seconds")
        nodes = [
            {"id":"ready","name":"East","public_host":"east.example.test","public_ip":"198.51.100.10",
             "api_url":"http://10.0.0.2:8081","enabled":1,"state":"online","last_seen":stamp,
             "api_ok":True,"api_checked_at":stamp,"memory_usage":25,"disk_usage":30,
             "capacity":5,"bandwidth_mbps":100,"active_instances":1,"client_cidrs":[]},
            {"id":"full","name":"Full","public_host":"full.example.test","public_ip":"198.51.100.11",
             "api_url":"http://10.0.0.3:8081","enabled":1,"state":"online","last_seen":stamp,
             "api_ok":True,"api_checked_at":stamp,"memory_usage":25,"disk_usage":30,
             "capacity":1,"bandwidth_mbps":100,"active_instances":1,"client_cidrs":[]},
            {"id":"offline","name":"Offline","public_host":"offline.example.test","public_ip":"198.51.100.12",
             "api_url":"http://10.0.0.4:8081","enabled":1,"state":"online","last_seen":stamp,
             "api_ok":False,"api_checked_at":stamp,"memory_usage":25,"disk_usage":30,
             "capacity":5,"bandwidth_mbps":100,"active_instances":0,"client_cidrs":[]},
        ]
        app.db.sched_instance_counts = [("ready", 1), ("full", 1)]
        app.db.node_traffic_rows = [("ready", 2048.0, 4096.0, now)]
        with unittest.mock.patch.object(app, "node_rows", return_value=nodes):
            options = app.redeem_node_options()

        self.assertEqual(len(options), 1)
        self.assertEqual(options[0]["id"], "ready")
        self.assertEqual(options[0]["active_instances"], 1)
        self.assertEqual(options[0]["capacity"], 5)
        self.assertEqual(options[0]["bandwidth_mbps"], 100)
        self.assertEqual(options[0]["priority"], 1)
        self.assertEqual(options[0]["memory_usage"], 25.0)
        self.assertEqual(options[0]["upload_bytes_per_second"], 2048.0)
        self.assertEqual(options[0]["download_bytes_per_second"], 4096.0)
        self.assertAlmostEqual(options[0]["bandwidth_percent"], 4096 * 8 / 100_000_000 * 100)
        self.assertFalse(options[0]["bandwidth_overloaded"])
        self.assertEqual(options[0]["sampled_at"], stamp)
        self.assertFalse({"address", "public_ip", "public_host", "api_url", "token_hash"} & options[0].keys())

        app.db.node_traffic_rows = [("ready", None, None, now)]
        with unittest.mock.patch.object(app, "node_rows", return_value=nodes):
            sampling_option = app.redeem_node_options()[0]
        self.assertIsNone(sampling_option["bandwidth_percent"])

    def test_idle_node_reports_zero_bandwidth_instead_of_sampling(self):
        app = self.controller
        app.db = FakeDatabase()
        stamp = app.now_utc().isoformat(timespec="seconds")
        node = {
            "id": "idle", "name": "Idle node", "public_host": "idle.example.test",
            "public_ip": "198.51.100.20", "api_url": "http://10.0.0.20:8081",
            "enabled": 1, "state": "online", "last_seen": stamp, "api_ok": True,
            "api_checked_at": stamp, "memory_usage": 19, "disk_usage": 30,
            "capacity": 300, "bandwidth_mbps": 600, "active_instances": 0, "client_cidrs": [],
        }
        with unittest.mock.patch.object(app, "node_rows", return_value=[node]):
            option = app.redeem_node_options()[0]

        self.assertEqual(option["active_instances"], 0)
        self.assertEqual(option["bandwidth_percent"], 0.0)
        self.assertEqual(option["upload_bytes_per_second"], 0.0)
        self.assertEqual(option["download_bytes_per_second"], 0.0)

    def test_bandwidth_schema_migrates_existing_nodes_to_100_mbps(self):
        statements = self.initial_database.statements
        self.assertTrue(any(
            "alter table nodes add column if not exists bandwidth_mbps integer not null default 100" in query.lower()
            for query in statements
        ))
        self.assertTrue(any(
            "alter table nodes add column if not exists priority integer not null default 1" in query.lower()
            for query in statements
        ))
        self.assertTrue(any(
            "alter table enrollment_tokens add column if not exists bandwidth_mbps integer not null default 100" in query.lower()
            for query in statements
        ))
        self.assertTrue(any(
            "alter table licenses add column if not exists code_encrypted text" in query.lower()
            for query in statements
        ))

    def test_enrollment_bandwidth_is_stored_and_propagated_to_registered_node(self):
        app = self.controller
        app.db = FakeDatabase()
        app.sessions["enroll-session"] = "enroll-csrf"
        request = self.make_admin_form({
            "action":"enroll", "csrf_token":"enroll-csrf", "node_id":"fast-node",
            "name":"Fast node", "public_ip":"fast.example.test", "api_url":"http://10.8.0.2:8081",
            "capacity":"25", "bandwidth_mbps":"2500", "port_min":"9000", "port_max":"25000",
        })
        request.token_from_cookie = lambda: "enroll-session"
        with unittest.mock.patch.object(app.secrets, "token_urlsafe", return_value="enroll-token"):
            app.Handler.do_POST(request)
        self.assertIn("/install-node.sh", request.redirected)
        self.assertEqual(app.db.enrollment_insert_params[6], 2500)

        enrolled = self.make_request("/api/node-enroll", {
            "code":"enroll-token", "node_id":"fast-node", "api_url":"http://10.8.0.2:8081",
        })
        app.Handler.do_POST(enrolled)
        self.assertEqual(enrolled.response[0], 201)
        self.assertEqual(app.db.node_insert_params[7], 2500)

    def test_bandwidth_percent_clamps_and_marks_overloaded_node(self):
        app = self.controller
        app.db = FakeDatabase()
        now = app.now_utc()
        stamp = now.isoformat(timespec="seconds")
        node = {"id":"small-link","name":"Small link","public_ip":"198.51.100.30",
                "api_url":"http://10.0.0.30:8081","enabled":1,"state":"online","last_seen":stamp,
                "api_ok":True,"api_checked_at":stamp,"memory_usage":73.5,"disk_usage":30,
                "capacity":10,"bandwidth_mbps":1,"active_instances":1,"client_cidrs":[]}
        app.db.node_traffic_rows = [("small-link", 500_000.0, 64_000.0, now)]
        with unittest.mock.patch.object(app, "node_rows", return_value=[node]):
            option = app.redeem_node_options()[0]
        self.assertEqual(option["bandwidth_percent"], 100.0)
        self.assertTrue(option["bandwidth_overloaded"])
        self.assertEqual(option["memory_usage"], 73.5)

    def test_public_redeem_node_endpoint_returns_safe_options(self):
        app = self.controller
        request = app.Handler.__new__(app.Handler)
        request.path = "/api/redeem-nodes"
        request.response = None
        request.send_json = lambda status, body: setattr(request, "response", (status, body))
        options = [{"id":"node-a","name":"East","active_instances":2,"capacity":10,
                    "bandwidth_mbps":100,"bandwidth_percent":0.16,"bandwidth_overloaded":False,
                    "memory_usage":30.0,"upload_bytes_per_second":100.0,
                    "download_bytes_per_second":200.0,"sampled_at":"2026-12-01T00:00:00+00:00"}]
        with unittest.mock.patch.object(app, "redeem_node_options", return_value=options):
            app.Handler.do_GET(request)
        self.assertEqual(request.response, (200, {"nodes": options}))
        self.assertFalse({"address", "public_ip", "public_host", "api_url", "token_hash"} & request.response[1]["nodes"][0].keys())

    def test_selected_node_is_respected_and_unavailable_node_is_rejected(self):
        app = self.controller
        app.db = FakeDatabase()
        now = app.now_utc().isoformat(timespec="seconds")
        available = {"id":"node-a","name":"A","public_host":"a.example.test","public_ip":"198.51.100.20",
                     "api_url":"http://10.0.0.2:8081","enabled":1,"state":"online","last_seen":now,
                     "api_ok":True,"api_checked_at":now,"memory_usage":20,"disk_usage":20,
                     "capacity":5,"active_instances":1,"client_cidrs":[]}
        full = {**available,"id":"node-full","capacity":1,"active_instances":1}
        with unittest.mock.patch.object(app, "node_rows", return_value=[available, full]):
            self.assertEqual(app.choose_node("203.0.113.20", "node-a")["id"], "node-a")
            with self.assertRaises(app.SelectedNodeUnavailable):
                app.choose_node("203.0.113.20", "node-full")
            with self.assertRaises(app.SelectedNodeUnavailable):
                app.choose_node("203.0.113.20", "stale-node")

    def test_automatic_selection_uses_lowest_priority_before_load(self):
        app = self.controller
        candidates = [
            {"id": "low-priority", "priority": 2, "capacity": 100},
            {"id": "high-priority", "priority": 1, "capacity": 100},
        ]
        counts = {"low-priority": 0, "high-priority": 90}
        with unittest.mock.patch.object(app, "schedulable_node_candidates", return_value=(candidates, counts, True)):
            selected = app.choose_node()
            manually_selected = app.choose_node(requested_node_id="low-priority")

        self.assertEqual(selected["id"], "high-priority")
        self.assertEqual(manually_selected["id"], "low-priority")

    def test_unavailable_selected_node_does_not_consume_license(self):
        app = self.controller
        app.db = FakeDatabase()
        app.db.licenses["fresh-license"] = (30, "new")
        raw = b"codes=fresh-license&node_id=stale-node"
        request = app.Handler.__new__(app.Handler)
        request.path = "/redeem"
        request.client_address = ("198.51.100.20", 5000)
        request.rfile = io.BytesIO(raw)
        request.headers = {"Content-Length":str(len(raw))}
        response_headers = {}
        request.send_response = lambda status: setattr(request, "status", status)
        request.send_header = lambda key, value: response_headers.__setitem__(key, value)
        request.end_headers = lambda: None
        with unittest.mock.patch.object(app, "choose_node", side_effect=app.SelectedNodeUnavailable("所选节点暂不可用或容量已满")):
            app.Handler.do_POST(request)
        self.assertEqual(app.db.licenses["fresh-license"], (30, "new"))
        self.assertEqual(app.db.instances, {})
        self.assertEqual(request.status, 303)
        token = response_headers["Location"].removeprefix("/redeem-result/")
        self.assertIn("所选节点暂不可用", app.REDEEM_RESULTS[token][1][0].status)

    def test_redemption_reserves_and_confirms_license_in_transactions(self):
        app = self.controller
        app.db = FakeDatabase()
        app.db.licenses["fresh-license"] = (30, "new")
        node = {"id":"node-a","name":"Node A"}
        raw = b"codes=fresh-license"
        request = app.Handler.__new__(app.Handler)
        request.path = "/redeem"
        request.client_address = ("198.51.100.20", 5000)
        request.rfile = io.BytesIO(raw)
        request.headers = {"Content-Length":str(len(raw))}
        response_headers = {}
        request.send_response = lambda status: setattr(request, "status", status)
        request.send_header = lambda key, value: response_headers.__setitem__(key, value)
        request.end_headers = lambda: None
        result = {"container_id":"container-a","port":21455,"address":"radar.example.test:21455"}
        with unittest.mock.patch.object(app, "choose_node", return_value=node), unittest.mock.patch.object(app, "node_request", return_value=(201, result)) as node_call:
            app.Handler.do_POST(request)

        node_call.assert_called_once_with(node, "POST", "/v1/instances", {"instance_id":app.db.instances["fresh-license"]["id"]})
        self.assertEqual(app.db.transaction_count, 2)
        self.assertEqual(app.db.connection_context_exits, 0)
        self.assertEqual(app.db.licenses["fresh-license"][1], "used")
        self.assertEqual(app.db.instances["fresh-license"]["status"], "active")
        result_token = response_headers["Location"].removeprefix("/redeem-result/")
        self.assertEqual(app.REDEEM_RESULTS[result_token][1][0].address, result["address"])

    def test_concurrent_redemption_creates_only_one_instance_for_a_license(self):
        app = self.controller
        app.db = FakeDatabase()
        app.db.licenses["concurrent-license"] = (30, "new")
        node = {"id":"node-a","name":"Node A"}
        node_selection_barrier = threading.Barrier(2)
        create_calls = []
        request_errors = []

        def choose_same_node(_client_ip):
            node_selection_barrier.wait(timeout=5)
            return node

        def create_once(_node, _method, _path, _body):
            create_calls.append(True)
            return 201, {"container_id":"container-a","port":21455,"address":"radar.example.test:21455"}

        def redeem_request():
            request = app.Handler.__new__(app.Handler)
            request.path = "/redeem"
            request.client_address = ("198.51.100.21", 5000)
            request.rfile = io.BytesIO(b"codes=concurrent-license")
            request.headers = {"Content-Length":"24"}
            request.send_response = lambda _status: None
            request.send_header = lambda _key, _value: None
            request.end_headers = lambda: None
            try:
                app.Handler.do_POST(request)
            except Exception as error:
                request_errors.append(error)

        with unittest.mock.patch.object(app, "choose_node", side_effect=choose_same_node), unittest.mock.patch.object(app, "node_request", side_effect=create_once):
            workers = [threading.Thread(target=redeem_request) for _ in range(2)]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(timeout=10)

        self.assertFalse(any(worker.is_alive() for worker in workers))
        self.assertEqual(request_errors, [])
        self.assertEqual(len(create_calls), 1)
        self.assertEqual(app.db.licenses["concurrent-license"][1], "used")
        self.assertEqual(app.db.instances["concurrent-license"]["status"], "active")

    def test_admin_can_delete_unused_license_and_used_license_requires_instance_removal(self):
        app = self.controller
        app.db = FakeDatabase()
        request = self.make_admin_form({"action": "delete_license", "license_id": "unused-card", "csrf_token": "csrf-token"})
        app.sessions["admin-session"] = "csrf-token"
        request.token_from_cookie = lambda: "admin-session"
        with unittest.mock.patch.object(app, "delete_license", return_value=False) as delete_card:
            app.Handler.do_POST(request)
        delete_card.assert_called_once_with("unused-card")
        self.assertIn("卡密已删除", request.redirected)

        used = self.make_admin_form({"action": "delete_license", "license_id": "used-card", "csrf_token": "csrf-token"})
        used.token_from_cookie = lambda: "admin-session"
        with unittest.mock.patch.object(app, "delete_license", side_effect=ValueError("节点删除失败")):
            app.Handler.do_POST(used)
        self.assertEqual(used.response[0], 409)

    def test_admin_can_forget_unreachable_instance_only_after_explicit_confirmation(self):
        app = self.controller
        app.sessions["forget-session"] = "forget-csrf"
        request = self.make_admin_form({
            "action": "forget_unreachable_instance", "license_id": "legacy-card", "csrf_token": "forget-csrf",
        })
        request.token_from_cookie = lambda: "forget-session"
        with unittest.mock.patch.object(app, "forget_unreachable_instance", return_value=True) as forget:
            app.Handler.do_POST(request)
        forget.assert_called_once_with("legacy-card")
        self.assertIn("旧服务器容器需在该服务器上单独清理", request.redirected)

    def test_typed_license_codes_match_duration_prefix_and_alphanumeric_groups(self):
        for kind, days, expected_prefix in (
            ("activation", 30, r"CRE30[A-Z0-9]{2}"),
            ("activation", 365, r"CRE365[A-Z0-9]"),
            ("renewal", 30, r"REN30[A-Z0-9]{2}"),
            ("renewal", 360, r"REN360[A-Z0-9]"),
        ):
            with self.subTest(kind=kind, days=days):
                code = generate_card_code(kind, days)
                self.assertRegex(code, rf"^{expected_prefix}(?:-[A-Z0-9]{{4}}){{3}}$")

    def test_admin_can_update_node_bandwidth_capacity(self):
        app = self.controller
        app.db = FakeDatabase()
        app.sessions["bandwidth-session"] = "bandwidth-csrf"
        request = self.make_admin_form({
            "action": "set_node_bandwidth", "node_id": "node-a", "bandwidth_mbps": "500",
            "csrf_token": "bandwidth-csrf",
        })
        request.token_from_cookie = lambda: "bandwidth-session"
        app.Handler.do_POST(request)
        self.assertEqual(app.db.node_bandwidth_update, (500, "node-a"))
        self.assertIn("500 Mbps", request.redirected)

        invalid = self.make_admin_form({
            "action": "set_node_bandwidth", "node_id": "node-a", "bandwidth_mbps": "0",
            "csrf_token": "bandwidth-csrf",
        })
        invalid.token_from_cookie = lambda: "bandwidth-session"
        app.Handler.do_POST(invalid)
        self.assertEqual(invalid.response[0], 400)

    def test_admin_can_set_node_priority(self):
        app = self.controller
        app.db = FakeDatabase()
        app.sessions["priority-session"] = "priority-csrf"
        request = self.make_admin_form({
            "action": "set_node_priority", "node_id": "node-a", "priority": "3",
            "csrf_token": "priority-csrf",
        })
        request.token_from_cookie = lambda: "priority-session"

        app.Handler.do_POST(request)

        self.assertEqual(app.db.node_priority_update, (3, "node-a"))
        self.assertIn("数值越小越优先", request.redirected)

        invalid = self.make_admin_form({
            "action": "set_node_priority", "node_id": "node-a", "priority": "0",
            "csrf_token": "priority-csrf",
        })
        invalid.token_from_cookie = lambda: "priority-session"
        app.Handler.do_POST(invalid)
        self.assertEqual(invalid.response[0], 400)

    def test_admin_can_change_password_with_current_password_and_revoke_other_sessions(self):
        app = self.controller
        app.db = FakeDatabase()
        password_file = Path(app.ADMIN_PASSWORD_FILE)
        self.addCleanup(lambda: password_file.unlink(missing_ok=True))
        app.sessions["password-session"] = "password-csrf"
        app.sessions["other-session"] = "other-csrf"
        request = self.make_admin_form({
            "action": "change_admin_password",
            "csrf_token": "password-csrf",
            "current_password": "test-only",
            "new_password": "NewSecurePassword2026",
            "confirm_password": "NewSecurePassword2026",
        })
        request.token_from_cookie = lambda: "password-session"
        request.client_ip = lambda: "198.51.100.80"

        app.Handler.do_POST(request)

        self.assertIn("管理员密码已更新", request.redirected)
        self.assertTrue(app.verify_admin_password("NewSecurePassword2026"))
        self.assertFalse(app.verify_admin_password("test-only"))
        self.assertIn("password-session", app.sessions)
        self.assertNotIn("other-session", app.sessions)
        self.assertNotEqual(app.sessions["password-session"], "password-csrf")
        self.assertTrue(Path(app.ADMIN_PASSWORD_FILE).is_file())

    def test_admin_login_path_requires_a_safe_single_segment(self):
        app = self.controller
        self.assertEqual(app.validate_admin_login_path("/abcde"), "/abcde")
        self.assertEqual(app.validate_admin_login_path("/manage-entry-2026"), "/manage-entry-2026")
        self.assertEqual(app.validate_admin_login_path("/admin"), "/admin")
        for invalid_path in ("/four", "/two/segments-entry", "/admin/security", "/invalid.path-2026", "/path?query-2026"):
            with self.subTest(path=invalid_path), self.assertRaises(ValueError):
                app.validate_admin_login_path(invalid_path)

    def test_admin_can_update_login_path_after_password_and_csrf_checks(self):
        app = self.controller
        app.db = FakeDatabase()
        app.sessions["login-path-session"] = "login-path-csrf"
        path_file = Path(app.ADMIN_LOGIN_PATH_PENDING_FILE)
        request = self.make_admin_form({
            "action": "set_admin_login_path",
            "csrf_token": "login-path-csrf",
            "return_to": "/admin/security",
            "current_password": "test-only",
            "admin_login_path": "/manage-entry-2026",
        })
        request.token_from_cookie = lambda: "login-path-session"
        request.client_ip = lambda: "198.51.100.82"

        app.Handler.do_POST(request)

        self.assertEqual(app.ADMIN_LOGIN_PATH, "/admin")
        self.assertEqual(path_file.read_text(encoding="utf-8").strip(), "/manage-entry-2026")
        self.assertEqual(app.load_admin_login_path(), "/admin")
        self.assertEqual(app.load_pending_admin_login_path(), "/manage-entry-2026")
        self.assertEqual(app.ADMIN_LOGIN_PATH, "/admin")
        self.assertIn("已保存待生效入口：/manage-entry-2026", request.redirected)
        self.assertIn("login-path-session", app.sessions)

        invalid = self.make_admin_form({
            "action": "set_admin_login_path",
            "csrf_token": "login-path-csrf",
            "return_to": "/admin/security",
            "current_password": "test-only",
            "admin_login_path": "/bad",
        })
        invalid.token_from_cookie = lambda: "login-path-session"
        invalid.client_ip = lambda: "198.51.100.82"
        app.Handler.do_POST(invalid)
        self.assertEqual(invalid.response[0], 400)
        self.assertEqual(app.ADMIN_LOGIN_PATH, "/admin")
        self.assertEqual(app.ADMIN_PENDING_LOGIN_PATH, "/manage-entry-2026")

        wrong_password = self.make_admin_form({
            "action": "set_admin_login_path",
            "csrf_token": "login-path-csrf",
            "return_to": "/admin/security",
            "current_password": "wrong-password",
            "admin_login_path": "/another-entry-2026",
        })
        wrong_password.token_from_cookie = lambda: "login-path-session"
        wrong_password.client_ip = lambda: "198.51.100.84"
        app.Handler.do_POST(wrong_password)
        self.assertEqual(wrong_password.response[0], 403)
        self.assertEqual(app.ADMIN_LOGIN_PATH, "/admin")
        self.assertEqual(app.ADMIN_PENDING_LOGIN_PATH, "/manage-entry-2026")

    def test_admin_renewal_resolves_activation_card_text_to_its_record_id(self):
        app = self.controller
        app.db = FakeDatabase()
        app.db.licenses["CRE30XX-AAAA-BBBB-CCCC"] = (30, "used")
        app.db.license_ids["CRE30XX-AAAA-BBBB-CCCC"] = "activation-record-id"

        with unittest.mock.patch.object(app, "extend_instance_by_id", return_value=("radar.example.test:12345", "2030-01-01T00:00:00+00:00", 30)) as extend:
            result = app.extend_instance_by_code("CRE30XX-AAAA-BBBB-CCCC", 30)

        extend.assert_called_once_with("activation-record-id", 30)
        self.assertEqual(result[0], "radar.example.test:12345")

        app.db.licenses["CRE30XX-DDDD-EEEE-FFFF"] = (30, "new")
        with self.assertRaisesRegex(ValueError, "尚未兑换"):
            app.extend_instance_by_code("CRE30XX-DDDD-EEEE-FFFF", 30)

    def test_admin_renewal_form_submits_the_opening_card_code(self):
        app = self.controller
        request = self.make_admin_form({
            "activation_code": "CRE30XX-AAAA-BBBB-CCCC",
            "days": "45",
            "csrf_token": "renew-csrf",
        })
        request.path = "/admin/renew"
        request.csrf_valid = lambda form: form.get("csrf_token") == ["renew-csrf"]
        with unittest.mock.patch.object(
            app, "extend_instance_by_code",
            return_value=("radar.example.test:12345", "2030-01-01T00:00:00+00:00", 45),
        ) as extend:
            app.Handler.do_POST(request)

        extend.assert_called_once_with("CRE30XX-AAAA-BBBB-CCCC", 45)
        self.assertIn("radar.example.test:12345", request.redirected)

    def test_custom_path_is_the_only_unauthenticated_admin_login_route(self):
        app = self.controller
        app.ADMIN_LOGIN_PATH = "/manage-entry-2026"
        app.sessions.clear()

        def get_request(path):
            request = app.Handler.__new__(app.Handler)
            request.path = path
            request.response = None
            request.send_page = lambda body, status=200, headers=None: setattr(request, "response", (status, body, headers))
            request.is_admin = lambda: False
            return request

        old_entry = get_request("/admin")
        app.Handler.do_GET(old_entry)
        self.assertEqual(old_entry.response[0], 404)

        protected_page = get_request("/admin/security")
        app.Handler.do_GET(protected_page)
        self.assertEqual(protected_page.response[0], 404)

        old_node_page = get_request("/admin/nodes")
        app.Handler.do_GET(old_node_page)
        self.assertEqual(old_node_page.response[0], 404)

        protected_page = get_request("/manage-entry-2026/nodes")
        app.Handler.do_GET(protected_page)
        self.assertEqual(protected_page.response[0], 303)
        self.assertEqual(
            protected_page.response[2]["Location"],
            "/manage-entry-2026?return_to=%2Fmanage-entry-2026%2Fnodes",
        )

        login_page = get_request("/manage-entry-2026")
        app.Handler.do_GET(login_page)
        self.assertEqual(login_page.response[0], 200)
        self.assertIn("action='/manage-entry-2026'", login_page.response[1])
        self.assertIn("name=\"return_to\" value=\"/manage-entry-2026\"", login_page.response[1])

        login_with_return_path = get_request("/manage-entry-2026?return_to=%2Fmanage-entry-2026%2Fnodes")
        app.Handler.do_GET(login_with_return_path)
        self.assertEqual(login_with_return_path.response[0], 200)
        self.assertIn("name=\"return_to\" value=\"/manage-entry-2026/nodes\"", login_with_return_path.response[1])

        app.db = FakeDatabase()
        app.sessions["custom-entry-session"] = "custom-entry-csrf"
        authenticated_page = get_request("/manage-entry-2026")
        authenticated_page.headers = {"Cookie": "cluster_session=custom-entry-session"}
        authenticated_page.is_admin = lambda: app.Handler.is_admin(authenticated_page)
        app.Handler.do_GET(authenticated_page)
        self.assertEqual(authenticated_page.response[0], 200)
        self.assertIn('id="admin-page-overview"', authenticated_page.response[1])

        authenticated_nodes = get_request("/manage-entry-2026/nodes")
        authenticated_nodes.headers = {"Cookie": "cluster_session=custom-entry-session"}
        authenticated_nodes.is_admin = lambda: app.Handler.is_admin(authenticated_nodes)
        app.Handler.do_GET(authenticated_nodes)
        self.assertEqual(authenticated_nodes.response[0], 200)
        self.assertIn('id="admin-page-nodes"', authenticated_nodes.response[1])
        self.assertIn('name=\'return_to\' value=\'/manage-entry-2026/nodes\'', authenticated_nodes.response[1])

    def test_expired_admin_post_redirects_to_login_and_preserves_current_page(self):
        app = self.controller
        app.ADMIN_LOGIN_PATH = "/manage-entry-2026"
        app.sessions.clear()
        request = app.Handler.__new__(app.Handler)
        request.path = "/manage-entry-2026"
        body = b"action=change_admin_password&return_to=%2Fmanage-entry-2026%2Fsecurity"
        request.rfile = io.BytesIO(body)
        request.headers = {"Content-Length": str(len(body))}
        request.response = None
        request.send_page = lambda body, status=200, headers=None: setattr(request, "response", (status, body, headers))
        request.is_admin = lambda: False

        app.Handler.do_POST(request)

        self.assertEqual(request.response[0], 303)
        self.assertEqual(
            request.response[2]["Location"],
            "/manage-entry-2026?return_to=%2Fmanage-entry-2026%2Fsecurity",
        )

    def test_custom_admin_login_post_authenticates_and_returns_to_entry_path(self):
        app = self.controller
        app.ADMIN_LOGIN_PATH = "/manage-entry-2026"
        app.sessions.clear()
        request = app.Handler.__new__(app.Handler)
        request.path = "/manage-entry-2026"
        body = b"password=test-only&return_to=%2Fmanage-entry-2026%2Fnodes"
        request.rfile = io.BytesIO(body)
        request.headers = {"Content-Length": str(len(body))}
        request.client_ip = lambda: "198.51.100.83"
        request.is_admin = lambda: False
        request.response_headers = {}
        request.response = None
        request.send_response = lambda status: setattr(request, "status", status)
        request.send_header = lambda key, value: request.response_headers.setdefault(key, []).append(value)
        request.end_headers = lambda: None
        request.wfile = io.BytesIO()
        app.Handler.do_POST(request)

        self.assertEqual(request.status, 303)
        self.assertEqual(request.response_headers["Location"][0], "/manage-entry-2026/nodes")
        self.assertIn("Path=/", request.response_headers["Set-Cookie"][0])
        self.assertIn("Path=/admin", request.response_headers["Set-Cookie"][1])
        self.assertEqual(len(app.sessions), 1)

    def test_logout_returns_to_custom_admin_login_path(self):
        app = self.controller
        app.ADMIN_LOGIN_PATH = "/admin"
        app.ADMIN_PENDING_LOGIN_PATH = "/manage-entry-2026"
        app.save_pending_admin_login_path("/manage-entry-2026")
        app.sessions["logout-session"] = "logout-csrf"
        request = app.Handler.__new__(app.Handler)
        request.path = "/admin/logout"
        request.rfile = io.BytesIO(b"csrf_token=logout-csrf")
        request.headers = {"Content-Length": "22"}
        request.response_headers = {}
        request.send_page = lambda body, status=200, headers=None: (setattr(request, "status", status), request.response_headers.update(headers or {}))
        request.token_from_cookie = lambda: "logout-session"
        request.csrf_valid = lambda form: form.get("csrf_token") == ["logout-csrf"]

        app.Handler.do_POST(request)

        self.assertEqual(request.status, 303)
        self.assertEqual(request.response_headers["Location"], "/manage-entry-2026")
        self.assertEqual(app.ADMIN_LOGIN_PATH, "/manage-entry-2026")
        self.assertEqual(app.ADMIN_PENDING_LOGIN_PATH, "")
        self.assertFalse(Path(app.ADMIN_LOGIN_PATH_PENDING_FILE).exists())
        self.assertIn("Path=/", request.response_headers["Set-Cookie"][0])
        self.assertIn("Path=/admin", request.response_headers["Set-Cookie"][1])
        self.assertNotIn("logout-session", app.sessions)

    def test_admin_password_change_rejects_wrong_current_password_and_mismatch(self):
        app = self.controller
        app.db = FakeDatabase()
        app.sessions["password-session"] = "password-csrf"
        request = self.make_admin_form({
            "action": "change_admin_password",
            "csrf_token": "password-csrf",
            "current_password": "incorrect",
            "new_password": "NewSecurePassword2026",
            "confirm_password": "NewSecurePassword2026",
        })
        request.token_from_cookie = lambda: "password-session"
        request.client_ip = lambda: "198.51.100.81"
        app.Handler.do_POST(request)
        self.assertEqual(request.response[0], 403)
        self.assertFalse(Path(app.ADMIN_PASSWORD_FILE).exists())

        mismatch = self.make_admin_form({
            "action": "change_admin_password",
            "csrf_token": "password-csrf",
            "current_password": "test-only",
            "new_password": "NewSecurePassword2026",
            "confirm_password": "DifferentSecurePassword2026",
        })
        mismatch.token_from_cookie = lambda: "password-session"
        mismatch.client_ip = lambda: "198.51.100.81"
        app.Handler.do_POST(mismatch)
        self.assertEqual(mismatch.response[0], 400)
        self.assertFalse(Path(app.ADMIN_PASSWORD_FILE).exists())

    def test_admin_post_requires_session_bound_csrf_token(self):
        app = self.controller
        app.db = FakeDatabase()
        app.sessions["session-a"] = "csrf-a"
        request = self.make_admin_form({"action": "revoke_license", "code": "card", "csrf_token": "csrf-b"})
        request.token_from_cookie = lambda: "session-a"
        app.Handler.do_POST(request)
        self.assertEqual(request.response[0], 403)
        self.assertEqual(app.db.licenses, {})

    def test_enrollment_reports_invalid_field_and_preserves_other_values(self):
        app = self.controller
        app.db = FakeDatabase()
        app.sessions["enroll-session"] = "enroll-csrf"
        values = {
            "action": "enroll", "csrf_token": "enroll-csrf", "return_to": "/admin/enroll", "node_id": "node-a",
            "name": "Node A", "public_ip": "node.example.test", "api_url": "http://node.example.test:8081",
        }
        for fields, invalid_field in (
            (values, "api_url"),
            ({**values, "api_url": "http://10.8.0.2:8081", "port_min": "20000", "port_max": "10000"}, "port_max"),
        ):
            with self.subTest(field=invalid_field):
                request = self.make_admin_form(fields)
                request.token_from_cookie = lambda: "enroll-session"
                app.Handler.do_POST(request)
                status, html = request.response
                self.assertEqual(status, 400)
                self.assertIn('id="enroll-error"', html)
                self.assertRegex(html, rf'name="{invalid_field}"[^>]*aria-invalid="true"')
                self.assertIn('name="name" value="Node A"', html)

        request = self.make_admin_form({**values, "api_url": "http://10.8.0.2:8081"})
        request.token_from_cookie = lambda: "enroll-session"
        app.Handler.do_POST(request)
        self.assertIn("/install-node.sh", request.redirected)

    def test_admin_page_injects_csrf_token_into_each_post_form(self):
        app = self.controller
        app.db = FakeDatabase()
        app.sessions["page-session"] = "session-csrf-token"
        page = app.page("admin", csrf_token=app.sessions["page-session"], view="security")
        forms = re.findall(r"<form\b[^>]*method='post'[^>]*>(.*?)</form>", page, re.DOTALL)
        self.assertGreater(len(forms), 0)
        for form in forms:
            self.assertEqual(form.count("name='csrf_token' value='session-csrf-token'"), 1)
        self.assertIn('id="admin-page-security"', page)
        self.assertIn('name="current_password"', page)
        self.assertIn('name="new_password"', page)
        self.assertIn('name="confirm_password"', page)
        self.assertIn('name="admin_login_path"', page)
        self.assertIn('value="/admin" pattern="/[A-Za-z0-9_-]{5,64}" minlength="6"', page)
        self.assertIn('name="action" value="set_admin_login_path"', page)

        app.ADMIN_PENDING_LOGIN_PATH = "/pending-entry-2026"
        pending_page = app.page("admin", csrf_token=app.sessions["page-session"], view="security")
        self.assertIn('value="/pending-entry-2026" pattern="/[A-Za-z0-9_-]{5,64}" minlength="6"', pending_page)
        self.assertIn("退出登录时切换", pending_page)

        app.ADMIN_PENDING_LOGIN_PATH = ""
        app.ADMIN_LOGIN_PATH = "/manage-entry-2026"
        updated_page = app.page("admin", csrf_token=app.sessions["page-session"], view="security")
        self.assertIn('value="/manage-entry-2026" pattern="/[A-Za-z0-9_-]{5,64}" minlength="6"', updated_page)

        overview = app.page("admin", csrf_token=app.sessions["page-session"], view="overview")
        self.assertNotIn('name="current_password"', overview)
        self.assertIn('href="/manage-entry-2026"', overview)
        self.assertIn('name=\'return_to\' value=\'/manage-entry-2026\'', overview)
        self.assertIn('href="/manage-entry-2026/nodes"', overview)
        self.assertIn('href="/manage-entry-2026/licenses"', overview)

    def test_overview_license_counts_exclude_deleted_and_legacy_revoked_cards(self):
        app = self.controller
        app.db = FakeDatabase()

        page = app.page("admin", csrf_token="session-csrf-token", view="overview")

        count_query = next(" ".join(query.lower().split()) for query in app.db.statements if " ".join(query.lower().split()).startswith("select (select count(*) from licenses l join instances i"))
        self.assertIn("l.kind='activation'", count_query)
        self.assertIn("i.status in ('active','paused')", count_query)
        self.assertIn("i.expires_at::timestamptz > now()", count_query)
        self.assertIn("(select count(*) from licenses where status='new')", count_query)
        self.assertIn('<article class="admin-kpi"><span>有效实例</span><strong class="mono">1</strong></article>', page)
        self.assertIn('<article class="admin-kpi"><span>未使用卡密</span><strong class="mono">2</strong></article>', page)
        self.assertNotIn("卡密 · 已使用", page)

    def test_node_domain_edit_updates_existing_addresses_without_editing_agent_url(self):
        app = self.controller
        app.db = FakeDatabase()
        app.sessions["domain-session"] = "domain-csrf"
        request = self.make_admin_form({
            "action": "set_node_host", "csrf_token": "domain-csrf", "node_id": "node-a",
            "public_host": "HK1.Example.Test.",
        })
        request.token_from_cookie = lambda: "domain-session"
        app.Handler.do_POST(request)
        self.assertEqual(app.db.host_update, ("hk1.example.test", "node-a"))
        self.assertEqual(app.db.state_updates[0][1], ("hk1.example.test", "hk1.example.test", "node-a"))
        self.assertEqual(app.db.transaction_count, 1)

    def test_public_address_accepts_hostname_or_ip_and_rejects_url(self):
        app = self.controller
        self.assertEqual(app.normalize_public_host("2001:db8::1"), "2001:db8::1")
        self.assertEqual(app.node_address_prefix("2001:db8::1"), "[2001:db8::1]")
        for value in ("http://node.example.test", "node.example.test:8081", "-node.example.test", "node..test"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                app.normalize_public_host(value)

    def test_html_responses_are_not_cached(self):
        handler = self.controller.Handler.__new__(self.controller.Handler)
        headers = {}
        handler.send_response = lambda _status: None
        handler.send_header = lambda key, value: headers.__setitem__(key, value)
        handler.end_headers = lambda: None
        handler.wfile = io.BytesIO()

        self.controller.Handler.send_page(handler, "sensitive card and address")

        self.assertEqual(headers["Cache-Control"], "no-store")

    def test_session_cookie_secure_flag_matches_public_url_scheme(self):
        app = self.controller
        self.assertEqual(app.session_cookie_secure("http://172.20.223.107:8080"), "")
        self.assertEqual(app.session_cookie_secure("https://panel.example.test"), "; Secure")

    def test_argon2id_hash_takes_precedence_over_legacy_password(self):
        app = self.controller
        hashed = app.PASSWORD_HASHER.hash("管理员口令")
        with unittest.mock.patch.object(app, "ADMIN_PASSWORD_HASH", hashed):
            self.assertTrue(app.verify_admin_password("管理员口令"))
            self.assertFalse(app.verify_admin_password(app.ADMIN_PASSWORD))

    def test_admin_login_rate_limits_repeated_failed_attempts(self):
        app = self.controller
        for count in range(app.LOGIN_ATTEMPTS + 1):
            request = self.make_admin_form({"password": "incorrect"})
            request.is_admin = lambda: False
            request.client_address = ("198.51.100.70", 5000)
            request.send_page = lambda body, status=200, headers=None: setattr(request, "response", (status, headers))
            app.Handler.do_POST(request)
            self.assertEqual(request.response[0], 403 if count < app.LOGIN_ATTEMPTS else 429)
        self.assertEqual(request.response[1]["Retry-After"], str(app.LOGIN_WINDOW))

    def test_node_request_does_not_follow_agent_redirect(self):
        app = self.controller
        requested_paths = []

        class RedirectAgent(BaseHTTPRequestHandler):
            def do_GET(self):
                requested_paths.append(self.path)
                self.send_response(302 if self.path == "/v1/health" else 200)
                self.send_header("Location", "/unexpected-redirect")
                self.end_headers()

            def log_message(self, *_):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), RedirectAgent) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            node = {"id": "redirect-node", "api_url": f"http://127.0.0.1:{server.server_port}"}
            try:
                with unittest.mock.patch.dict(app.NODE_SECRETS, {"redirect-node": "test-node-credential"}):
                    with self.assertRaises(app.NodeRequestError) as raised:
                        app.node_request(node, "GET", "/v1/health")
                self.assertEqual(raised.exception.status, 302)
                self.assertEqual(requested_paths, ["/v1/health"])
            finally:
                server.shutdown()
                thread.join(timeout=5)

    def test_expired_instance_is_marked_after_node_stop_succeeds(self):
        app = self.controller
        app.db = FakeDatabase()
        app.db.expired_rows = [("instance-1", "license-1", "node-1", "active")]
        node = {"id": "node-1"}
        with unittest.mock.patch.object(app, "node_rows", return_value=[node]), unittest.mock.patch.object(app, "node_request", return_value=(200, {})) as request:
            app.expire_due_instances()
        request.assert_called_once_with(node, "POST", "/v1/instances/instance-1/stop")
        self.assertEqual(len(app.db.state_updates), 2)

    def test_paused_instance_expires_without_a_second_docker_stop(self):
        app = self.controller
        app.db = FakeDatabase()
        app.db.expired_rows = [("instance-paused", "license-paused", "node-1", "paused")]
        node = {"id": "node-1"}
        with unittest.mock.patch.object(app, "node_rows", return_value=[node]), unittest.mock.patch.object(app, "node_request") as request:
            app.expire_due_instances()
        request.assert_not_called()
        self.assertEqual(len(app.db.state_updates), 2)

    def test_expired_instance_remains_active_when_node_is_unreachable(self):
        app = self.controller
        app.db = FakeDatabase()
        app.db.expired_rows = [("instance-2", "license-2", "node-1", "active")]
        with unittest.mock.patch.object(app, "node_rows", return_value=[{"id": "node-1"}]), unittest.mock.patch.object(app, "node_request", side_effect=OSError("offline")):
            with self.assertLogs(level="ERROR"):
                app.expire_due_instances()
        self.assertEqual(app.db.state_updates, [])

    def test_disabled_node_is_still_contacted_to_expire_existing_instance(self):
        app = self.controller
        app.db = FakeDatabase()
        app.db.expired_rows = [("instance-3", "license-3", "node-1", "active")]
        disabled_node = {"id": "node-1", "enabled": 0}
        with unittest.mock.patch.object(app, "node_rows", return_value=[disabled_node]), unittest.mock.patch.object(app, "node_request", return_value=(200, {})) as request:
            app.expire_due_instances()
        request.assert_called_once_with(disabled_node, "POST", "/v1/instances/instance-3/stop")
        self.assertEqual(len(app.db.state_updates), 2)


if __name__ == "__main__":
    unittest.main()
