"""Opt-in smoke tests against the configured PostgreSQL database."""
import importlib.util
import hashlib
import io
import json
import os
import sys
import unittest
import unittest.mock
import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path


CLUSTER_DIR = Path(__file__).resolve().parents[1]
RUN_POSTGRES_TESTS = os.environ.get("NEXORADAR_PG_INTEGRATION") == "1"
from card_codes import decrypt as card_decrypt
from payment_gateway import sign_v1


@unittest.skipUnless(RUN_POSTGRES_TESTS, "set NEXORADAR_PG_INTEGRATION=1 with PostgreSQL available")
class PostgreSqlIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("ADMIN_PASSWORD", "postgres-integration-test")
        os.environ.setdefault("LICENSE_HASH_KEY", "postgres-integration-card-hash-key-at-least-32-chars")
        spec = importlib.util.spec_from_file_location("cluster_controller_postgres_tested", CLUSTER_DIR / "controller.py")
        cls.controller = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = cls.controller
        spec.loader.exec_module(cls.controller)

    @classmethod
    def tearDownClass(cls):
        if hasattr(cls, "controller"):
            cls.controller.db.close()
            sys.modules.pop("cluster_controller_postgres_tested", None)

    def create_online_renewal_fixture(self, suffix, *, instance_status="active", license_status="used", expiry=None):
        app = self.controller
        activation_code = "CRE30XX-" + suffix[:4].upper() + "-" + suffix[4:8].upper() + "-" + suffix[8:12].upper()
        license_id = "payment-license-" + suffix
        node_id = "payment-node-" + suffix
        instance_id = "payment-instance-" + suffix
        created_at = app.now_utc().isoformat(timespec="seconds")
        expiry = expiry or (app.now_utc() + timedelta(days=5))
        with app.db_lock, app.db.transaction():
            app.db.execute(
                "insert into nodes(id,name,api_url,token_hash,public_ip,created_at) values(%s,%s,%s,%s,%s,%s)",
                (node_id, "Online renewal test node", "http://127.0.0.1:8081", suffix, "127.0.0.1", created_at),
            )
            app.db.execute(
                "insert into licenses(id,code_hash,code_prefix,days,kind,status,created_at) values(%s,%s,%s,30,'activation',%s,%s)",
                (license_id, app.license_digest(activation_code), app.license_prefix(activation_code), license_status, created_at),
            )
            app.db.execute(
                """insert into instances(id,license_id,node_id,status,address,expires_at,created_at)
                   values(%s,%s,%s,%s,%s,%s,%s)""",
                (instance_id, license_id, node_id, instance_status, "radar.example.test:21559", expiry.isoformat(timespec="seconds"), created_at),
            )
        return activation_code, license_id, node_id, instance_id, expiry

    def remove_online_renewal_fixture(self, license_id, node_id, instance_id):
        app = self.controller
        with app.db_lock, app.db.transaction():
            orders = app.db.execute("select order_no from payment_orders where target_license_id=%s", (license_id,)).fetchall()
            order_numbers = [row[0] for row in orders]
            if order_numbers:
                app.db.execute("delete from audit_logs where target_id=any(%s)", (order_numbers,))
                app.db.execute("delete from payment_orders where target_license_id=%s", (license_id,))
            app.db.execute("delete from instances where id=%s", (instance_id,))
            app.db.execute("delete from licenses where id=%s", (license_id,))
            app.db.execute("delete from nodes where id=%s", (node_id,))

    def test_epay_callback_checks_amount_and_duplicate_callback_issues_one_card(self):
        app = self.controller
        suffix = uuid.uuid4().hex
        order_no = suffix
        trade_no = "trade-" + suffix
        license_id = None
        now = app.now_utc()
        settings = {
            "enabled": False,
            "epay_version": "v1",
            "merchant_id": "test-merchant",
            "merchant_key": "integration-merchant-secret",
        }
        with app.db_lock, app.db.transaction():
            app.db.execute(
                """insert into payment_orders(order_no,provider,kind,days,amount,currency,method,status,created_at)
                   values(%s,'epay','activation',30,45.00,'CNY','alipay','pending',%s)""",
                (order_no, now),
            )

        def callback(amount):
            values = {
                "pid": "test-merchant",
                "out_trade_no": order_no,
                "trade_no": trade_no,
                "trade_status": "TRADE_SUCCESS",
                "money": amount,
                "type": "alipay",
                "sign_type": "MD5",
            }
            values["sign"] = sign_v1(values, settings["merchant_key"])
            return values

        try:
            with unittest.mock.patch.object(app, "PAYMENT_SETTINGS", settings):
                with self.assertRaisesRegex(ValueError, "amount does not match"):
                    app.settle_epay_callback(callback("44.00"))
                self.assertEqual(app.settle_epay_callback(callback("45.00")), "success")
                self.assertEqual(app.settle_epay_callback(callback("45.00")), "success")
            with app.db_lock:
                order = app.db.execute(
                    "select status,provider_trade_no,fulfilled_license_id from payment_orders where order_no=%s",
                    (order_no,),
                ).fetchone()
                license_rows = app.db.execute(
                    "select id,code_encrypted from licenses where id=%s",
                    (order[2],),
                ).fetchall()
            self.assertEqual(order[:2], ("fulfilled", trade_no))
            self.assertEqual(len(license_rows), 1)
            license_id, encrypted_code = license_rows[0]
            self.assertTrue(card_decrypt(encrypted_code).startswith("CRE30"))
            self.assertEqual(app.find_license(card_decrypt(encrypted_code), "activation")[0], license_id)
        finally:
            with app.db_lock, app.db.transaction():
                app.db.execute("delete from audit_logs where target_id=%s", (order_no,))
                app.db.execute("delete from payment_orders where order_no=%s", (order_no,))
                if license_id:
                    app.db.execute("delete from licenses where id=%s", (license_id,))

    def test_local_test_payment_issues_one_card_and_is_disabled_by_default(self):
        app = self.controller
        suffix = uuid.uuid4().hex
        order_no = suffix
        license_id = None
        now = app.now_utc()
        with app.db_lock, app.db.transaction():
            app.db.execute(
                """insert into payment_orders(order_no,provider,kind,days,amount,currency,method,status,created_at)
                   values(%s,'test','renewal',30,45.00,'CNY','alipay','pending',%s)""",
                (order_no, now),
            )

        try:
            with self.assertRaisesRegex(ValueError, "未启用"):
                app.settle_test_payment(order_no)
            with unittest.mock.patch.object(app, "PAYMENT_TEST_MODE", True):
                self.assertEqual(app.settle_test_payment(order_no), "success")
                self.assertEqual(app.settle_test_payment(order_no), "success")
            with app.db_lock:
                order = app.db.execute(
                    "select status,provider_trade_no,fulfilled_license_id from payment_orders where order_no=%s",
                    (order_no,),
                ).fetchone()
                license_rows = app.db.execute(
                    "select id,code_encrypted from licenses where id=%s",
                    (order[2],),
                ).fetchall()
            self.assertEqual(order[:2], ("fulfilled", "local-test-" + order_no))
            self.assertEqual(len(license_rows), 1)
            license_id, encrypted_code = license_rows[0]
            self.assertTrue(card_decrypt(encrypted_code).startswith("REN30"))
        finally:
            with app.db_lock, app.db.transaction():
                app.db.execute("delete from audit_logs where target_id=%s", (order_no,))
                app.db.execute("delete from payment_orders where order_no=%s", (order_no,))
                if license_id:
                    app.db.execute("delete from licenses where id=%s", (license_id,))

    def test_local_online_renewal_creates_order_for_existing_instance(self):
        app = self.controller
        suffix = uuid.uuid4().hex
        activation_code, license_id, node_id, instance_id, _ = self.create_online_renewal_fixture(suffix)
        request = app.Handler.__new__(app.Handler)
        request.path = "/renew/pay"
        body = f"activation_code={activation_code}&method=wxpay".encode()
        request.rfile = io.BytesIO(body)
        request.headers = {"Content-Length": str(len(body))}
        request.response_headers = {}
        request.response = None
        request.send_response = lambda status: setattr(request, "status", status)
        request.send_header = lambda name, value: request.response_headers.__setitem__(name, value)
        request.end_headers = lambda: None
        request.wfile = io.BytesIO()

        try:
            with unittest.mock.patch.object(app, "PAYMENT_TEST_MODE", True), unittest.mock.patch.object(
                app,
                "PAYMENT_SETTINGS",
                {
                    "enabled": False,
                    "renewal_price": "40.00",
                    "fee_percent": "2.00",
                    "fee_fixed": "0.30",
                },
            ):
                app.Handler.do_POST(request)
            self.assertEqual(request.status, 303)
            order_no = request.response_headers["Location"].split("order=", 1)[1]
            with app.db_lock:
                order = app.db.execute(
                    "select provider,kind,days,base_amount,fee_amount,amount,method,target_license_id from payment_orders where order_no=%s",
                    (order_no,),
                ).fetchone()
            self.assertEqual(order, ("test", "renewal", 30, Decimal("40.00"), Decimal("1.10"), Decimal("41.10"), "wxpay", license_id))
        finally:
            self.remove_online_renewal_fixture(license_id, node_id, instance_id)

    def test_online_renewal_payment_extends_instance_once_on_repeated_confirmation(self):
        app = self.controller
        suffix = uuid.uuid4().hex
        _, license_id, node_id, instance_id, original_expiry = self.create_online_renewal_fixture(suffix)
        order_no = suffix
        created_at = app.now_utc().isoformat(timespec="seconds")
        with app.db_lock, app.db.transaction():
            app.db.execute(
                """insert into payment_orders(order_no,provider,kind,days,base_amount,fee_amount,amount,currency,method,status,target_license_id,created_at)
                   values(%s,'test','renewal',30,45.00,0.00,45.00,'CNY','alipay','pending',%s,%s)""",
                (order_no, license_id, created_at),
            )

        try:
            with unittest.mock.patch.object(app, "PAYMENT_TEST_MODE", True):
                self.assertEqual(app.settle_test_payment(order_no), "success")
                self.assertEqual(app.settle_test_payment(order_no), "success")
            with app.db_lock:
                order = app.db.execute(
                    "select status,provider_trade_no,fulfilled_license_id from payment_orders where order_no=%s",
                    (order_no,),
                ).fetchone()
                instance = app.db.execute("select status,expires_at from instances where id=%s", (instance_id,)).fetchone()
                license_count = app.db.execute("select count(*) from licenses where id=%s", (license_id,)).fetchone()[0]
                audit_count = app.db.execute("select count(*) from audit_logs where target_id=%s and action='payment_renewal_completed'", (order_no,)).fetchone()[0]
            self.assertEqual(order, ("fulfilled", "local-test-" + order_no, None))
            self.assertEqual(instance, ("active", (original_expiry + timedelta(days=30)).isoformat(timespec="seconds")))
            self.assertEqual(license_count, 1)
            self.assertEqual(audit_count, 1)
        finally:
            self.remove_online_renewal_fixture(license_id, node_id, instance_id)

    def test_online_renewal_restores_an_expired_instance_after_payment(self):
        app = self.controller
        suffix = uuid.uuid4().hex
        expiry = app.now_utc() - timedelta(days=1)
        _, license_id, node_id, instance_id, _ = self.create_online_renewal_fixture(
            suffix, instance_status="expired", license_status="expired", expiry=expiry,
        )
        order_no = suffix
        created_at = app.now_utc().isoformat(timespec="seconds")
        renewed_at = app.now_utc().replace(microsecond=0)
        with app.db_lock, app.db.transaction():
            app.db.execute(
                """insert into payment_orders(order_no,provider,kind,days,base_amount,fee_amount,amount,currency,method,status,target_license_id,created_at)
                   values(%s,'test','renewal',30,45.00,0.00,45.00,'CNY','wxpay','pending',%s,%s)""",
                (order_no, license_id, created_at),
            )

        try:
            with unittest.mock.patch.object(app, "PAYMENT_TEST_MODE", True), \
                 unittest.mock.patch.object(app, "now_utc", return_value=renewed_at), \
                 unittest.mock.patch.object(app, "node_request", return_value=(200, {})) as start_request:
                self.assertEqual(app.settle_test_payment(order_no), "success")
                start_request.assert_called_once_with(
                    {"id": node_id, "api_url": "http://127.0.0.1:8081"},
                    "POST",
                    f"/v1/instances/{instance_id}/start",
                )
            with app.db_lock:
                instance = app.db.execute("select status,expires_at from instances where id=%s", (instance_id,)).fetchone()
                activation_status = app.db.execute("select status from licenses where id=%s", (license_id,)).fetchone()[0]
            self.assertEqual(instance, ("active", (renewed_at + timedelta(days=30)).isoformat(timespec="seconds")))
            self.assertEqual(activation_status, "used")
        finally:
            self.remove_online_renewal_fixture(license_id, node_id, instance_id)

    def test_expiry_stops_instance_and_schedules_cleanup_five_days_later(self):
        app = self.controller
        suffix = uuid.uuid4().hex
        expiry = app.now_utc() - timedelta(seconds=1)
        _, license_id, node_id, instance_id, _ = self.create_online_renewal_fixture(suffix, expiry=expiry)

        try:
            with unittest.mock.patch.object(app, "node_request", return_value=(200, {})) as node_request:
                app.expire_due_instances()
            node_request.assert_called_once()
            self.assertEqual(node_request.call_args.args[0]["id"], node_id)
            self.assertEqual(node_request.call_args.args[1:], ("POST", f"/v1/instances/{instance_id}/stop"))
            with app.db_lock:
                instance = app.db.execute(
                    "select status,cleanup_after,container_cleaned_at from instances where id=%s",
                    (instance_id,),
                ).fetchone()
                license_status = app.db.execute("select status from licenses where id=%s", (license_id,)).fetchone()[0]
            self.assertEqual(instance[0], "expired")
            self.assertIsNone(instance[2])
            self.assertAlmostEqual(
                (instance[1] - app.now_utc()).total_seconds(),
                5 * 24 * 60 * 60,
                delta=3,
            )
            self.assertEqual(license_status, "expired")
        finally:
            self.remove_online_renewal_fixture(license_id, node_id, instance_id)

    def test_expired_container_is_deleted_after_deadline_and_retained_in_history(self):
        app = self.controller
        suffix = uuid.uuid4().hex
        _, license_id, node_id, instance_id, _ = self.create_online_renewal_fixture(
            suffix, instance_status="expired", license_status="expired",
        )
        address = "radar.example.test:21559"
        created_at = app.now_utc().isoformat(timespec="seconds")
        with app.db_lock, app.db.transaction():
            app.db.execute(
                "update instances set status='expired',address=%s,cleanup_after=%s,container_cleaned_at=null where id=%s",
                (address, app.now_utc() + timedelta(days=4), instance_id),
            )

        try:
            with unittest.mock.patch.object(app, "node_request") as node_request:
                app.expire_due_instances()
            node_request.assert_not_called()

            with app.db_lock, app.db.transaction():
                app.db.execute(
                    "update instances set cleanup_after=%s where id=%s",
                    (app.now_utc() - timedelta(seconds=1), instance_id),
                )
            with unittest.mock.patch.object(app, "node_request", side_effect=OSError("node is offline")):
                with self.assertLogs(level="ERROR"):
                    app.expire_due_instances()
            with app.db_lock:
                self.assertIsNone(app.db.execute(
                    "select container_cleaned_at from instances where id=%s", (instance_id,),
                ).fetchone()[0])

            with unittest.mock.patch.object(app, "node_request", return_value=(200, {"deleted": True})) as node_request:
                app.expire_due_instances()
            node_request.assert_called_once()
            self.assertEqual(node_request.call_args.args[0]["id"], node_id)
            self.assertEqual(node_request.call_args.args[1:], ("DELETE", f"/v1/instances/{instance_id}"))
            with app.db_lock:
                instance = app.db.execute(
                    "select status,address,container_cleaned_at from instances where id=%s",
                    (instance_id,),
                ).fetchone()
                license_status = app.db.execute("select status from licenses where id=%s", (license_id,)).fetchone()[0]
            self.assertEqual(instance[0:2], ("expired", address))
            self.assertIsNotNone(instance[2])
            self.assertEqual(license_status, "expired")
        finally:
            self.remove_online_renewal_fixture(license_id, node_id, instance_id)

    def test_pending_online_payment_defers_expired_container_cleanup(self):
        app = self.controller
        suffix = uuid.uuid4().hex
        _, license_id, node_id, instance_id, _ = self.create_online_renewal_fixture(
            suffix, instance_status="expired", license_status="expired",
        )
        order_no = suffix
        with app.db_lock, app.db.transaction():
            app.db.execute(
                "update instances set status='expired',cleanup_after=%s where id=%s",
                (app.now_utc() - timedelta(seconds=1), instance_id),
            )
            app.db.execute(
                """insert into payment_orders(order_no,provider,kind,days,amount,currency,method,status,target_license_id,created_at)
                   values(%s,'epay','renewal',30,45.00,'CNY','wxpay','pending',%s,%s)""",
                (order_no, license_id, app.now_utc()),
            )

        try:
            with unittest.mock.patch.object(app, "node_request") as node_request:
                app.expire_due_instances()
            node_request.assert_not_called()
            with app.db_lock:
                cleaned_at = app.db.execute(
                    "select container_cleaned_at from instances where id=%s", (instance_id,),
                ).fetchone()[0]
            self.assertIsNone(cleaned_at)
        finally:
            self.remove_online_renewal_fixture(license_id, node_id, instance_id)

    def test_gateway_timeout_keeps_order_pending_and_sends_customer_to_status_page(self):
        app = self.controller
        suffix = uuid.uuid4().hex
        activation_code, license_id, node_id, instance_id, _ = self.create_online_renewal_fixture(suffix)
        body = f"activation_code={activation_code}&method=wxpay".encode()
        request = app.Handler.__new__(app.Handler)
        request.path = "/renew/pay"
        request.rfile = io.BytesIO(body)
        request.headers = {"Content-Length": str(len(body))}
        request.response_headers = {}
        request.response = None
        request.client_ip = lambda: "198.51.100.10"
        request.send_response = lambda status: setattr(request, "status", status)
        request.send_header = lambda name, value: request.response_headers.__setitem__(name, value)
        request.end_headers = lambda: None
        request.wfile = io.BytesIO()

        with unittest.mock.patch.object(app, "PAYMENT_TEST_MODE", False), unittest.mock.patch.object(
            app, "PAYMENT_SETTINGS", {
                "enabled": True,
                "gateway_url": "https://pay.example.test",
                "merchant_id": "test-merchant",
                "epay_version": "v1",
                "merchant_key": "test-key",
                "renewal_price": "40.00",
                "fee_percent": "0.00",
                "fee_fixed": "0.00",
                "request_timeout_seconds": "30",
            },
        ), unittest.mock.patch.object(
            app, "PUBLIC_URL", "https://panel.example.test",
        ), unittest.mock.patch.object(
            app, "create_payment", side_effect=app.PaymentRequestTimedOut("易支付响应超时，订单状态待确认"),
        ):
            app.Handler.do_POST(request)

        self.assertEqual(request.status, 303)
        self.assertIn("/payments/return?out_trade_no=", request.response_headers["Location"])
        order_no = request.response_headers["Location"].split("out_trade_no=", 1)[1]
        try:
            with app.db_lock:
                order = app.db.execute(
                    "select status,failure_reason,amount from payment_orders where order_no=%s",
                    (order_no,),
                ).fetchone()
            self.assertEqual(order, ("pending", "gateway_timeout", Decimal("40.00")))
        finally:
            self.remove_online_renewal_fixture(license_id, node_id, instance_id)

    def test_shared_connection_survives_sequential_controller_queries(self):
        app = self.controller

        app.node_rows()
        app.node_rows()
        with app.db_lock:
            row = app.db.execute("select 1").fetchone()
            columns = app.db.execute(
                "select column_name from information_schema.columns where table_schema=current_schema() and table_name='enrollment_tokens'"
            ).fetchall()
            expiry_index = app.db.execute("select to_regclass('instances_active_expiry_idx')").fetchone()

        self.assertEqual(row, (1,))
        self.assertIn(("api_url",), columns)
        self.assertEqual(expiry_index, ("instances_active_expiry_idx",))

    def test_migration_recovers_failed_create_and_cleanup_across_worker_connections(self):
        app = self.controller
        suffix = uuid.uuid4().hex
        instance_id = "migration-" + suffix
        code = "activation-" + suffix
        license_id = "license-" + suffix
        source, target = "source-" + suffix, "target-" + suffix
        old_container_id, new_container_id = "a" * 64, "b" * 64
        stamp = app.now_utc().isoformat(timespec="seconds")
        expires_at = (app.now_utc() + timedelta(days=30)).isoformat(timespec="seconds")
        with app.db_lock, app.db.transaction():
            for node_id in (source, target):
                app.db.execute("""insert into nodes(id,name,api_url,token_hash,public_ip,public_host,capacity,last_seen,api_ok,api_checked_at,created_at)
                    values(%s,%s,'http://127.0.0.1:8081',%s,'127.0.0.1',%s,1,%s,true,%s,%s)""",
                    (node_id, node_id, suffix, f"{node_id}.example.test", stamp, stamp, stamp))
            app.db.execute("insert into licenses(id,code_hash,code_prefix,days,status,created_at) values(%s,%s,%s,30,'used',%s)", (license_id, app.license_digest(code), app.license_prefix(code), stamp))
            app.db.execute("""insert into instances(id,license_id,node_id,container_id,port,address,status,expires_at,created_at)
                values(%s,%s,%s,%s,9000,'old.example.test:9000','active',%s,%s)""",
                (instance_id, license_id, source, old_container_id, expires_at, stamp))

        def process():
            with app.connect_database() as connection:
                app.process_migration_jobs(connection)

        def due(job_id):
            app.db.execute("update jobs set next_attempt_at=now() where id=%s", (job_id,))

        def instance():
            return app.db.execute("select node_id,container_id,address,expires_at from instances where id=%s", (instance_id,)).fetchone()

        def task():
            return app.db.execute("select phase,status,attempts from jobs where id=%s", (job_id,)).fetchone()

        try:
            job_id = app.enqueue_migration(license_id, source, target)
            with self.assertRaises(ValueError):
                app.enqueue_migration(license_id, source, target)
            with app.db_lock, app.db.transaction():
                self.assertFalse(app.locked_node_capacity(app.db, target))

            target_body = {"instance_id": instance_id, "migration_id": job_id}
            with unittest.mock.patch.object(app, "node_request", side_effect=TimeoutError("response lost")) as call:
                process()
            call.assert_called_once()
            self.assertEqual(call.call_args.args[1], "POST")
            self.assertEqual(call.call_args.args[2], "/v1/instances")
            self.assertEqual(call.call_args.args[3], {**target_body, "preferred_port": 9000})
            self.assertEqual(instance(), (source, old_container_id, "old.example.test:9000", expires_at))
            self.assertEqual(task(), ("prepare", "pending", 1))

            app.db.execute("update jobs set status='running' where id=%s", (job_id,))
            due(job_id)
            with unittest.mock.patch.object(app, "node_request", return_value=(200, {"container_id": new_container_id, "port": 23000})) as call:
                process()
            call.assert_called_once()
            self.assertEqual(call.call_args.args[1], "POST")
            self.assertEqual(call.call_args.args[2], "/v1/instances")
            self.assertEqual(call.call_args.args[3], {**target_body, "preferred_port": 9000})
            self.assertEqual(instance(), (target, new_container_id, f"{target}.example.test:23000", expires_at))
            self.assertEqual(task(), ("cleanup", "cleanup", 0))
            self.assertEqual(app.db.execute("select source_port,target_port,result_message from jobs where id=%s", (job_id,)).fetchone(),
                             (9000, 23000, "原端口 9000 在目标节点不可用，已改用端口 23000"))

            with unittest.mock.patch.object(app, "node_request", side_effect=TimeoutError("source offline")) as call:
                process()
            old_path = f"/v1/instances/{instance_id}?container_id={old_container_id}"
            call.assert_called_once()
            self.assertEqual(call.call_args.args[0]["id"], source)
            self.assertEqual(call.call_args.args[1:], ("DELETE", old_path))
            self.assertEqual(task(), ("cleanup", "cleanup", 1))
            self.assertEqual(instance()[1], new_container_id)

            due(job_id)
            with unittest.mock.patch.object(app, "node_request", return_value=(200, {"deleted": False})) as call:
                process()
                process()
            call.assert_called_once()
            self.assertEqual(call.call_args.args[1:], ("DELETE", old_path))
            self.assertEqual(task(), ("cleanup", "succeeded", 1))
            self.assertEqual(app.db.execute("select status from licenses where id=%s", (license_id,)).fetchone(), ("used",))

            # A stopped restart must recover a prepare-phase job even when it has
            # exhausted retries, so the expired lease can be processed normally.
            job_id = app.enqueue_migration(license_id, target, source)
            app.db.execute("update jobs set status='needs_attention',attempts=%s where id=%s", (app.MIGRATION_MAX_ATTEMPTS, job_id))
            expired = (app.now_utc() - timedelta(days=1)).isoformat(timespec="seconds")
            app.db.execute("update instances set expires_at=%s where id=%s", (expired, instance_id))
            with unittest.mock.patch.object(app, "node_request", return_value=(200, {"deleted": True})) as call:
                process()
            call.assert_called_once()
            self.assertEqual(call.call_args.args[0]["id"], source)
            self.assertEqual(call.call_args.args[1:], ("DELETE", f"/v1/instances/{instance_id}?migration_id={job_id}"))
            self.assertEqual(task(), ("cancel", "cancelled", 0))
            self.assertEqual(instance(), (target, new_container_id, f"{target}.example.test:23000", expired))
        finally:
            with app.db_lock, app.db.transaction():
                app.db.execute("delete from audit_logs where target_id=%s", (instance_id,))
                app.db.execute("delete from jobs where instance_id=%s", (instance_id,))
                app.db.execute("delete from instances where id=%s", (instance_id,))
                app.db.execute("delete from licenses where id=%s", (license_id,))
                app.db.execute("delete from nodes where id in (%s,%s)", (source, target))

    def test_enrollment_token_consumption_rolls_back_on_failure(self):
        app = self.controller
        token_hash = uuid.uuid4().hex
        expires_at = app.now_utc() + timedelta(minutes=15)

        with app.db_lock:
            app.db.execute(
                "insert into enrollment_tokens(token_hash,node_id,name,public_ip,api_url,capacity,port_min,port_max,expires_at) "
                "values(%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (token_hash, "pg-integration-test", "PostgreSQL test", "127.0.0.1", "http://127.0.0.1:8081", 1, 9000, 9000, expires_at),
            )

        try:
            with self.assertRaisesRegex(RuntimeError, "rollback integration test"):
                with app.db_lock, app.db.transaction():
                    updated = app.db.execute(
                        "update enrollment_tokens set used_at=%s where token_hash=%s returning used_at",
                        (app.now_utc(), token_hash),
                    ).fetchone()
                    self.assertIsNotNone(updated)
                    raise RuntimeError("rollback integration test")

            with app.db_lock:
                row = app.db.execute("select used_at from enrollment_tokens where token_hash=%s", (token_hash,)).fetchone()
            self.assertEqual(row, (None,))
        finally:
            with app.db_lock:
                app.db.execute("delete from enrollment_tokens where token_hash=%s", (token_hash,))

    def test_enrollment_retry_returns_the_same_token_from_postgres(self):
        app = self.controller
        code = uuid.uuid4().hex
        node_id = "pg-enroll-" + uuid.uuid4().hex
        token_hash = hashlib.sha256(code.encode()).hexdigest()
        expires_at = app.now_utc() + timedelta(minutes=15)
        with app.db_lock:
            app.db.execute(
                "insert into enrollment_tokens(token_hash,node_id,name,public_ip,api_url,capacity,port_min,port_max,expires_at) "
                "values(%s,%s,%s,%s,%s,1,9000,25000,%s)",
                (token_hash,node_id,"Enrollment retry test","127.0.0.1","http://127.0.0.1:8081",expires_at),
            )

        original_secret = app.NODE_SECRETS.get(node_id)

        def request_enrollment():
            raw = json.dumps({"code":code,"node_id":node_id,"api_url":"http://127.0.0.1:8081"}).encode()
            request = app.Handler.__new__(app.Handler)
            request.path = "/api/node-enroll"
            request.rfile = io.BytesIO(raw)
            request.headers = {"Content-Length":str(len(raw))}
            request.send_json = lambda status, body: setattr(request, "response", (status, body))
            app.Handler.do_POST(request)
            return request.response

        try:
            first_status, first_body = request_enrollment()
            retry_status, retry_body = request_enrollment()
            self.assertEqual(first_status, 201)
            self.assertEqual(retry_status, 200)
            self.assertEqual(retry_body["NODE_TOKEN"], first_body["NODE_TOKEN"])
            with app.db_lock:
                stored = app.db.execute("select token_hash from nodes where id=%s", (node_id,)).fetchone()
            self.assertEqual(stored, (hashlib.sha256(first_body["NODE_TOKEN"].encode()).hexdigest(),))
        finally:
            if original_secret is None:
                app.NODE_SECRETS.pop(node_id, None)
            else:
                app.NODE_SECRETS[node_id] = original_secret
            app.save_node_secrets()
            with app.db_lock:
                app.db.execute("delete from nodes where id=%s", (node_id,))
                app.db.execute("delete from enrollment_tokens where token_hash=%s", (token_hash,))

    def test_redemption_handler_persists_instance_and_license_state(self):
        app = self.controller
        suffix = uuid.uuid4().hex
        license_code = "pg-test-" + suffix
        license_id = "pg-test-id-" + suffix
        node_id = "pg-test-" + suffix
        created_at = app.now_utc().isoformat(timespec="seconds")
        node = {"id":node_id,"name":"PostgreSQL test node"}
        result = {"container_id":"test-container","port":21455,"address":"radar.example.test:21455"}

        with app.db_lock:
            app.db.execute(
                "insert into nodes(id,name,api_url,token_hash,public_ip,enabled,capacity,port_min,port_max,client_cidrs,created_at,last_seen,api_ok,api_checked_at) "
                "values(%s,%s,%s,%s,%s,1,10,9000,25000,'[]'::jsonb,%s,%s,true,%s)",
                (node_id,node["name"],"http://127.0.0.1:8081",suffix,"radar.example.test",created_at,created_at,created_at),
            )
            app.db.execute(
                "insert into licenses(id,code_hash,code_prefix,days,status,created_at) values(%s,%s,%s,30,'new',%s)",
                (license_id,app.license_digest(license_code),app.license_prefix(license_code),created_at),
            )

        raw = f"codes={license_code}".encode()
        request = app.Handler.__new__(app.Handler)
        request.path = "/redeem"
        request.client_address = ("127.0.0.1", 5000)
        request.rfile = io.BytesIO(raw)
        request.headers = {"Content-Length":str(len(raw))}
        response_headers = {}
        request.send_response = lambda status: setattr(request, "status", status)
        request.send_header = lambda key, value: response_headers.__setitem__(key, value)
        request.end_headers = lambda: None

        try:
            with unittest.mock.patch.object(app, "choose_node", return_value=node), unittest.mock.patch.object(app, "node_request", return_value=(201, result)) as node_request:
                app.Handler.do_POST(request)
            node_request.assert_called_once()

            with app.db_lock:
                license_row = app.db.execute("select status from licenses where id=%s", (license_id,)).fetchone()
                instance_row = app.db.execute("select node_id,container_id,port,address,status from instances where license_id=%s", (license_id,)).fetchone()
            self.assertEqual(license_row, ("used",))
            self.assertEqual(instance_row, (node_id,"test-container",21455,"radar.example.test:21455","active"))
            self.assertEqual(request.status, 303)
        finally:
            with app.db_lock:
                app.db.execute("delete from instances where license_id=%s", (license_id,))
                app.db.execute("delete from licenses where id=%s", (license_id,))
                app.db.execute("delete from nodes where id=%s", (node_id,))

    def test_admin_generates_renewal_cards_that_cannot_create_instances(self):
        app = self.controller
        session = uuid.uuid4().hex
        csrf = uuid.uuid4().hex
        app.sessions[session] = csrf
        codes = []

        def submit(path, raw):
            request = app.Handler.__new__(app.Handler)
            request.path = path
            request.headers = {"Content-Length": str(len(raw)), "Cookie": f"cluster_session={session}"}
            request.rfile = io.BytesIO(raw)
            request.send_response = lambda status: setattr(request, "status", status)
            request.response_headers = {}
            request.send_header = lambda key, value: request.response_headers.__setitem__(key, value)
            request.end_headers = lambda: None
            request.wfile = io.BytesIO()
            app.Handler.do_POST(request)
            return request

        try:
            generated = submit("/admin", f"action=generate&count=2&days=14&kind=renewal&csrf_token={csrf}".encode())
            self.assertEqual(generated.status, 303)
            codes = app.ADMIN_NOTICES.pop(session).splitlines()[1:]
            self.assertEqual(len(codes), 2)
            self.assertRegex(codes[0], r"^REN14[A-Z0-9]{2}(?:-[A-Z0-9]{4}){3}$")
            with app.db_lock:
                hashes = [app.license_digest(code) for code in codes]
                rows = app.db.execute("select days,kind,status from licenses where code_hash=any(%s)", (hashes,)).fetchall()
                encrypted = app.db.execute("select code_encrypted from licenses where code_hash=%s", (hashes[0],)).fetchone()[0]
            self.assertEqual(rows, [(14, "renewal", "new")] * 2)
            self.assertEqual(card_decrypt(encrypted), codes[0])

            attempt = submit("/redeem", f"codes={codes[0]}".encode())
            token = attempt.response_headers["Location"].removeprefix("/redeem-result/")
            self.assertEqual(app.REDEEM_RESULTS[token][1][0].status, "开通卡密无效")
        finally:
            app.sessions.pop(session, None)
            if codes:
                with app.db_lock:
                    app.db.execute("delete from licenses where code_hash=any(%s)", (hashes,))

    def test_legacy_public_card_renewal_redirects_without_changing_instance(self):
        app = self.controller
        suffix = uuid.uuid4().hex
        activation_code = "pg-renew-activation-" + suffix
        renewal_code = "pg-renew-code-" + suffix
        activation_id, renewal_id = "activation-" + suffix, "renewal-" + suffix
        node_id = "pg-renew-node-" + suffix
        instance_id = "pg-renew-instance-" + suffix
        original_expiry = app.now_utc() + timedelta(days=5)
        now_text = app.now_utc().isoformat(timespec="seconds")
        with app.db_lock:
            app.db.execute("insert into nodes(id,name,api_url,token_hash,public_ip,created_at) values(%s,%s,%s,%s,%s,%s)", (node_id,"Renewal test node","http://127.0.0.1:8081",suffix,"127.0.0.1",now_text))
            app.db.execute("insert into licenses(id,code_hash,code_prefix,days,status,created_at) values(%s,%s,%s,30,'used',%s)", (activation_id,app.license_digest(activation_code),app.license_prefix(activation_code),now_text))
            app.db.execute("insert into licenses(id,code_hash,code_prefix,days,kind,status,created_at) values(%s,%s,%s,14,'renewal','new',%s)", (renewal_id,app.license_digest(renewal_code),app.license_prefix(renewal_code),now_text))
            app.db.execute("insert into instances(id,license_id,node_id,status,address,expires_at,created_at) values(%s,%s,%s,'active',%s,%s,%s)", (instance_id,activation_id,node_id,"radar.example.test:21455",original_expiry.isoformat(timespec="seconds"),now_text))

        def submit_renewal():
            raw = f"activation_code={activation_code}&renewal_code={renewal_code}".encode()
            request = app.Handler.__new__(app.Handler)
            request.path = "/renew"
            request.headers = {"Content-Length":str(len(raw))}
            request.rfile = io.BytesIO(raw)
            request.status = None
            request.response_headers = {}
            request.send_response = lambda status: setattr(request,"status",status)
            request.send_header = lambda key,value: request.response_headers.__setitem__(key, value)
            request.end_headers = lambda: None
            request.wfile = io.BytesIO()
            app.Handler.do_POST(request)
            return request

        try:
            first = submit_renewal()
            self.assertEqual(first.status, 303)
            self.assertEqual(first.response_headers["Location"], "/renew/pay")
            with app.db_lock:
                expiry_row = app.db.execute("select expires_at from instances where id=%s", (instance_id,)).fetchone()
                renewal_state = app.db.execute("select status from licenses where id=%s", (renewal_id,)).fetchone()
            self.assertEqual(datetime.fromisoformat(expiry_row[0]), original_expiry.replace(microsecond=0))
            self.assertEqual(renewal_state, ("new",))

            second = submit_renewal()
            self.assertEqual(second.status, 303)
            self.assertEqual(second.response_headers["Location"], "/renew/pay")
            with app.db_lock:
                after_retry = app.db.execute("select expires_at from instances where id=%s", (instance_id,)).fetchone()
            self.assertEqual(after_retry, expiry_row)
        finally:
            with app.db_lock:
                app.db.execute("delete from instances where id=%s", (instance_id,))
                app.db.execute("delete from licenses where id in (%s,%s)", (activation_id,renewal_id))
                app.db.execute("delete from nodes where id=%s", (node_id,))

    def test_expired_renewal_restores_original_container_or_preserves_expired_state(self):
        app = self.controller
        suffix = uuid.uuid4().hex
        node_id = "pg-node-" + suffix
        activation_code = "pg-card-" + suffix
        license_id = "pg-card-id-" + suffix
        instance_id = "pg-instance-" + suffix
        address = "node.example.test:21455"
        now = app.now_utc().replace(microsecond=0)
        original_expiry = (now - timedelta(days=5)).isoformat()
        with app.db_lock, app.db.transaction():
            app.db.execute(
                "insert into nodes(id,name,api_url,token_hash,public_ip,created_at) values(%s,%s,%s,%s,%s,%s)",
                (node_id, "Renewal test node", "http://127.0.0.1:8081", suffix, "node.example.test", now.isoformat()),
            )
            app.db.execute(
                "insert into licenses(id,code_hash,code_prefix,days,status,created_at) values(%s,%s,%s,30,'expired',%s)",
                (license_id,app.license_digest(activation_code),app.license_prefix(activation_code), now.isoformat()),
            )
            app.db.execute(
                "insert into instances(id,license_id,node_id,status,address,expires_at,created_at) values(%s,%s,%s,'expired',%s,%s,%s)",
                (instance_id, license_id, node_id, address, original_expiry, now.isoformat()),
            )
        try:
            with unittest.mock.patch.object(app, "node_request", side_effect=app.NodeRequestError(404, '{"error":"not found"}')):
                with self.assertRaisesRegex(ValueError, "恢复失败"):
                    app.extend_instance(activation_code, 7)
            with unittest.mock.patch.object(app, "node_request", side_effect=app.NodeRequestError(404, '{"code":"instance_not_found"}')):
                with self.assertRaisesRegex(ValueError, "已删除"):
                    app.extend_instance(activation_code, 7)
            with app.db_lock:
                instance = app.db.execute("select status,expires_at from instances where id=%s", (instance_id,)).fetchone()
                license_status = app.db.execute("select status from licenses where id=%s", (license_id,)).fetchone()
            self.assertEqual(instance, ("expired", original_expiry))
            self.assertEqual(license_status, ("expired",))

            with unittest.mock.patch.object(app, "node_request", return_value=(200, {})) as start_call, \
                 unittest.mock.patch.object(app, "now_utc", return_value=now):
                result = app.extend_instance(activation_code, 7)
            self.assertEqual(start_call.call_args.args[1:], ("POST", f"/v1/instances/{instance_id}/start"))
            self.assertEqual(result, (address, (now + timedelta(days=7)).isoformat(), 7))
            with app.db_lock:
                self.assertEqual(app.db.execute("select status from licenses where id=%s", (license_id,)).fetchone(), ("used",))
                self.assertEqual(app.db.execute("select status from instances where id=%s", (instance_id,)).fetchone(), ("active",))
        finally:
            with app.db_lock, app.db.transaction():
                app.db.execute("delete from instances where id=%s", (instance_id,))
                app.db.execute("delete from licenses where id=%s", (license_id,))
                app.db.execute("delete from nodes where id=%s", (node_id,))

    def test_admin_delete_removes_license_and_instance_only_after_node_confirms_deletion(self):
        app = self.controller
        suffix = uuid.uuid4().hex
        node_id = "delete-node-" + suffix
        activation_code = "delete-card-" + suffix
        license_id = "delete-license-" + suffix
        instance_id = "delete-instance-" + suffix
        now = app.now_utc().isoformat(timespec="seconds")
        with app.db_lock, app.db.transaction():
            app.db.execute(
                "insert into nodes(id,name,api_url,token_hash,public_ip,created_at) values(%s,%s,%s,%s,%s,%s)",
                (node_id, "Delete test node", "http://127.0.0.1:8081", suffix, "node.example.test", now),
            )
            app.db.execute(
                "insert into licenses(id,code_hash,code_prefix,days,status,created_at) values(%s,%s,%s,30,'used',%s)",
                (license_id, app.license_digest(activation_code), app.license_prefix(activation_code), now),
            )
            app.db.execute(
                "insert into instances(id,license_id,node_id,status,created_at) values(%s,%s,%s,'active',%s)",
                (instance_id, license_id, node_id, now),
            )
        try:
            with unittest.mock.patch.object(app, "node_request", side_effect=OSError("node is offline")):
                with self.assertRaisesRegex(ValueError, "无法确认"):
                    app.delete_license(license_id)
            with app.db_lock:
                self.assertEqual(app.db.execute("select status from licenses where id=%s", (license_id,)).fetchone(), ("used",))
                self.assertEqual(app.db.execute("select status from instances where id=%s", (instance_id,)).fetchone(), ("active",))
            with unittest.mock.patch.object(app, "node_request", return_value=(200, {"deleted": True})) as delete_call:
                self.assertTrue(app.delete_license(license_id))
            self.assertEqual(delete_call.call_args.args[1:], ("DELETE", f"/v1/instances/{instance_id}"))
            with app.db_lock:
                self.assertIsNone(app.db.execute("select status from licenses where id=%s", (license_id,)).fetchone())
                self.assertIsNone(app.db.execute("select status from instances where id=%s", (instance_id,)).fetchone())
                self.assertEqual(app.db.execute("select action from audit_logs where target_id=%s", (license_id,)).fetchone(), ("delete_license",))
        finally:
            with app.db_lock, app.db.transaction():
                app.db.execute("delete from audit_logs where target_id=%s", (license_id,))
                app.db.execute("delete from instances where id=%s", (instance_id,))
                app.db.execute("delete from licenses where id=%s", (license_id,))
                app.db.execute("delete from nodes where id=%s", (node_id,))

    def test_admin_can_pause_resume_and_delete_a_paused_instance(self):
        app = self.controller
        suffix = uuid.uuid4().hex
        node_id = "paused-node-" + suffix
        activation_code = "pause-card-" + suffix
        license_id = "pause-license-" + suffix
        instance_id = "pause-instance-" + suffix
        expiry = (app.now_utc() + timedelta(days=5)).isoformat(timespec="seconds")
        now = app.now_utc().isoformat(timespec="seconds")
        with app.db_lock, app.db.transaction():
            app.db.execute(
                "insert into nodes(id,name,api_url,token_hash,public_ip,created_at) values(%s,%s,%s,%s,%s,%s)",
                (node_id, "Pause test node", "http://127.0.0.1:8081", suffix, "node.example.test", now),
            )
            app.db.execute(
                "insert into licenses(id,code_hash,code_prefix,days,status,created_at) values(%s,%s,%s,30,'used',%s)",
                (license_id, app.license_digest(activation_code), app.license_prefix(activation_code), now),
            )
            app.db.execute(
                "insert into instances(id,license_id,node_id,status,expires_at,created_at) values(%s,%s,%s,'active',%s,%s)",
                (instance_id, license_id, node_id, expiry, now),
            )
        node = {"id": node_id, "api_url": "http://127.0.0.1:8081"}
        try:
            with unittest.mock.patch.object(app, "node_rows", return_value=[node]), unittest.mock.patch.object(
                app, "node_request", return_value=(200, {})
            ) as node_call:
                self.assertEqual(app.set_instance_paused(license_id, True), "paused")
                with app.db_lock:
                    self.assertEqual(app.db.execute("select status from instances where id=%s", (instance_id,)).fetchone(), ("paused",))
                    self.assertEqual(app.db.execute("select status from licenses where id=%s", (license_id,)).fetchone(), ("used",))

                self.assertEqual(app.set_instance_paused(license_id, False), "active")
                self.assertEqual(node_call.call_args.args[2], f"/v1/instances/{instance_id}/start")
                with app.db_lock:
                    self.assertEqual(app.db.execute("select status from instances where id=%s", (instance_id,)).fetchone(), ("active",))

                self.assertEqual(app.set_instance_paused(license_id, True), "paused")
                node_call.reset_mock()
                self.assertTrue(app.delete_license(license_id))
                self.assertEqual(node_call.call_args.args[1:], ("DELETE", f"/v1/instances/{instance_id}"))
                with app.db_lock:
                    self.assertIsNone(app.db.execute("select status from instances where id=%s", (instance_id,)).fetchone())
                    self.assertIsNone(app.db.execute("select status from licenses where id=%s", (license_id,)).fetchone())
        finally:
            with app.db_lock, app.db.transaction():
                app.db.execute("delete from audit_logs where target_id=%s", (license_id,))
                app.db.execute("delete from instances where id=%s", (instance_id,))
                app.db.execute("delete from licenses where id=%s", (license_id,))
                app.db.execute("delete from nodes where id=%s", (node_id,))


if __name__ == "__main__":
    unittest.main()
