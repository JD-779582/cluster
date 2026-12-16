import os
import unittest
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4
os.environ.setdefault("LICENSE_HASH_KEY", "unit-test-license-hash-key-at-least-thirty-two")
from card_codes import digest as card_digest


@unittest.skipUnless(os.environ.get("NEXORADAR_PG_INTEGRATION") == "1", "requires isolated PostgreSQL")
class ProvisioningTests(unittest.TestCase):
    def test_worker_confirms_original_instance_and_samples_its_traffic(self):
        import controller as app

        instance_id = uuid4().hex
        code, node_id = instance_id + "-code", instance_id + "-node"
        container_id = "a" * 64
        start = app.now_utc()
        when = start.isoformat(timespec="seconds")
        node = {
            "id": node_id, "name": "Test node", "public_host": "radar.example.test",
            "enabled": 1, "state": "online", "last_seen": when, "api_ok": True, "api_checked_at": when,
        }
        with app.db_lock, app.db.transaction():
            app.db.execute(
                "insert into nodes(id,name,api_url,token_hash,public_ip,public_host,created_at) "
                "values(%s,'Test node','http://127.0.0.1:8081','test','203.0.113.1','radar.example.test',%s)",
                (node_id, when),
            )
            app.db.execute(
                "insert into licenses(id,code_hash,code_prefix,days,kind,status,created_at) values(%s,%s,'test',30,'activation','creating',%s)",
                (code, card_digest(code), when),
            )
            app.db.execute(
                "insert into instances(id,license_id,node_id,status,created_at) values(%s,%s,%s,'creating',%s)",
                (instance_id, code, node_id, when),
            )
        try:
            with patch.object(app, "node_request", side_effect=TimeoutError) as call:
                self.assertIsNone(app.provision_instance(node, instance_id, code, 30))
                self.assertEqual(call.call_count, 2)
                self.assertIsNone(app.provision_instance(node, instance_id, code, 30))
                self.assertEqual(call.call_count, 2)
            with app.db_lock:
                attempts, state = app.db.execute(
                    "select create_attempts,status from instances where id=%s", (instance_id,),
                ).fetchone()
                self.assertEqual((attempts, state), (1, "creating"))
                app.db.execute("update instances set create_retry_at=now() where id=%s", (instance_id,))
            response = {"container_id": container_id, "port": 21455}
            with patch.object(app, "node_rows", return_value=[node]), patch.object(
                app, "node_request", side_effect=[TimeoutError, (200, response)],
            ) as call:
                app.process_pending_creations()
                app.process_pending_creations()
                self.assertEqual(call.call_count, 2)
                self.assertEqual(call.call_args_list[0].args[3], {"instance_id": instance_id})
                self.assertEqual(call.call_args_list[1].args[2], f"/v1/instances/{instance_id}")
            with app.db_lock:
                address, expiry, state = app.db.execute(
                    "select address,expires_at,status from instances where id=%s", (instance_id,),
                ).fetchone()
                self.assertEqual((address, state), ("radar.example.test:21455", "active"))
                self.assertGreaterEqual(expiry, (start + timedelta(days=30)).isoformat(timespec="seconds"))
                self.assertEqual(app.db.execute("select status from licenses where id=%s", (code,)).fetchone(), ("used",))

            counters = [
                {instance_id: {"container_id": candidate, "rx_bytes": rx, "tx_bytes": tx}}
                for candidate, rx, tx in ((container_id, 200, 100), ("b" * 64, 900, 900), (container_id, 500, 700))
            ]
            with patch.object(app, "node_rows", return_value=[node]), patch.object(
                app, "node_request", side_effect=[(200, entry) for entry in counters],
            ), patch.object(app, "node_is_reachable", return_value=True), patch.object(
                app, "now_utc", side_effect=[start, start + timedelta(seconds=5), start + timedelta(seconds=10)],
            ):
                for _ in counters:
                    app.refresh_node_traffic()
            with app.db_lock:
                self.assertEqual(app.db.execute(
                    "select traffic_rx,traffic_tx,traffic_upload_rate,traffic_download_rate from instances where id=%s",
                    (instance_id,),
                ).fetchone(), (500, 700, 60, 30))
        finally:
            with app.db_lock, app.db.transaction():
                app.db.execute("delete from instances where id=%s", (instance_id,))
                app.db.execute("delete from licenses where id=%s", (code,))
                app.db.execute("delete from nodes where id=%s", (node_id,))
