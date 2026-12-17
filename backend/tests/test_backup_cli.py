"""The backup command itself: dispatch, retention, and every way it can fail.

`test_backup.py` proves a dump can be restored. This file covers the parts that
decide *whether a backup happens at all and whether the operator hears about a
failure*: the CLI exit code (cron alerts on it), retention, pg_dump argument
construction, and the guards that refuse to bless an empty or truncated archive.
"""
from __future__ import annotations

import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy.engine import make_url

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import backup_db as bk  # noqa: E402


@pytest.fixture
def live_db(tmp_path):
    path = tmp_path / "live.db"
    with sqlite3.connect(str(path)) as conn:
        conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, balance TEXT)")
        conn.executemany("INSERT INTO users (balance) VALUES (?)", [("1.0",), ("2.0",)])
        conn.commit()
    return path


# ───────────────────────────── naming and retention ─────────────────────────────

def test_two_backups_in_the_same_second_do_not_overwrite_each_other(monkeypatch, tmp_path):
    """The timestamp has second resolution; cron retries can land in the same one."""
    monkeypatch.setattr(bk, "_timestamp", lambda: "20261215-031500")

    first = bk._target_path(tmp_path, ".dump")
    first.write_bytes(b"x")
    second = bk._target_path(tmp_path, ".dump")
    second.write_bytes(b"y")

    assert first != second
    assert first.exists() and second.exists()
    assert first.read_bytes() == b"x"


def test_retention_keeps_the_newest_and_deletes_only_our_files(tmp_path):
    import os

    files = []
    for i in range(4):
        path = tmp_path / f"checker-2026010{i}-000000.dump"
        path.write_bytes(b"x")
        os.utime(path, (1_000_000 + i, 1_000_000 + i))
        files.append(path)
    stranger = tmp_path / "notes.txt"
    stranger.write_text("do not touch")

    removed = bk.prune(tmp_path, keep=2)

    assert set(removed) == {files[0], files[1]}
    assert files[2].exists() and files[3].exists()
    assert stranger.exists()


def test_keep_zero_disables_retention(tmp_path):
    for i in range(3):
        (tmp_path / f"checker-{i}.dump").write_bytes(b"x")

    assert bk.prune(tmp_path, keep=0) == []
    assert len(list(tmp_path.glob("checker-*"))) == 3


# ───────────────────────────── sqlite path ─────────────────────────────

def test_a_sqlite_backup_is_named_and_readable(live_db, tmp_path):
    out = tmp_path / "backups"
    out.mkdir()

    dump = bk.backup_sqlite(make_url(f"sqlite:///{live_db}"), out)

    assert dump.parent == out
    assert dump.name.startswith(bk.PREFIX) and dump.suffix == ".sqlite"
    with sqlite3.connect(str(dump)) as conn:
        assert conn.execute("SELECT count(*) FROM users").fetchone()[0] == 2


def test_an_in_memory_database_is_refused():
    with pytest.raises(RuntimeError, match="in-memory"):
        bk.backup_sqlite(make_url("sqlite://"), Path("/tmp"))


def test_a_missing_sqlite_file_is_refused(tmp_path):
    with pytest.raises(RuntimeError, match="not found"):
        bk.backup_sqlite(make_url(f"sqlite:///{tmp_path / 'nope.db'}"), tmp_path)


# ───────────────────────────── dispatch ─────────────────────────────

def test_backup_creates_the_output_directory(monkeypatch, live_db, tmp_path):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{live_db}")
    out = tmp_path / "nested" / "backups"

    path = bk.backup(out)

    assert out.is_dir()
    assert path.exists()


def test_backup_routes_postgres_to_pg_dump(monkeypatch, tmp_path):
    calls = []

    def fake_pg(url, out_dir):
        calls.append((url.database, out_dir))
        target = out_dir / "checker-x.dump"
        target.write_bytes(b"x")
        return target

    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@db:5432/checker")
    monkeypatch.setattr(bk, "backup_postgres", fake_pg)

    path = bk.backup(tmp_path)

    assert calls == [("checker", tmp_path)]
    assert path.name == "checker-x.dump"


