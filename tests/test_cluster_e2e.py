"""Opt-in controller-to-node-to-Docker redemption and expiry test."""
import importlib.util
import hashlib
import io
import json
import os
import sys
import threading
import unittest
import uuid
from datetime import timedelta
from http.server import ThreadingHTTPServer
from pathlib import Path


CLUSTER_DIR = Path(__file__).resolve().parents[1]
RUN_CLUSTER_E2E = os.environ.get("NEXORADAR_CLUSTER_E2E") == "1"


@unittest.skipUnless(RUN_CLUSTER_E2E, "run on a disposable Linux Docker host with nexoradar:latest built")
class ClusterEndToEndTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("LICENSE_HASH_KEY", "cluster-e2e-card-hash-key-at-least-32-characters")
        cls.node_id = "cluster-e2e-" + uuid.uuid4().hex
        cls.node_token = uuid.uuid4().hex + uuid.uuid4().hex
        os.environ.update({
            "ADMIN_PASSWORD":"cluster-e2e-test-password",
            "NODE_ID":cls.node_id,
            "NODE_TOKEN":cls.node_token,
            "NODE_PUBLIC_IP":"127.0.0.1",
            "NODE_PORT_MIN":"24000",
            "NODE_PORT_MAX":"25000",
            "RADAR_IMAGE":"nexoradar:latest",
            "NODE_SECRETS_FILE":f"/tmp/nexoradar-cluster-e2e-{uuid.uuid4().hex}.json",
        })

        agent_spec = importlib.util.spec_from_file_location("cluster_node_agent_e2e", CLUSTER_DIR / "node_agent.py")
        cls.agent = importlib.util.module_from_spec(agent_spec)
        sys.modules[agent_spec.name] = cls.agent
        agent_spec.loader.exec_module(cls.agent)
        cls.agent_server = ThreadingHTTPServer(("127.0.0.1", 0), cls.agent.Handler)
        cls.agent_thread = threading.Thread(target=cls.agent_server.serve_forever, daemon=True)
        cls.agent_thread.start()

        controller_spec = importlib.util.spec_from_file_location("cluster_controller_e2e", CLUSTER_DIR / "controller.py")
        cls.controller = importlib.util.module_from_spec(controller_spec)
        sys.modules[controller_spec.name] = cls.controller
        controller_spec.loader.exec_module(cls.controller)

        checked_at = cls.controller.now_utc().isoformat(timespec="seconds")
        with cls.controller.db_lock:
            cls.controller.db.execute(
                "insert into nodes(id,name,api_url,token_hash,public_ip,enabled,capacity,port_min,port_max,last_seen,active_instances,client_cidrs,api_ok,api_checked_at,created_at) "
                "values(%s,%s,%s,%s,%s,1,10,24000,25000,%s,0,'[]'::jsonb,true,%s,%s)",
                (cls.node_id,"E2E node",f"http://127.0.0.1:{cls.agent_server.server_port}",hashlib.sha256(cls.node_token.encode()).hexdigest(),"127.0.0.1",checked_at,checked_at,checked_at),
            )
        cls.controller.NODE_SECRETS[cls.node_id] = cls.node_token
        cls.license_code = None
        cls.license_id = None
        cls.instance_id = None

    @classmethod
    def tearDownClass(cls):
        app = getattr(cls, "controller", None)
        if app:
            instance_id = cls.instance_id
            if not instance_id and cls.license_id:
                with app.db_lock:
                    row = app.db.execute("select id from instances where license_id=%s", (cls.license_id,)).fetchone()
                instance_id = row[0] if row else None
            if instance_id:
                try:
                    docker = cls.agent.Docker()
                    status, content = cls.agent.instance_inspection(docker, instance_id)
                    if status == 200:
                        docker.request("DELETE", f"/containers/{json.loads(content)['Id']}?force=true&v=true")
                except OSError:
                    pass
            with app.db_lock, app.db.transaction():
                if cls.license_code:
                    app.db.execute("delete from instances where license_id=%s", (cls.license_id,))
                    app.db.execute("delete from licenses where id=%s", (cls.license_id,))
                app.db.execute("delete from nodes where id=%s", (cls.node_id,))
            app.db.close()
            sys.modules.pop("cluster_controller_e2e", None)
        if hasattr(cls, "agent_server"):
            cls.agent_server.shutdown()
            cls.agent_server.server_close()
            cls.agent_thread.join(timeout=5)
            sys.modules.pop("cluster_node_agent_e2e", None)

    def test_redeem_creates_radar_and_renewal_restores_the_stopped_radar(self):
        app = self.controller
        self.__class__.license_code = "cluster-e2e-" + uuid.uuid4().hex
        self.__class__.license_id = "cluster-e2e-id-" + uuid.uuid4().hex
        created_at = app.now_utc().isoformat(timespec="seconds")
        with app.db_lock:
            app.db.execute(
                "insert into licenses(id,code_hash,code_prefix,days,status,created_at) values(%s,%s,%s,1,'new',%s)",
                (self.license_id,app.license_digest(self.license_code),app.license_prefix(self.license_code),created_at),
            )

        raw = f"codes={self.license_code}".encode()
        request = app.Handler.__new__(app.Handler)
        request.path = "/redeem"
        request.client_address = ("127.0.0.1", 5000)
        request.rfile = io.BytesIO(raw)
        request.headers = {"Content-Length":str(len(raw))}
        response_headers = {}
        request.send_response = lambda status: setattr(request, "status", status)
        request.send_header = lambda key, value: response_headers.__setitem__(key, value)
        request.end_headers = lambda: None

        app.Handler.do_POST(request)
        self.assertEqual(request.status, 303)
        token = response_headers["Location"].removeprefix("/redeem-result/")
        self.assertTrue(app.REDEEM_RESULTS[token][1][0].address.startswith("127.0.0.1:"))

        with app.db_lock:
            row = app.db.execute("select id,status from instances where license_id=%s", (self.license_id,)).fetchone()
            license_state = app.db.execute("select status from licenses where id=%s", (self.license_id,)).fetchone()
        self.assertEqual(license_state, ("used",))
        self.assertEqual(row[1], "active")
        self.__class__.instance_id = row[0]

        expired_at = (app.now_utc() - timedelta(seconds=1)).isoformat(timespec="seconds")
        with app.db_lock, app.db.transaction():
            app.db.execute("update instances set expires_at=%s where id=%s", (expired_at,self.instance_id))
        app.expire_due_instances()

        with app.db_lock:
            instance_state = app.db.execute("select status from instances where id=%s", (self.instance_id,)).fetchone()
            license_state = app.db.execute("select status from licenses where id=%s", (self.license_id,)).fetchone()
        self.assertEqual(instance_state, ("expired",))
        self.assertEqual(license_state, ("expired",))
        docker_status, content = self.agent.instance_inspection(self.agent.Docker(), self.instance_id)
        self.assertEqual(docker_status, 200)
        stopped = json.loads(content)
        self.assertFalse(stopped["State"]["Running"])
        self.assertEqual(stopped["Name"], f"/nexoradar-{app.REDEEM_RESULTS[token][1][0].address.rpartition(':')[2]}")

        original_address = app.REDEEM_RESULTS[token][1][0].address
        address, _, days = app.extend_instance_by_id(self.license_id, 7)
        self.assertEqual((address, days), (original_address, 7))
        docker_status, content = self.agent.instance_inspection(self.agent.Docker(), self.instance_id)
        self.assertEqual(docker_status, 200)
        restored = json.loads(content)
        self.assertEqual(restored["Id"], stopped["Id"])
        self.assertTrue(restored["State"]["Running"])


if __name__ == "__main__":
    unittest.main()
