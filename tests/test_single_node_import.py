import json
import hashlib
import hmac
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import uuid
os.environ.setdefault("LICENSE_HASH_KEY", "unit-test-license-hash-key-at-least-thirty-two")
from contextlib import ExitStack
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

from card_codes import decrypt as card_decrypt, digest as card_digest
from migrate_plaintext_cards import verify_encrypted_backup
from migrate_single_node import (
    containers_by_port,
    decrypt_sqlite_snapshot,
    encrypted_sqlite_backup,
    import_records,
    prepare_records,
    snapshot,
    update_mapping,
)


CONTAINER = "a" * 64
INVENTORY = [{
    "Name": "/nexoradar-9",
    "Id": CONTAINER,
    "HostConfig": {"PortBindings": {"9000/tcp": [{"HostPort": "9009"}]}},
}]


class ImportTests(unittest.TestCase):
    def test_snapshot_preparation_imports_without_postgres_or_cryptography_packages(self):
        code = (
            "import os,sys; "
            "sys.path.insert(0,sys.argv[1]); "
            "os.environ['LICENSE_HASH_KEY']='unit-test-license-hash-key-at-least-thirty-two'; "
            "import migrate_single_node"
        )
        subprocess.run(
            [sys.executable, "-S", "-c", code, str(Path(__file__).resolve().parents[1])],
            check=True,
            stdout=subprocess.DEVNULL,
        )

    @unittest.skipUnless(os.environ.get("NEXORADAR_CLUSTER_E2E") == "1", "requires an isolated Docker daemon")
    def test_agent_finds_live_container_by_imported_physical_id(self):
        from test_migration_http import start_server
        import node_agent as agent

        name = "nexoradar-import-test-" + uuid.uuid4().hex
        try:
            container_id = subprocess.check_output(
                ["docker", "run", "-d", "--name", name, "-p", "127.0.0.1::9000", "nexoradar:latest"],
                text=True,
            ).strip()
            inventory = json.loads(subprocess.check_output(["docker", "inspect", container_id], text=True))
            port = int(inventory[0]["NetworkSettings"]["Ports"]["9000/tcp"][0]["HostPort"])
            records = prepare_records(
                [("imported-test-card", "used", port, 30, "2032-01-01T00:00:00Z")],
                containers_by_port(inventory),
            )
            instance_id = records[0][4]
            with ExitStack() as resources:
                directory = Path(resources.enter_context(tempfile.TemporaryDirectory()))
                mapping = directory / "legacy.json"
                update_mapping(mapping, {instance_id: container_id})
                resources.enter_context(patch.object(agent, "LEGACY_MAP", str(mapping)))
                api = start_server(agent.Handler, resources)
                connection = HTTPConnection("127.0.0.1", api, timeout=20)
                resources.callback(connection.close)
                connection.request("GET", f"/v1/instances/{instance_id}", headers={"Authorization": f"Bearer {agent.TOKEN}"})
                response = connection.getresponse()
                result = json.loads(response.read())
                self.assertEqual(response.status, 200, result)
                self.assertEqual((result["container_id"], result["port"], result["container_name"]), (container_id, port, name))
        finally:
            subprocess.run(["docker", "rm", "-f", name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def test_snapshot_reads_wal_and_maps_only_used_containers(self):
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "panel.db"
            backup = Path(temp) / "backup.db"
            with sqlite3.connect(source) as live:
                live.execute("pragma journal_mode=wal")
                live.execute("create table licenses(code,status,port,days,expires_at)")
                live.executemany("insert into licenses values(?,?,?,?,?)", [
                    ("opened", "used", 9009, 30, "2032-01-01T08:00:00+08:00"),
                    ("expired", "expired", 9010, 30, "2023-01-01T00:00:00"),
                    ("new", "new", None, 7, None),
                ])
                live.commit()
                records = prepare_records(snapshot(source, backup), containers_by_port(INVENTORY))
            live.close()
            self.assertEqual(records[0][5:], (CONTAINER, 9009, "2032-01-01T00:00:00+00:00", "nexoradar-9"))
            self.assertIsNone(records[1][5])
            self.assertIsNone(records[2][4])
            mapping_file = Path(temp) / "legacy.json"
            update_mapping(mapping_file, {records[0][4]: records[0][5]})
            self.assertEqual(json.loads(mapping_file.read_text()), {records[0][4]: CONTAINER})
            with self.assertRaises(FileExistsError):
                snapshot(source, backup)

    def test_active_card_requires_original_container(self):
        with self.assertRaisesRegex(ValueError, "matching container"):
            prepare_records([("opened", "used", 9009, 30, "2032-01-01")], {})

    @unittest.skipUnless(shutil.which("openssl"), "requires OpenSSL")
    def test_encrypted_snapshot_is_authenticated_and_exclusive(self):
        key = "test-backup-encryption-key-longer-than-32-characters"
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "panel.db"
            encrypted = Path(temp) / "panel.db.enc"
            decrypted = Path(temp) / "decrypted.db"
            with sqlite3.connect(source) as connection:
                connection.execute("create table licenses(code,status,port,days,expires_at)")
                connection.execute("insert into licenses values('private-code','new',null,30,null)")
            with patch.dict(os.environ, {"BACKUP_ENCRYPTION_KEY": key}):
                encrypted_sqlite_backup(source, encrypted)
                self.assertEqual(encrypted.stat().st_mode & 0o777, 0o600)
                self.assertEqual(Path(str(encrypted) + ".hmac").stat().st_mode & 0o777, 0o600)
                self.assertNotIn(b"private-code", encrypted.read_bytes())
                decrypt_sqlite_snapshot(encrypted, decrypted, key)
                with sqlite3.connect(decrypted) as connection:
                    self.assertEqual(connection.execute("select code from licenses").fetchone(), ("private-code",))
                with self.assertRaises(FileExistsError):
                    encrypted_sqlite_backup(source, encrypted)
                damaged = Path(temp) / "damaged.enc"
                damaged.write_bytes(encrypted.read_bytes() + b"x")
                Path(str(damaged) + ".hmac").write_text(Path(str(encrypted) + ".hmac").read_text())
                with self.assertRaisesRegex(ValueError, "integrity check"):
                    decrypt_sqlite_snapshot(damaged, Path(temp) / "damaged.db", key)

    def test_plaintext_card_migration_requires_a_matching_encrypted_backup(self):
        key = "test-backup-encryption-key-longer-than-32-characters"
        with tempfile.TemporaryDirectory() as temp:
            backup = Path(temp) / "postgres.dump.enc"
            backup.write_bytes(b"encrypted postgres dump")
            signature = hmac.new(key.encode(), backup.read_bytes(), hashlib.sha256).hexdigest()
            Path(str(backup) + ".hmac").write_text(signature + "\n", encoding="ascii")
            with patch.dict(os.environ, {"BACKUP_ENCRYPTION_KEY": key}):
                self.assertEqual(verify_encrypted_backup(backup), backup)
                backup.write_bytes(b"modified dump")
                with self.assertRaisesRegex(ValueError, "integrity check"):
                    verify_encrypted_backup(backup)

    @unittest.skipUnless(os.environ.get("NEXORADAR_PG_INTEGRATION") == "1", "requires an isolated PostgreSQL database")
    def test_postgres_import_preserves_container_and_rolls_back_duplicate(self):
        from controller import connect_database

        marker = uuid.uuid4().hex
        code = marker + "-used"
        unused = marker + "-new"
        records = prepare_records([(code, "used", 9009, 30, "2032-01-01T00:00:00Z")], containers_by_port(INVENTORY))
        with connect_database() as connection:
            try:
                connection.execute(
                    "insert into nodes(id,name,api_url,token_hash,public_ip,public_host,created_at) "
                    "values(%s,'Legacy','http://127.0.0.1:8081','test','203.0.113.1','legacy.example.test','')",
                    (marker,),
                )
                import_records(connection, marker, records)
                instance = connection.execute(
                    "select id,container_id,address,status,container_name from instances where license_id=%s", (records[0][0],),
                ).fetchone()
                self.assertEqual(instance, (records[0][4], CONTAINER, "legacy.example.test:9009", "active", "nexoradar-9"))
                encrypted_code = connection.execute(
                    "select code_encrypted from licenses where id=%s", (records[0][0],),
                ).fetchone()[0]
                self.assertEqual(card_decrypt(encrypted_code), code)
                with self.assertRaisesRegex(ValueError, "already exists"):
                    import_records(connection, marker, [("new-license", unused, "new", 30, None, None, None, None, None), *records])
                self.assertIsNone(connection.execute("select 1 from licenses where code_hash=%s", (card_digest(unused),)).fetchone())
            finally:
                connection.execute("delete from instances where node_id=%s", (marker,))
                connection.execute("delete from licenses where id=%s", (records[0][0],))
                connection.execute("delete from nodes where id=%s", (marker,))