def test_an_unsupported_backend_is_an_error(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", "mysql://u@host/db")

    with pytest.raises(RuntimeError, match="unsupported database backend"):
        bk.backup(tmp_path)


def test_pruning_is_reported_to_stdout(monkeypatch, live_db, tmp_path, capsys):
    import os

    old = tmp_path / "checker-19990101-000000.sqlite"
    old.write_bytes(b"x")
    os.utime(old, (1, 1))
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{live_db}")

    bk.backup(tmp_path, keep=1)

    assert f"pruned {old.name}" in capsys.readouterr().out


# ───────────────────────────── pg_dump arguments ─────────────────────────────

class _Result:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _capture_dump(monkeypatch, result=None, exists=True):
    calls = {}

    def fake_run(args, **kwargs):
        calls["args"] = args
        calls["env"] = kwargs.get("env") or {}
        if exists:
            Path(args[args.index("--file") + 1]).write_bytes(b"x" * 4096)
        return result or _Result()

    monkeypatch.setattr(bk.subprocess, "run", fake_run)
    monkeypatch.setattr(bk, "_pg_tool", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(bk, "verify_postgres", lambda path: None)
    return calls


def test_pg_dump_gets_the_socket_directory_from_the_query_string(monkeypatch, tmp_path):
    calls = _capture_dump(monkeypatch)

    bk.backup_postgres(make_url("postgresql://postgres:@/postgres?host=/tmp/pgdata"), tmp_path)

    args = calls["args"]
    assert args[0] == "/usr/bin/pg_dump"
    assert "--format=custom" in args
    assert args[args.index("--host") + 1] == "/tmp/pgdata"
    assert args[args.index("--dbname") + 1] == "postgres"


def test_pg_dump_gets_host_port_user_and_password(monkeypatch, tmp_path):
    calls = _capture_dump(monkeypatch)

    bk.backup_postgres(make_url("postgresql://alice:s3cret@db.internal:6543/checker"), tmp_path)

    args = calls["args"]
    assert args[args.index("--host") + 1] == "db.internal"
    assert args[args.index("--port") + 1] == "6543"
    assert args[args.index("--username") + 1] == "alice"
    assert calls["env"]["PGPASSWORD"] == "s3cret"


def test_a_failed_pg_dump_leaves_no_half_written_file(monkeypatch, tmp_path):
    monkeypatch.setattr(bk.subprocess, "run",
                        lambda *a, **kw: _Result(returncode=1, stderr="connection refused"))
    monkeypatch.setattr(bk, "_pg_tool", lambda name: "/usr/bin/pg_dump")

    with pytest.raises(RuntimeError, match="pg_dump failed: connection refused"):
        bk.backup_postgres(make_url("postgresql://u@h/db"), tmp_path)

    assert list(tmp_path.glob("*.dump")) == []  # a partial archive is not a backup


def test_pg_dump_missing_is_explained(monkeypatch, tmp_path):
    monkeypatch.setattr(bk, "_pg_tool", lambda name: None)

    with pytest.raises(RuntimeError, match="pg_dump not found"):
        bk.backup_postgres(make_url("postgresql://u@h/db"), tmp_path)


# ───────────────────────────── verification ─────────────────────────────

def test_verification_refuses_an_unreadable_archive(monkeypatch, tmp_path):
    path = tmp_path / "x.dump"
    path.write_bytes(b"x" * 4096)
    monkeypatch.setattr(bk, "_pg_tool", lambda name: "/usr/bin/pg_restore")
    monkeypatch.setattr(bk.subprocess, "run",
                        lambda *a, **kw: _Result(returncode=1, stderr="not a valid archive"))

    with pytest.raises(RuntimeError, match="unreadable"):
        bk.verify_postgres(path)


def test_verification_refuses_an_archive_without_table_data(monkeypatch, tmp_path):
    path = tmp_path / "x.dump"
    path.write_bytes(b"x" * 4096)
    monkeypatch.setattr(bk, "_pg_tool", lambda name: "/usr/bin/pg_restore")
    monkeypatch.setattr(bk.subprocess, "run",
                        lambda *a, **kw: _Result(stdout="; Archive created\n; no contents"))

    with pytest.raises(RuntimeError, match="no table data"):
        bk.verify_postgres(path)


def test_verification_refuses_an_implausibly_small_archive(monkeypatch, tmp_path):
    path = tmp_path / "x.dump"
    path.write_bytes(b"x" * 10)
    monkeypatch.setattr(bk, "_pg_tool", lambda name: "/usr/bin/pg_restore")
    monkeypatch.setattr(bk.subprocess, "run",
                        lambda *a, **kw: _Result(stdout="TABLE DATA users alice"))

    with pytest.raises(RuntimeError, match="suspiciously small"):
        bk.verify_postgres(path)


def test_verification_needs_pg_restore(monkeypatch, tmp_path):
    path = tmp_path / "x.dump"
    path.write_bytes(b"x" * 4096)
    monkeypatch.setattr(bk, "_pg_tool", lambda name: None)

    with pytest.raises(RuntimeError, match="pg_restore not found"):
        bk.verify_postgres(path)


def test_a_valid_archive_passes(monkeypatch, tmp_path):
    path = tmp_path / "x.dump"
    path.write_bytes(b"x" * 4096)
    monkeypatch.setattr(bk, "_pg_tool", lambda name: "/usr/bin/pg_restore")
    monkeypatch.setattr(bk.subprocess, "run",
                        lambda *a, **kw: _Result(stdout="TABLE DATA public users alice"))

    bk.verify_postgres(path)  # must not raise


# ───────────────────────────── locating the tools ─────────────────────────────

def test_an_explicit_tool_path_wins(monkeypatch, tmp_path):
    binary = tmp_path / "pg_dump"
    binary.write_text("#!/bin/sh\n")
    monkeypatch.setenv("PG_DUMP_BIN", str(binary))

    assert bk._pg_tool("pg_dump") == str(binary)


def test_a_configured_path_that_does_not_exist_is_not_used(monkeypatch):
    monkeypatch.setenv("PG_DUMP_BIN", "/nowhere/pg_dump")

    assert bk._pg_tool("pg_dump") is None


def test_path_lookup_is_tried_before_the_packaged_installs(monkeypatch):
    monkeypatch.delenv("PG_DUMP_BIN", raising=False)
    monkeypatch.setattr(bk.shutil, "which", lambda name: f"/usr/bin/{name}")

    assert bk._pg_tool("pg_dump") == "/usr/bin/pg_dump"


def test_packaged_postgres_installs_are_the_last_resort(monkeypatch, tmp_path):
    monkeypatch.delenv("PG_DUMP_BIN", raising=False)
    monkeypatch.setattr(bk.shutil, "which", lambda name: None)
    packaged = tmp_path / "16" / "bin"
    packaged.mkdir(parents=True)
    (packaged / "pg_dump").write_text("")

    class FakePath:
        def glob(self, pattern):
            return [packaged / "pg_dump"]

    real = bk.Path

    class Patched(type(real)):
        pass

    monkeypatch.setattr(bk, "Path", lambda p: FakePath() if str(p) == "/usr/lib/postgresql" else real(p))

    assert bk._pg_tool("pg_dump") == str(packaged / "pg_dump")


# ───────────────────────────── the CLI ─────────────────────────────

def test_the_cli_reports_success_and_returns_zero(monkeypatch, live_db, tmp_path, capsys):
    target = tmp_path / "checker-x.sqlite"
    target.write_bytes(b"x" * 2048)
    monkeypatch.setattr(bk, "backup", lambda out, keep=7: target)
    monkeypatch.setattr(sys, "argv", ["backup_db.py", "--out", str(tmp_path)])

    assert bk.main() == 0
    out = capsys.readouterr().out
    assert "OK" in out and target.name in out


def test_the_cli_returns_non_zero_so_cron_alerts(monkeypatch, tmp_path, capsys):
    def explode(out, keep=7):
        raise RuntimeError("disk full")

    monkeypatch.setattr(bk, "backup", explode)
    monkeypatch.setattr(sys, "argv", ["backup_db.py", "--out", str(tmp_path)])

    assert bk.main() == 1
    assert "BACKUP FAILED: disk full" in capsys.readouterr().err


def test_verify_only_checks_an_existing_file(monkeypatch, live_db, tmp_path, capsys):
    dump = bk.backup_sqlite(make_url(f"sqlite:///{live_db}"), tmp_path)
    monkeypatch.setattr(sys, "argv", ["backup_db.py", "--verify", str(dump)])

    assert bk.main() == 0
    assert f"OK {dump}" in capsys.readouterr().out


def test_verify_fails_on_a_corrupt_backup(monkeypatch, tmp_path, capsys):
    broken = tmp_path / "checker-broken.sqlite"
    broken.write_bytes(b"not a database")
    monkeypatch.setattr(sys, "argv", ["backup_db.py", "--verify", str(broken)])

    assert bk.main() == 1
    assert "BACKUP FAILED" in capsys.readouterr().err


def test_verify_dispatches_dumps_to_pg_restore(monkeypatch, tmp_path, capsys):
    dump = tmp_path / "checker-x.dump"
    dump.write_bytes(b"x")
    checked = []
    monkeypatch.setattr(bk, "verify_postgres", lambda path: checked.append(path))
    monkeypatch.setattr(sys, "argv", ["backup_db.py", "--verify", str(dump)])

    assert bk.main() == 0
    assert checked == [dump]


def test_the_default_database_url_is_the_local_sqlite_file(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)

    assert bk._database_url() == "sqlite:///./aml.db"


def test_the_timestamp_is_sortable_utc():
    import re

    assert re.fullmatch(r"\d{8}-\d{6}", bk._timestamp())


def test_a_hanging_pg_dump_times_out_instead_of_blocking_cron(monkeypatch, tmp_path):
    """A dump blocked on a lock must fail loudly, not never finish."""
    def hang(*a, **kw):
        assert kw.get("timeout"), "subprocess.run without a timeout hangs forever"
        raise subprocess.TimeoutExpired(cmd="pg_dump", timeout=kw["timeout"])

    monkeypatch.setattr(bk.subprocess, "run", hang)
    monkeypatch.setattr(bk, "_pg_tool", lambda name: "/usr/bin/pg_dump")

    with pytest.raises(RuntimeError, match="did not finish within"):
        bk.backup_postgres(make_url("postgresql://u@h/db"), tmp_path)


def test_a_hanging_restore_listing_times_out(monkeypatch, tmp_path):
    path = tmp_path / "x.dump"
    path.write_bytes(b"x" * 4096)
    monkeypatch.setattr(bk, "_pg_tool", lambda name: "/usr/bin/pg_restore")

    def hang(*a, **kw):
        assert kw.get("timeout")
        raise subprocess.TimeoutExpired(cmd="pg_restore", timeout=kw["timeout"])

    monkeypatch.setattr(bk.subprocess, "run", hang)

    with pytest.raises(RuntimeError, match="did not finish within"):
        bk.verify_postgres(path)
