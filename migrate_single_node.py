#!/usr/bin/env python3
"""Adopt the original Docker containers while importing a single-server panel snapshot."""
import argparse
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import subprocess
import tempfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from card_codes import digest as card_digest, encrypt as encrypt_card_code, prefix as card_prefix


def hmac_file(path, key):
    signature = hmac.new(key.encode(), digestmod=hashlib.sha256)
    with Path(path).open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            signature.update(block)
    return signature.hexdigest()


def _write_encrypted_snapshot(source_path, destination, key):
    """Create an encrypted snapshot and a matching HMAC without exposing plaintext."""
    destination = destination.resolve()
    signature_path = Path(str(destination) + ".hmac")
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists() or signature_path.exists():
        raise FileExistsError("Choose new paths for the encrypted snapshot and its .hmac sidecar")
    encrypted_fd, encrypted_temp_name = tempfile.mkstemp(prefix=f".{destination.name}.", suffix=".tmp", dir=destination.parent)
    os.fchmod(encrypted_fd, 0o600)
    os.close(encrypted_fd)
    signature_fd, signature_temp_name = tempfile.mkstemp(prefix=f".{destination.name}.hmac.", suffix=".tmp", dir=destination.parent)
    os.fchmod(signature_fd, 0o600)
    os.close(signature_fd)
    encrypted_tmp = Path(encrypted_temp_name)
    signature_tmp = Path(signature_temp_name)
    staging_root = "/dev/shm" if Path("/dev/shm").is_dir() else None
    try:
        with tempfile.TemporaryDirectory(prefix="nexoradar-sqlite-", dir=staging_root) as staging:
            plaintext = Path(staging) / "panel.db"
            source_uri = source_path.resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(source_uri, uri=True)) as source, closing(sqlite3.connect(plaintext)) as target:
                source.backup(target)
            subprocess.run(
                ["openssl", "enc", "-aes-256-cbc", "-salt", "-pbkdf2", "-in", str(plaintext),
                 "-out", str(encrypted_tmp), "-pass", "env:BACKUP_ENCRYPTION_KEY"],
                check=True, env={**os.environ, "BACKUP_ENCRYPTION_KEY": key}, stdout=subprocess.DEVNULL,
            )
        signature = hmac_file(encrypted_tmp, key) + "\n"
        signature_tmp.write_text(signature, encoding="ascii")
        # Same-directory hard links make each published file exclusive and atomic.
        os.link(encrypted_tmp, destination)
        try:
            os.link(signature_tmp, signature_path)
        except Exception:
            destination.unlink(missing_ok=True)
            raise
    finally:
        encrypted_tmp.unlink(missing_ok=True)
        signature_tmp.unlink(missing_ok=True)


def utc_timestamp(value):
    stamp = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(timezone.utc).isoformat(timespec="seconds")


def license_ids(code):
    code_hash = card_digest(code)
    return code_hash[:32], "legacy-" + code_hash[:24]


def encrypted_sqlite_backup(source_path, destination):
    key = os.environ.get("BACKUP_ENCRYPTION_KEY", "")
    destination = Path(destination)
    if len(key) < 32:
        raise ValueError("Set BACKUP_ENCRYPTION_KEY and choose a new encrypted snapshot path")
    _write_encrypted_snapshot(Path(source_path), destination, key)


def decrypt_sqlite_snapshot(encrypted_path, destination, key):
    """Verify the sidecar before decrypting an imported SQLite snapshot."""
    encrypted_path = Path(encrypted_path)
    signature_path = Path(str(encrypted_path) + ".hmac")
    expected = signature_path.read_text(encoding="ascii").strip()
    if not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise ValueError("Encrypted SQLite snapshot signature is invalid")
    actual = hmac_file(encrypted_path, key)
    if not hmac.compare_digest(expected, actual):
        raise ValueError("Encrypted SQLite snapshot integrity check failed")
    subprocess.run(
        ["openssl", "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-in", str(encrypted_path),
         "-out", str(destination), "-pass", "env:BACKUP_ENCRYPTION_KEY"],
        check=True, env={**os.environ, "BACKUP_ENCRYPTION_KEY": key}, stdout=subprocess.DEVNULL,
    )
    os.chmod(destination, 0o600)


