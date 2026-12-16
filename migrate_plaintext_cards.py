#!/usr/bin/env python3
"""Atomically replace legacy PostgreSQL plaintext card codes with keyed digests."""
import argparse
import hashlib
import hmac
import os
import secrets
from pathlib import Path

import psycopg
from card_codes import digest, encrypt, prefix


def hmac_file(path, key):
    signature = hmac.new(key.encode(), digestmod=hashlib.sha256)
    with Path(path).open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            signature.update(block)
    return signature.hexdigest()


def verify_encrypted_backup(destination):
    key = os.environ.get("BACKUP_ENCRYPTION_KEY", "")
    if len(key) < 32:
        raise ValueError("Set BACKUP_ENCRYPTION_KEY to at least 32 random characters")
    signature_path = Path(str(destination) + ".hmac")
    if not destination.is_file() or not signature_path.is_file():
        raise ValueError("Create an encrypted PostgreSQL backup with backup-postgres.sh first")
    expected = signature_path.read_text(encoding="ascii").strip()
    if len(expected) != 64 or any(char not in "0123456789abcdef" for char in expected):
        raise ValueError("Encrypted PostgreSQL backup signature is invalid")
    actual = hmac_file(destination, key)
    if not hmac.compare_digest(expected, actual):
        raise ValueError("Encrypted PostgreSQL backup integrity check failed")
    return destination


def migrate():
    with psycopg.connect(os.environ.get("DATABASE_URL", "")) as connection:
        with connection.transaction():
            connection.execute("select pg_advisory_xact_lock(%s)", (748281904152711,))
            columns = {
                row[0] for row in connection.execute(
                    "select column_name from information_schema.columns "
                    "where table_schema=current_schema() and table_name='licenses'"
                ).fetchall()
            }
            if not columns:
                raise ValueError("licenses table does not exist")
            if "code" not in columns:
                return "already-migrated", 0
            schema = connection.execute("select current_schema()").fetchone()[0]
            connection.execute("lock table licenses, instances in access exclusive mode")
            has_jobs = connection.execute("select to_regclass(%s)", (f"{schema}.jobs",)).fetchone()[0] is not None
            if has_jobs:
                connection.execute("lock table jobs in access exclusive mode")
            instance_columns = {
                row[0] for row in connection.execute(
                    "select column_name from information_schema.columns "
                    "where table_schema=current_schema() and table_name='instances'"
                ).fetchall()
            }
            if "code" not in instance_columns:
                raise ValueError("Legacy instances.code column is missing. Database migration was not applied")
            connection.execute("alter table licenses add column if not exists id text")
            connection.execute("alter table licenses add column if not exists code_hash text")
            connection.execute("alter table licenses add column if not exists code_prefix text")
            connection.execute("alter table licenses add column if not exists code_encrypted text")
            rows = connection.execute("select code from licenses for update").fetchall()
            seen = set()
            for (raw_code,) in rows:
                code_hash = digest(raw_code)
                if code_hash in seen:
                    raise ValueError("Duplicate card digest found, migration aborted")
                seen.add(code_hash)
                connection.execute(
                    "update licenses set id=coalesce(id,%s),code_hash=%s,code_prefix=%s,code_encrypted=%s where code=%s",
                    (secrets.token_hex(16), code_hash, prefix(raw_code), encrypt(raw_code), raw_code),
                )
            connection.execute("alter table instances add column if not exists license_id text")
            connection.execute(
                "update instances i set license_id=l.id from licenses l where i.code=l.code and i.license_id is null"
            )
            if connection.execute("select count(*) from instances where license_id is null").fetchone()[0]:
                raise ValueError("Instance-to-license mapping is incomplete, migration aborted")
            job_columns = {
                row[0] for row in connection.execute(
                    "select column_name from information_schema.columns "
                    "where table_schema=current_schema() and table_name='jobs'"
                ).fetchall()
            }
            if not has_jobs:
                job_columns = set()
            if "license_code" in job_columns:
                connection.execute("alter table jobs add column if not exists license_id text")
                connection.execute(
                    "update jobs j set license_id=l.id from licenses l where j.license_code=l.code and j.license_id is null"
                )
            for table in (("instances", "jobs") if has_jobs else ("instances",)):
                constraints = connection.execute(
                    """select conname from pg_constraint
                       where conrelid=to_regclass(%s)
                         and contype in ('f','u')
                         and pg_get_constraintdef(oid) like '%%code%%'""",
                    (f"{schema}.{table}",),
                ).fetchall()
                for (constraint,) in constraints:
                    connection.execute(
                        psycopg.sql.SQL("alter table {}.{} drop constraint {}").format(
                            psycopg.sql.Identifier(schema), psycopg.sql.Identifier(table),
                            psycopg.sql.Identifier(constraint),
                        )
                    )
            primary = connection.execute(
                "select conname from pg_constraint where conrelid='licenses'::regclass and contype='p'"
            ).fetchone()
            if primary:
                connection.execute(psycopg.sql.SQL("alter table licenses drop constraint {}").format(psycopg.sql.Identifier(primary[0])))
            connection.execute("alter table licenses alter column id set not null")
            connection.execute("alter table licenses alter column code_hash set not null")
            connection.execute("alter table licenses alter column code_prefix set not null")
            connection.execute("alter table licenses add constraint licenses_pkey primary key (id)")
            connection.execute("create unique index if not exists licenses_code_hash_uidx on licenses(code_hash)")
            connection.execute("alter table instances alter column license_id set not null")
            connection.execute("create unique index if not exists instances_license_id_uidx on instances(license_id)")
            connection.execute("alter table instances add constraint instances_license_id_fkey foreign key(license_id) references licenses(id)")
            connection.execute("alter table instances drop column code")
            connection.execute("alter table licenses drop column code")
            if "license_code" in job_columns:
                connection.execute("alter table jobs drop column license_code")
    return "migrated", len(rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backup", type=Path, required=True, help="Existing encrypted backup from backup-postgres.sh")
    args = parser.parse_args()
    try:
        verify_encrypted_backup(args.backup)
        status, count = migrate()
    except Exception as error:
        parser.exit(1, f"Card migration failed; database transaction rolled back. Verified backup path: {args.backup}\n{type(error).__name__}: {error}\n")
    print(f"{'Already migrated' if status == 'already-migrated' else 'Migrated'} {count} card records.")
    print(f"Verified encrypted backup: {args.backup}")


if __name__ == "__main__":
    main()
