"""Back up the database and prove the backup is usable.

Usage::

    python scripts/backup_db.py --out /backups --keep 7
    python scripts/backup_db.py --verify /backups/checker-20261215-031500.dump

Why a script instead of one `pg_dump` line in cron: an unverified dump is worse
than no dump, because you only discover it is broken on the day you need it.
This refuses to report success unless the archive it wrote can be read back.

PostgreSQL (the production database)
    ``pg_dump --format=custom`` then ``pg_restore --list``. The listing is what
    catches a truncated or empty archive — a dump that dies halfway still
    leaves a file of plausible size.

SQLite (local development)
    ``sqlite3.Connection.backup()``, which is safe while the app is writing;
    copying the file with `cp` is not, because a write in flight can land
    mid-copy. The result is then opened and put through ``PRAGMA integrity_check``.

What is *not* backed up: Redis. It holds caches, heartbeats and the daily
quota counters, all of which rebuild themselves; PostgreSQL is the only
authoritative store. A restore from these dumps plus a cold Redis start is a
complete restore.
"""
from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy.engine import make_url

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

#: Prefix of every file this writes, used by --keep for retention.
PREFIX = "checker-"

#: Hard ceiling for pg_dump. Without one, a dump blocked on a locked table waits
#: forever, cron never sees a failure, and the oldest good backup silently ages
#: out of the retention window.
DUMP_TIMEOUT_SECONDS = int(os.getenv("BACKUP_DUMP_TIMEOUT_SECONDS", "1800"))
VERIFY_TIMEOUT_SECONDS = int(os.getenv("BACKUP_VERIFY_TIMEOUT_SECONDS", "300"))


def _timestamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")


def _target_path(out_dir: Path, suffix: str) -> Path:
    """A free filename for this backup.

    The timestamp only has second resolution, so a second run within the same
    second silently overwrote the first backup — and `--keep` then counted one
    file where there had been two.
    """
    base = f"{PREFIX}{_timestamp()}"
    candidate = out_dir / f"{base}{suffix}"
    counter = 1
    while candidate.exists():
        candidate = out_dir / f"{base}-{counter}{suffix}"
        counter += 1
    return candidate


def _database_url() -> str:
    return os.getenv("DATABASE_URL", "sqlite:///./aml.db")


def _pg_tool(name: str) -> str | None:
    """Locate pg_dump/pg_restore.

    Order: an explicit PG_DUMP_BIN/PG_RESTORE_BIN, then PATH, then the
    version-suffixed installs under /usr/lib/postgresql/*/bin.

    Set the env var when the client major differs from the server major. A
    newer client is not automatically fine: pg_dump 17 writes
    `SET transaction_timeout = 0`, a parameter that does not exist before
    PostgreSQL 17, so the archive restores cleanly into nothing but a 17+
    server. Matching the majors is the simplest rule that always holds.
    """
    override = os.getenv(f"{name.upper()}_BIN")
    if override:
        return override if Path(override).exists() else None

    found = shutil.which(name)
    if found:
        return found

    candidates = sorted(Path("/usr/lib/postgresql").glob(f"*/bin/{name}"))
    return str(candidates[-1]) if candidates else None


def backup_sqlite(url, out_dir: Path) -> Path:
    """Consistent copy of a SQLite database, then verified by reopening it."""
    path = url.database
    if not path or path == ":memory:":
        raise RuntimeError("cannot back up an in-memory SQLite database")
    source = Path(path)
    if not source.exists():
        raise RuntimeError(f"database file not found: {source}")

    target = _target_path(out_dir, ".sqlite")
    # backup() copies a consistent snapshot even while the app is writing.
    # closing() rather than `with connection:` — the connection context manager
    # ends the transaction, it does not close the file handle.
    with closing(sqlite3.connect(str(source))) as src, closing(sqlite3.connect(str(target))) as dst:
        src.backup(dst)

    verify_sqlite(target)
    return target


