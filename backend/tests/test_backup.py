"""Backup and restore.

A backup nobody ever restored is a guess. These tests take a backup with the
real script and restore it into a scratch database, then compare the data.
"""
from __future__ import annotations

import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

BACKEND = Path(__file__).resolve().parents[1]


def _db_url() -> str:
    return os.getenv("DATABASE_URL", "sqlite:///./_test.db")


# ── SQLite ──────────────────────────────────────────────────────────────────

def test_sqlite_backup_is_a_restorable_snapshot(tmp_path):
    """The dump opens on its own and contains the rows that were there."""
    from scripts.backup_db import backup_sqlite, verify_sqlite

    live = tmp_path / "live.db"
    with sqlite3.connect(str(live)) as conn:
        conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, balance TEXT)")
        conn.executemany("INSERT INTO users (balance) VALUES (?)",
                         [("10.500000",), ("0.000000",)])
        conn.commit()

    out = tmp_path / "backups"
    out.mkdir()
    dump = backup_sqlite(make_url(f"sqlite:///{live}"), out)

    assert dump.exists() and dump.suffix == ".sqlite"
    verify_sqlite(dump)
    with sqlite3.connect(str(dump)) as conn:
        assert conn.execute("SELECT count(*) FROM users").fetchone()[0] == 2
        assert conn.execute("SELECT balance FROM users ORDER BY id").fetchone()[0] == "10.500000"


def test_sqlite_verify_rejects_an_empty_database(tmp_path):
    """A file that parses but holds nothing must not pass as a backup."""
    from scripts.backup_db import verify_sqlite

    empty = tmp_path / "empty.sqlite"
    sqlite3.connect(str(empty)).close()
    with pytest.raises(RuntimeError, match="no tables"):
        verify_sqlite(empty)


def test_sqlite_verify_rejects_a_corrupt_file(tmp_path):
    from scripts.backup_db import verify_sqlite

    junk = tmp_path / "junk.sqlite"
    junk.write_bytes(b"this is not a database" * 100)
    with pytest.raises(Exception):
        verify_sqlite(junk)


# ── PostgreSQL ──────────────────────────────────────────────────────────────

def _pg_tool(name: str) -> str | None:
    from scripts.backup_db import _pg_tool as locate

    return locate(name)


def _tolerable_restore_error(stderr: str) -> bool:
    """True when the only restore errors are forward-compatibility settings.

    A newer pg_dump writes settings the older server does not know — 17 emits
    `SET transaction_timeout = 0`, which PostgreSQL 16 rejects. pg_restore
    still applies every row, so this class of error is noise; anything else is
    a real failure. The row-by-row comparisons after the restore are what
    actually decide whether the data arrived.
    """
    errors = [ln for ln in stderr.splitlines() if " error: " in ln or "ERROR:" in ln]
    return bool(errors) and all(
        "unrecognized configuration parameter" in ln for ln in errors
    )


_VERSION_RE = re.compile(r"(\d+)(?:\.(\d+))?")


def _version_tuple(raw) -> tuple[int, int]:
    """Leading (major, minor) of a version string.

    PostgreSQL reports `SHOW server_version` as bare "16.2" when built from
    source, but the Debian-packaged builds used by the official Docker image
    report "16.11 (Debian 16.11-1.pgdg120+1)". Splitting on "." and applying
    int() to the second part raises ValueError there, which is how this test
    passed locally and failed in CI.
    """
    match = _VERSION_RE.search(str(raw))
    if not match:
        return (0, 0)
    return (int(match.group(1)), int(match.group(2) or 0))


def _server_version(url) -> tuple[int, int]:
    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            raw = conn.execute(text("SHOW server_version")).scalar()
    finally:
        engine.dispose()
    return _version_tuple(raw)


def test_forward_compatibility_errors_are_distinguished_from_real_ones():
    """The exact stderr CI produced with pg_dump 17 against PostgreSQL 16."""
    forward = (
        'pg_restore: error: could not execute query: ERROR:  unrecognized '
        'configuration parameter "transaction_timeout"\n'
        'Command was: SET transaction_timeout = 0;\n'
        'pg_restore: warning: errors ignored on restore: 1\n'
    )
    assert _tolerable_restore_error(forward)

    real = "pg_restore: error: could not execute query: ERROR:  relation \"users\" does not exist"
    assert not _tolerable_restore_error(real)

    mixed = forward + real
    assert not _tolerable_restore_error(mixed), "one real error must fail the restore"

    assert not _tolerable_restore_error("pg_restore: error: connection refused")


