import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote, urlparse

logger = logging.getLogger(__name__)

BACKUP_RETENTION = timedelta(days=5)


async def backup_database(database_url: str, backup_dir: Path) -> Path:
    """Dump the whole database to a timestamped SQL file, pruning dumps older than 5 days.

    Raises if pg_dump isn't found or exits non-zero, so a broken backup blocks the caller from
    proceeding with a migration rather than letting one run without a fresh safety net.
    """
    backup_dir.mkdir(parents=True, exist_ok=True)
    _prune_old_dumps(backup_dir, datetime.now(timezone.utc))

    parsed = urlparse(database_url)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dump_path = backup_dir / f"{timestamp}.sql"

    args = [
        "pg_dump",
        "-h",
        parsed.hostname or "localhost",
        "-p",
        str(parsed.port or 5432),
    ]
    if parsed.username:
        args += ["-U", unquote(parsed.username)]
    args += ["-d", parsed.path.lstrip("/"), "-f", str(dump_path)]

    # Credentials go through PGPASSWORD rather than the connection URL as an argv string, so
    # the password never shows up in `ps`/`/proc` output on the host.
    env = os.environ.copy()
    if parsed.password:
        env["PGPASSWORD"] = unquote(parsed.password)

    try:
        process = await asyncio.create_subprocess_exec(
            *args,
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError as error:
        raise RuntimeError(f"pg_dump not found: {error}") from error

    _, stderr = await process.communicate()
    if process.returncode != 0:
        dump_path.unlink(missing_ok=True)
        raise RuntimeError(
            f"pg_dump exited with code {process.returncode}: {stderr.decode().strip()}"
        )

    logger.info("Database backed up to %s", dump_path)
    return dump_path


def _prune_old_dumps(backup_dir: Path, now: datetime) -> None:
    """Delete dump files older than BACKUP_RETENTION; a per-file error is logged, not raised."""
    cutoff = now - BACKUP_RETENTION
    for dump_file in backup_dir.glob("*.sql"):
        try:
            mtime = datetime.fromtimestamp(dump_file.stat().st_mtime, tz=timezone.utc)
            if mtime < cutoff:
                dump_file.unlink()
        except OSError as error:
            logger.warning("Could not prune old backup %s: %s", dump_file, error)
