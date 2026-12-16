"""Integration coverage for replacing legacy plaintext PostgreSQL card codes."""
import os
import unittest
import uuid

import psycopg
from psycopg import sql

from card_codes import decrypt as card_decrypt, digest as card_digest, prefix as card_prefix
from migrate_plaintext_cards import migrate


@unittest.skipUnless(os.environ.get("NEXORADAR_PG_INTEGRATION") == "1", "requires an isolated PostgreSQL database")
class PlaintextCardMigrationTests(unittest.TestCase):
    def _new_schema(self, database_url):
        schema = "card_migration_" + uuid.uuid4().hex[:12]
        with psycopg.connect(database_url, autocommit=True) as connection:
            connection.execute(sql.SQL("create schema {}").format(sql.Identifier(schema)))
        return schema

    def _set_search_path(self, schema):
        original_options = os.environ.get("PGOPTIONS")
        os.environ["PGOPTIONS"] = f"-c search_path={schema}"
        return original_options

    def _restore_search_path(self, original_options):
        if original_options is None:
            os.environ.pop("PGOPTIONS", None)
        else:
            os.environ["PGOPTIONS"] = original_options

    def test_legacy_codes_and_references_are_migrated_transactionally(self):
        database_url = os.environ["DATABASE_URL"]
        schema = self._new_schema(database_url)
        original_options = self._set_search_path(schema)
        try:
            with psycopg.connect(database_url, autocommit=True) as connection:
                connection.execute(
                    "create table licenses(code text primary key, days integer not null, status text not null, created_at text not null)"
                )
                connection.execute(
                    "create table instances(id text primary key, code text unique references licenses(code), status text not null)"
                )
                connection.execute(
                    "create table jobs(id text primary key, license_code text references licenses(code), status text not null)"
                )
                connection.execute("insert into licenses values ('secret-card-code','30','used','now')")
                connection.execute("insert into instances values ('instance-1','secret-card-code','active')")
                connection.execute("insert into jobs values ('job-1','secret-card-code','succeeded')")

            self.assertEqual(migrate(), ("migrated", 1))

            with psycopg.connect(database_url, autocommit=True) as connection:
                self.assertEqual(
                    connection.execute("select code_hash,code_prefix from licenses").fetchone(),
                    (card_digest("secret-card-code"), card_prefix("secret-card-code")),
                )
                encrypted_code = connection.execute("select code_encrypted from licenses").fetchone()[0]
                self.assertEqual(card_decrypt(encrypted_code), "secret-card-code")
                license_id = connection.execute("select id from licenses").fetchone()[0]
                self.assertEqual(connection.execute("select license_id from instances").fetchone(), (license_id,))
                self.assertEqual(connection.execute("select license_id from jobs").fetchone(), (license_id,))
                columns = connection.execute(
                    "select table_name,column_name from information_schema.columns where table_schema=current_schema()"
                ).fetchall()
                self.assertNotIn(("licenses", "code"), columns)
                self.assertNotIn(("instances", "code"), columns)
                self.assertNotIn(("jobs", "license_code"), columns)
                self.assertEqual(migrate(), ("already-migrated", 0))
        finally:
            self._restore_search_path(original_options)
            with psycopg.connect(database_url, autocommit=True) as connection:
                connection.execute(sql.SQL("drop schema {} cascade").format(sql.Identifier(schema)))

    def test_duplicate_normalized_codes_roll_back_the_whole_migration(self):
        database_url = os.environ["DATABASE_URL"]
        schema = self._new_schema(database_url)
        original_options = self._set_search_path(schema)
        try:
            with psycopg.connect(database_url, autocommit=True) as connection:
                connection.execute("create table licenses(code text primary key, days integer not null, status text not null)")
                connection.execute("create table instances(id text primary key, code text references licenses(code))")
                connection.execute("insert into licenses values ('duplicate-card','30','new'),(' duplicate-card ','30','new')")
            with self.assertRaisesRegex(ValueError, "Duplicate card digest"):
                migrate()
            with psycopg.connect(database_url, autocommit=True) as connection:
                self.assertEqual(connection.execute("select code from licenses order by code").fetchall(), [
                    (" duplicate-card ",), ("duplicate-card",),
                ])
                columns = connection.execute(
                    "select column_name from information_schema.columns where table_schema=current_schema() and table_name='licenses'"
                ).fetchall()
                self.assertEqual(columns, [("code",), ("days",), ("status",)])
        finally:
            self._restore_search_path(original_options)
            with psycopg.connect(database_url, autocommit=True) as connection:
                connection.execute(sql.SQL("drop schema {} cascade").format(sql.Identifier(schema)))