def test_version_parser_handles_packaged_server_versions():
    """The Docker image is a Debian build: "16.11 (Debian 16.11-1.pgdg120+1)".

    Parsing that with split(".") + int() raised ValueError, so the restore
    test errored in CI while passing against a source build locally.
    """
    assert _version_tuple("16.2") == (16, 2)
    assert _version_tuple("16.11 (Debian 16.11-1.pgdg120+1)") == (16, 11)
    assert _version_tuple("pg_dump (PostgreSQL) 17.0") == (17, 0)
    assert _version_tuple("unknown") == (0, 0)


@pytest.mark.skipif(
    not _db_url().startswith("postgresql"),
    reason="restore-into-scratch-database is a PostgreSQL test",
)
def test_postgres_backup_restores_every_row(tmp_path):
    """Dump the live test database, restore it into a new one, compare counts.

    pg_dump cannot dump a server newer than itself, so the test skips (visibly)
    when only an older client is installed rather than failing CI for a
    packaging reason.
    """
    pg_dump, pg_restore = _pg_tool("pg_dump"), _pg_tool("pg_restore")
    if not pg_dump or not pg_restore:
        pytest.skip("postgresql client tools not installed")

    url = make_url(_db_url())
    server = _server_version(_db_url())
    client_raw = subprocess.run([pg_dump, "--version"], capture_output=True, text=True).stdout
    client = _version_tuple(client_raw)
    if client[0] < server[0]:
        # Only this direction is fatal at dump time: pg_dump refuses to read a
        # server newer than itself. A newer client is handled below.
        pytest.skip(f"pg_dump {client[0]} is older than server {server[0]}")

    from scripts.backup_db import backup

    dump = backup(tmp_path, keep=0)
    assert dump.exists() and dump.stat().st_size > 0

    scratch = f"restore_check_{os.getpid()}"
    admin = url.set(database="postgres")
    admin_engine = create_engine(admin)
    scratch_url = url.set(database=scratch)
    try:
        with admin_engine.connect() as conn:
            conn.execution_options(isolation_level="AUTOCOMMIT")
            conn.execute(text(f'DROP DATABASE IF EXISTS "{scratch}"'))
            conn.execute(text(f'CREATE DATABASE "{scratch}"'))

        # str(URL) masks the password as "***", which pg_restore sends verbatim
        # and the server rejects. Local runs used a trust/peer socket, so this
        # only surfaced against the password-protected service in CI.
        dsn = scratch_url.render_as_string(hide_password=False)
        restore = subprocess.run(
            [pg_restore, "--dbname", dsn, "--no-owner", "--no-privileges", str(dump)],
            capture_output=True, text=True,
        )
        if restore.returncode != 0:
            assert _tolerable_restore_error(restore.stderr), \
                f"restore failed: {restore.stderr[:800]}"

        source_engine, restored_engine = create_engine(_db_url()), create_engine(scratch_url)
        try:
            tables = ["users", "payments", "check_history", "alembic_version"]
            with source_engine.connect() as a, restored_engine.connect() as b:
                for table in tables:
                    original = a.execute(text(f'SELECT count(*) FROM "{table}"')).scalar()
                    copied = b.execute(text(f'SELECT count(*) FROM "{table}"')).scalar()
                    assert copied == original, f"{table}: {copied} restored, {original} in source"

                # Money specifically: a row count can match while a NUMERIC column
                # comes back rounded or in a different type.
                original_sum = a.execute(text("SELECT COALESCE(sum(balance), 0) FROM users")).scalar()
                copied_sum = b.execute(text("SELECT COALESCE(sum(balance), 0) FROM users")).scalar()
                assert copied_sum == original_sum, f"balance sum {copied_sum} != {original_sum}"

                original_rev = a.execute(text("SELECT version_num FROM alembic_version")).scalar()
                copied_rev = b.execute(text("SELECT version_num FROM alembic_version")).scalar()
                assert copied_rev == original_rev, "restored schema revision differs"
        finally:
            source_engine.dispose()
            restored_engine.dispose()
    finally:
        try:
            with admin_engine.connect() as conn:
                conn.execution_options(isolation_level="AUTOCOMMIT")
                conn.execute(text(f'DROP DATABASE IF EXISTS "{scratch}"'))
        finally:
            admin_engine.dispose()
