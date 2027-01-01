"""Download and verify off-site database snapshots from the private cloud server."""

from argparse import ArgumentParser
from contextlib import closing
from datetime import date, timedelta
from hashlib import sha256
from pathlib import Path, PurePosixPath
import logging
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
import time


DATABASE_NAMES = ("anki_workspace.sqlite3", "subtitles.sqlite3")
DEFAULT_DESTINATION = Path(__file__).resolve().parent.parent / "data" / "cloud-backups"
DEFAULT_SSH_CONFIG = Path.home() / ".ssh" / "anki-cloud-config"
DEFAULT_KEEP_DAYS = 90
DEFAULT_MIN_KEEP = 14
SNAPSHOT_DIR_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})-[0-9a-f]{16}$")
SSH_RETRY_DELAYS = (15, 45, 120)
SSH_TRANSPORT_ERRORS = (
    "connect to host", "connection reset", "connection timed out",
    "connection closed", "broken pipe", "network is unreachable", "no route to host",
)


def database_hash(path: Path) -> str:
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as connection:
        if connection.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise RuntimeError(f"Database integrity check failed: {path}")
    with path.open("rb") as source:
        digest = sha256()
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
        return digest.hexdigest()


def snapshot_signature(hashes: list[str]) -> str:
    return sha256("\n".join(hashes).encode("ascii")).hexdigest()[:16]


def has_verified_snapshot(destination: Path, day: date) -> bool:
    for folder in destination.glob(f"{day.isoformat()}-*"):
        if _parse_local_snapshot_dir(folder) != day:
            continue
        try:
            signature = snapshot_signature([database_hash(folder / name) for name in DATABASE_NAMES])
            if folder.name == f"{day.isoformat()}-{signature}":
                return True
        except (OSError, sqlite3.Error, RuntimeError):
            logging.warning("Cannot verify local snapshot: %s", folder.name)
    return False


def download_snapshots(archive: Path, ssh_config: Path) -> None:
    command = ["ssh", "-F", str(ssh_config), "-T", "anki-cloud-backup"]
    deadline = time.monotonic() + 1800
    for delay in (*SSH_RETRY_DELAYS, None):
        with archive.open("wb") as output:
            result = subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.PIPE,
                timeout=max(1, deadline - time.monotonic()),
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        if result.returncode == 0:
            return
        error = result.stderr.decode(errors="replace").strip()
        transient = result.returncode == 255 and any(message in error.lower() for message in SSH_TRANSPORT_ERRORS)
        if delay is None or not transient or time.monotonic() + delay >= deadline:
            raise RuntimeError(f"SSH backup failed: {error}")
        logging.warning("SSH transfer failed. Retrying in %d seconds. %s", delay, error)
        time.sleep(delay)


def save_snapshots(archive_path: Path, destination: Path, staging: Path) -> int:
    groups: dict[str, dict[str, tarfile.TarInfo]] = {}
    with tarfile.open(archive_path, "r:gz") as archive:
        for member in archive.getmembers():
            path = PurePosixPath(member.name)
            if len(path.parts) != 2 or not member.isfile():
                raise RuntimeError(f"Unexpected backup entry: {member.name}")
            day, name = path.parts
            if date.fromisoformat(day).isoformat() != day or name not in DATABASE_NAMES:
                raise RuntimeError(f"Unexpected backup entry: {member.name}")
            files = groups.setdefault(day, {})
            if name in files:
                raise RuntimeError(f"Duplicate backup entry: {member.name}")
            files[name] = member

        if not groups or any(set(files) != set(DATABASE_NAMES) for files in groups.values()):
            raise RuntimeError("Backup archive contains no complete snapshots or is incomplete.")

        saved = 0
        for day, files in sorted(groups.items()):
            folder = staging / day
            folder.mkdir()
            hashes = []
            for name in DATABASE_NAMES:
                target = folder / name
                incoming = archive.extractfile(files[name])
                if incoming is None:
                    raise RuntimeError(f"Cannot read backup entry: {name}")
                with incoming, target.open("wb") as output:
                    shutil.copyfileobj(incoming, output)
                hashes.append(database_hash(target))

            signature = snapshot_signature(hashes)
            published = destination / f"{day}-{signature}"
            if published.exists():
                existing = [database_hash(published / name) for name in DATABASE_NAMES]
                if existing != hashes:
                    raise RuntimeError(f"Existing local backup failed verification: {published}")
                logging.info("Already verified: %s", published.name)
                continue

            folder.rename(published)
            logging.info("Saved verified snapshot: %s", published.name)
            saved += 1
        return saved