def snapshot(source_path, backup_path):
    source_uri = source_path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(source_uri, uri=True)) as source:
        if backup_path:
            # Exclusive creation keeps a previous backup safe if the command is rerun.
            descriptor = os.open(backup_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            os.close(descriptor)
            with closing(sqlite3.connect(backup_path)) as backup:
                source.backup(backup)
            source_uri = backup_path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(source_uri, uri=True)) as source:
        columns = {row[1] for row in source.execute("pragma table_info(licenses)")}
        days_column = "days" if "days" in columns else "30"
        expiry_column = "expires_at" if "expires_at" in columns else "null"
        return list(source.execute(f"select code,status,port,{days_column},{expiry_column} from licenses"))


def containers_by_port(inspections):
    by_port = {}
    for item in inspections:
        container_id = item.get("Id", "")
        name = item.get("Name", "").lstrip("/")
        if not re.fullmatch(r"[a-f0-9]{64}", container_id) or not name.startswith("nexoradar-"):
            continue
        bindings = item.get("HostConfig", {}).get("PortBindings") or {}
        published = item.get("NetworkSettings", {}).get("Ports") or {}
        for binding in (published.get("9000/tcp") or bindings.get("9000/tcp") or []):
            if not binding.get("HostPort"):
                continue
            port = int(binding["HostPort"])
            previous = by_port.setdefault(port, (container_id, name))
            if previous[0] != container_id:
                raise ValueError(f"Multiple legacy containers claim port {port}")
    return by_port


def prepare_records(rows, by_port):
    records = []
    for index, (code, status, port, days, expiry) in enumerate(rows, 1):
        if not code or not isinstance(days, int) or days < 1 or status not in ("new", "used", "expired", "revoked"):
            raise ValueError(f"Invalid or unfinished license at row {index}; resolve it in the single-server panel first")
        license_id, stable_instance_id = license_ids(code)
        instance_id = None
        container_id = container_name = None
        if status in ("used", "expired"):
            if status == "used" and (not expiry or port not in by_port):
                raise ValueError(f"Active license at row {index} needs a matching container and expiry (port {port})")
            if port:
                instance_id = stable_instance_id
                # The old panel deleted expired containers. A later unrelated
                # container on the same port does not prove ownership.
                if status == "used":
                    container_id, container_name = by_port[port]
                expiry = utc_timestamp(expiry) if expiry else None
        records.append((license_id, code, status, days, instance_id, container_id, port, expiry, container_name))
    return records


def update_mapping(path, mapping):
    current = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    for instance_id, container_id in mapping.items():
        if current.get(instance_id, container_id) != container_id:
            raise ValueError("Legacy map already contains a different container for an imported instance")
    combined = current | mapping
    if len(set(combined.values())) != len(combined):
        raise ValueError("A legacy container cannot belong to more than one instance")
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf-8", delete=False) as stream:
        temporary = stream.name
        json.dump(combined, stream, indent=2)
    os.replace(temporary, path)


