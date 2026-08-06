import asyncio
import os
import shutil
import uuid
from datetime import datetime, timedelta, timezone
from typing import LiteralString, cast

import psycopg
import pytest

from anecbot.models.backup import _prune_old_dumps, backup_database
from tests.conftest import TEST_DATABASE_URL


class _FakeProcess:
    """Stand-in for asyncio.subprocess.Process, returncode and stderr fixed up front."""

    def __init__(self, returncode: int, stderr: bytes = b""):
        self.returncode = returncode
        self._stderr = stderr

    async def communicate(self) -> tuple[bytes, bytes]:
        """Return empty stdout and the configured stderr."""
        return b"", self._stderr


def _set_mtime(path, days_ago: float) -> None:
    """Set a file's mtime to `days_ago` days before now."""
    when = (datetime.now(timezone.utc) - timedelta(days=days_ago)).timestamp()
    os.utime(path, (when, when))


# --- _prune_old_dumps ---


def test_prune_old_dumps_deletes_files_past_retention(tmp_path):
    """A dump older than 5 days is deleted."""
    old_dump = tmp_path / "old.sql"
    old_dump.write_text("x")
    _set_mtime(old_dump, days_ago=6)

    _prune_old_dumps(tmp_path, datetime.now(timezone.utc))

    assert not old_dump.exists()


def test_prune_old_dumps_keeps_recent_files(tmp_path):
    """A dump within the retention window is kept."""
    recent_dump = tmp_path / "recent.sql"
    recent_dump.write_text("x")
    _set_mtime(recent_dump, days_ago=2)

    _prune_old_dumps(tmp_path, datetime.now(timezone.utc))

    assert recent_dump.exists()


def test_prune_old_dumps_ignores_non_sql_files(tmp_path):
    """Only *.sql files are considered for pruning."""
    other_file = tmp_path / "notes.txt"
    other_file.write_text("x")
    _set_mtime(other_file, days_ago=30)

    _prune_old_dumps(tmp_path, datetime.now(timezone.utc))

    assert other_file.exists()


def test_prune_old_dumps_empty_dir_does_nothing(tmp_path):
    """An empty backup directory doesn't raise."""
    _prune_old_dumps(tmp_path, datetime.now(timezone.utc))


# --- backup_database ---


@pytest.mark.asyncio
async def test_backup_database_builds_expected_pg_dump_invocation(
    monkeypatch, tmp_path
):
    """backup_database shells out to pg_dump with host/port/user/db split out, and PGPASSWORD
    set from the URL rather than embedded in argv."""
    captured: dict = {}

    async def fake_create_subprocess_exec(*args, env=None, **kwargs):
        captured["args"] = args
        captured["env"] = env
        return _FakeProcess(returncode=0)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create_subprocess_exec)

    dump_path = await backup_database(
        "postgresql://myuser:my%20pass@myhost:6543/mydb", tmp_path
    )

    args = captured["args"]
    assert args[0] == "pg_dump"
    assert "-h" in args and args[args.index("-h") + 1] == "myhost"
    assert "-p" in args and args[args.index("-p") + 1] == "6543"
    assert "-U" in args and args[args.index("-U") + 1] == "myuser"
    assert "-d" in args and args[args.index("-d") + 1] == "mydb"
    assert "-f" in args and args[args.index("-f") + 1] == str(dump_path)
    assert captured["env"]["PGPASSWORD"] == "my pass"
    assert dump_path.parent == tmp_path


@pytest.mark.asyncio
async def test_backup_database_no_password_omits_pgpassword(monkeypatch, tmp_path):
    """A URL without a password doesn't set PGPASSWORD at all."""
    captured: dict = {}

    async def fake_create_subprocess_exec(*args, env=None, **kwargs):
        captured["env"] = env
        return _FakeProcess(returncode=0)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create_subprocess_exec)

    await backup_database("postgresql://myhost:5432/mydb", tmp_path)

    assert "PGPASSWORD" not in captured["env"]


@pytest.mark.asyncio
async def test_backup_database_nonzero_exit_raises_and_deletes_partial_file(
    monkeypatch, tmp_path
):
    """A non-zero pg_dump exit raises with stderr in the message and removes any partial dump."""

    async def fake_create_subprocess_exec(*args, env=None, **kwargs):
        dump_path = args[args.index("-f") + 1]
        with open(dump_path, "w") as f:
            f.write("partial")
        return _FakeProcess(returncode=1, stderr=b"connection refused")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create_subprocess_exec)

    with pytest.raises(RuntimeError, match="connection refused"):
        await backup_database("postgresql://u:p@host:5432/db", tmp_path)

    assert list(tmp_path.glob("*.sql")) == []


@pytest.mark.asyncio
async def test_backup_database_missing_binary_raises_runtime_error(
    monkeypatch, tmp_path
):
    """pg_dump not being installed raises a clear RuntimeError instead of propagating raw."""

    async def fake_create_subprocess_exec(*args, **kwargs):
        raise FileNotFoundError("no such file: pg_dump")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create_subprocess_exec)

    with pytest.raises(RuntimeError, match="pg_dump not found"):
        await backup_database("postgresql://u:p@host:5432/db", tmp_path)


@pytest.mark.asyncio
async def test_backup_database_prunes_before_dumping(monkeypatch, tmp_path):
    """An old dump already in backup_dir is pruned as part of the call."""
    old_dump = tmp_path / "old.sql"
    old_dump.write_text("x")
    _set_mtime(old_dump, days_ago=10)

    async def fake_create_subprocess_exec(*args, env=None, **kwargs):
        return _FakeProcess(returncode=0)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create_subprocess_exec)

    await backup_database("postgresql://u:p@host:5432/db", tmp_path)

    assert not old_dump.exists()


@pytest.mark.asyncio
@pytest.mark.skipif(shutil.which("pg_dump") is None, reason="pg_dump not installed")
async def test_backup_database_real_pg_dump_against_live_db(tmp_path):
    """End-to-end: a real pg_dump run against a throwaway schema produces a non-empty file."""
    schema = f"test_{uuid.uuid4().hex}"
    setup_conn = await psycopg.AsyncConnection.connect(
        TEST_DATABASE_URL, autocommit=False
    )
    await setup_conn.execute(cast(LiteralString, f'CREATE SCHEMA "{schema}"'))
    await setup_conn.execute(
        cast(LiteralString, f'CREATE TABLE "{schema}".probe (id INTEGER PRIMARY KEY)')
    )
    await setup_conn.commit()

    try:
        dump_path = await backup_database(TEST_DATABASE_URL, tmp_path)
        assert dump_path.exists()
        assert dump_path.stat().st_size > 0
        assert "probe" in dump_path.read_text()
    finally:
        await setup_conn.execute(cast(LiteralString, f'DROP SCHEMA "{schema}" CASCADE'))
        await setup_conn.commit()
        await setup_conn.close()