def _parse_local_snapshot_dir(folder: Path) -> date | None:
    if not folder.is_dir() or folder.is_symlink():
        return None
    match = SNAPSHOT_DIR_RE.fullmatch(folder.name)
    if not match:
        return None
    try:
        day = date.fromisoformat(match.group(1))
    except ValueError:
        return None
    if day.isoformat() != match.group(1):
        return None
    if not all((folder / name).is_file() for name in DATABASE_NAMES):
        return None
    return day


def prune_local_snapshots(
    destination: Path,
    *,
    keep_days: int = DEFAULT_KEEP_DAYS,
    min_keep: int = DEFAULT_MIN_KEEP,
    today: date | None = None,
) -> list[str]:
    """Remove expired local snapshots while always retaining at least min_keep verified backups."""
    if keep_days < 1:
        raise ValueError("keep_days must be >= 1")
    if min_keep < 1:
        raise ValueError("min_keep must be >= 1")
    if not destination.is_dir():
        return []

    reference = today or date.today()
    cutoff = reference - timedelta(days=keep_days - 1)
    entries: list[tuple[date, float, str, Path]] = []
    for folder in destination.iterdir():
        day = _parse_local_snapshot_dir(folder)
        if day is not None:
            try:
                mtime = folder.stat().st_mtime
            except OSError:
                mtime = 0.0
            entries.append((day, mtime, folder.name, folder))

    entries.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    removed: list[str] = []
    for index, (day, _, name, folder) in enumerate(entries):
        if index < min_keep or day >= cutoff:
            continue
        shutil.rmtree(folder)
        logging.info("Pruned expired local snapshot: %s", name)
        removed.append(name)
    return removed


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--destination", type=Path, default=DEFAULT_DESTINATION)
    parser.add_argument("--ssh-config", type=Path, default=DEFAULT_SSH_CONFIG)
    parser.add_argument("--keep-days", type=int, default=DEFAULT_KEEP_DAYS)
    parser.add_argument("--min-keep", type=int, default=DEFAULT_MIN_KEEP)
    parser.add_argument("--skip-if-current", action="store_true", help="Skip transfer if today's snapshot is already verified.")
    args = parser.parse_args()
    destination = args.destination.resolve()
    destination.mkdir(parents=True, exist_ok=True)
    handlers = [logging.FileHandler(destination / "backup.log", encoding="utf-8")]
    if sys.stderr is not None:
        handlers.append(logging.StreamHandler())
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=handlers,
    )
    try:
        if args.skip_if_current and has_verified_snapshot(destination, date.today()):
            logging.info("Today's snapshot is already verified.")
            return
        with TemporaryDirectory(prefix=".incoming-", dir=destination) as temporary:
            staging = Path(temporary)
            archive = staging / "snapshots.tar.gz"
            download_snapshots(archive, args.ssh_config)
            count = save_snapshots(archive, destination, staging)
            pruned = prune_local_snapshots(
                destination,
                keep_days=args.keep_days,
                min_keep=args.min_keep,
            )
            logging.info(
                "Backup finished. New verified snapshots: %d, pruned expired snapshots: %d",
                count,
                len(pruned),
            )
    except Exception:
        logging.exception("Cloud backup failed")
        raise SystemExit(1)


if __name__ == "__main__":
    main()