def verify_sqlite(path: Path) -> None:
    with closing(sqlite3.connect(str(path))) as conn:
        result = conn.execute("PRAGMA integrity_check").fetchone()
        if not result or result[0] != "ok":
            raise RuntimeError(f"integrity check failed for {path}: {result}")
        tables = conn.execute(
            "SELECT count(*) FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchone()[0]
    if tables == 0:
        raise RuntimeError(f"{path} contains no tables — the backup is empty")


def backup_postgres(url, out_dir: Path) -> Path:
    """pg_dump in custom format, validated by listing the archive."""
    pg_dump = _pg_tool("pg_dump")
    if not pg_dump:
        raise RuntimeError(
            "pg_dump not found. Install postgresql-client or set PG_DUMP_BIN."
        )

    target = _target_path(out_dir, ".dump")
    env = {**os.environ}

    args = [pg_dump, "--format=custom", "--no-owner", "--no-privileges",
            "--file", str(target)]

    host = url.host
    # A Unix socket directory arrives as ?host=/path, which SQLAlchemy leaves in
    # the query string rather than in .host. The value may be a string or a
    # one-element sequence depending on the SQLAlchemy version, and indexing a
    # string would hand pg_dump "/" instead of the directory.
    query_host = dict(url.query).get("host") or ""
    if isinstance(query_host, (list, tuple)):
        query_host = query_host[0] if query_host else ""
    socket_dir = query_host if str(query_host).startswith("/") else ""
    if socket_dir:
        args += ["--host", socket_dir]
    elif host:
        args += ["--host", host]
    if url.port:
        args += ["--port", str(url.port)]
    if url.username:
        args += ["--username", url.username]
    if url.password:
        env["PGPASSWORD"] = url.password
    if url.database:
        args += ["--dbname", url.database]

    try:
        result = subprocess.run(
            args, capture_output=True, text=True, env=env, timeout=DUMP_TIMEOUT_SECONDS
        )
    except subprocess.TimeoutExpired:
        target.unlink(missing_ok=True)
        raise RuntimeError(
            f"pg_dump did not finish within {DUMP_TIMEOUT_SECONDS}s — "
            "a lock or a stalled connection"
        )
    if result.returncode != 0:
        target.unlink(missing_ok=True)
        raise RuntimeError(f"pg_dump failed: {result.stderr.strip()[:500]}")

    verify_postgres(target)
    return target


def verify_postgres(path: Path) -> None:
    """A dump that stopped early still leaves a file; the listing proves it reads."""
    pg_restore = _pg_tool("pg_restore")
    if not pg_restore:
        raise RuntimeError("pg_restore not found, cannot verify the dump")
    try:
        result = subprocess.run([pg_restore, "--list", str(path)],
                                capture_output=True, text=True,
                                timeout=VERIFY_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"pg_restore --list did not finish within {VERIFY_TIMEOUT_SECONDS}s")
    if result.returncode != 0:
        raise RuntimeError(f"dump is unreadable: {result.stderr.strip()[:300]}")
    if "TABLE DATA" not in result.stdout:
        raise RuntimeError("dump lists no table data — nothing was captured")
    if path.stat().st_size < 1024:
        raise RuntimeError(f"dump is suspiciously small: {path.stat().st_size} bytes")


def prune(out_dir: Path, keep: int) -> list[Path]:
    """Delete all but the newest `keep` backups this script created."""
    if keep <= 0:
        return []
    files = sorted(out_dir.glob(f"{PREFIX}*"), key=lambda p: p.stat().st_mtime, reverse=True)
    removed = []
    for old in files[keep:]:
        old.unlink()
        removed.append(old)
    return removed


def backup(out_dir: Path, keep: int = 0) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    url = make_url(_database_url())
    if url.get_backend_name() == "sqlite":
        path = backup_sqlite(url, out_dir)
    elif url.get_backend_name().startswith("postgres"):
        path = backup_postgres(url, out_dir)
    else:
        raise RuntimeError(f"unsupported database backend: {url.get_backend_name()}")

    for old in prune(out_dir, keep):
        print(f"pruned {old.name}")
    return path


def main() -> int:
    parser = argparse.ArgumentParser(description="Back up the Checker database.")
    parser.add_argument("--out", default="/backups", help="directory for the backup (default: /backups)")
    parser.add_argument("--keep", type=int, default=7,
                        help="keep the newest N backups, 0 to keep everything (default: 7)")
    parser.add_argument("--verify", metavar="FILE", help="only verify an existing backup")
    args = parser.parse_args()

    try:
        if args.verify:
            target = Path(args.verify)
            if target.suffix == ".sqlite":
                verify_sqlite(target)
            else:
                verify_postgres(target)
            print(f"OK {target}")
            return 0

        path = backup(Path(args.out), keep=args.keep)
    except Exception as exc:  # noqa: BLE001 — the CLI reports, cron alerts
        print(f"BACKUP FAILED: {exc}", file=sys.stderr)
        return 1

    size_mb = path.stat().st_size / 1e6
    print(f"OK {path} ({size_mb:.2f} MB)")
    print("Restore: see 'Backups' in README.md")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