def import_records(connection, node_id, records):
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with connection.transaction():
        node = connection.execute(
            "select coalesce(nullif(public_host,''),public_ip) from nodes where id=%s for update",
            (node_id,),
        ).fetchone()
        if not node or not node[0]:
            raise ValueError("Enroll the legacy node in the cluster before importing")
        host = f"[{node[0]}]" if ":" in node[0] and not node[0].startswith("[") else node[0]
        for index, (license_id, code, status, days, instance_id, container_id, port, expiry, container_name) in enumerate(records, 1):
            inserted = connection.execute(
                "insert into licenses(id,code_hash,code_prefix,code_encrypted,days,kind,status,created_at) values(%s,%s,%s,%s,%s,'activation',%s,%s) "
                "on conflict(code_hash) do nothing",
                (license_id, card_digest(code), card_prefix(code), encrypt_card_code(code), days, status, now),
            )
            if inserted.rowcount != 1:
                raise ValueError(f"License at row {index} already exists. No records were imported")
            if instance_id:
                if connection.execute(
                    "select 1 from instances where node_id=%s and port=%s and container_id is not null and status in ('active','creating','expired')",
                    (node_id, port),
                ).fetchone():
                    raise ValueError(f"Port {port} is already assigned on the legacy node")
                connection.execute(
                    "insert into instances(id,license_id,node_id,container_id,container_name,port,public_host,address,status,expires_at,created_at) "
                    "values(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (instance_id, license_id, node_id, container_id, container_name, port, node[0], f"{host}:{port}",
                     "active" if status == "used" else "expired", expiry, now),
                )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sqlite_path", type=Path)
    parser.add_argument("--container-inspect", type=Path, required=True)
    parser.add_argument("--legacy-map", type=Path, required=True)
    parser.add_argument("--backup", type=Path, help="Create a consistent AES-encrypted SQLite backup at this new path")
    parser.add_argument("--database-url", default=os.environ.get("DATABASE_URL"))
    parser.add_argument("--node-id")
    parser.add_argument("--prepare", action="store_true", help="Write the Agent mapping and SQLite backup")
    args = parser.parse_args()
    if args.prepare and not args.backup:
        parser.error("--prepare requires --backup")
    if not args.prepare and (not args.node_id or not (args.database_url or os.environ.get("PGHOST"))):
        parser.error("Import requires --node-id and DATABASE_URL or PostgreSQL connection environment variables")
    if not args.prepare and args.backup:
        parser.error("Run --prepare with --backup before importing the snapshot")
    try:
        inspections = json.loads(args.container_inspect.read_text(encoding="utf-8"))
        if args.prepare:
            sqlite_path = args.sqlite_path
        else:
            encryption_key = os.environ.get("BACKUP_ENCRYPTION_KEY", "")
            if len(encryption_key) < 32:
                raise ValueError("BACKUP_ENCRYPTION_KEY must be configured")
            staging_root = "/tmp" if Path("/tmp").is_dir() else None
            with tempfile.TemporaryDirectory(prefix="nexoradar-sqlite-import-", dir=staging_root) as staging:
                sqlite_path = Path(staging) / "panel.db"
                decrypt_sqlite_snapshot(args.sqlite_path, sqlite_path, encryption_key)
                records = prepare_records(snapshot(sqlite_path, None), containers_by_port(inspections))
                mapping = {record[4]: record[5] for record in records if record[5]}
                saved_mapping = json.loads(args.legacy_map.read_text(encoding="utf-8"))
                if any(saved_mapping.get(instance_id) != container_id for instance_id, container_id in mapping.items()):
                    raise ValueError("Agent mapping does not match the encrypted snapshot and Docker inventory")
                import psycopg

                connection_args = (args.database_url,) if args.database_url else ()
                with psycopg.connect(*connection_args) as connection:
                    import_records(connection, args.node_id, records)
            mapping = {record[4]: record[5] for record in records if record[5]}
        if args.prepare:
            records = prepare_records(snapshot(sqlite_path, None), containers_by_port(inspections))
            mapping = {record[4]: record[5] for record in records if record[5]}
            encrypted_sqlite_backup(args.sqlite_path, args.backup)
            update_mapping(args.legacy_map, mapping)
    except (ValueError, OSError, sqlite3.Error, subprocess.CalledProcessError) as error:
        parser.exit(1, f"{error}\n")
    print(f"{'Prepared' if args.prepare else 'Imported'} {len(records)} licenses, "
          f"{sum(record[4] is not None for record in records)} instances, {len(mapping)} existing containers")


if __name__ == "__main__":
    main()
