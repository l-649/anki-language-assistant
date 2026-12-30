"""Create daily verified SQLite backups on the cloud server and prune expired snapshots."""

from argparse import ArgumentParser
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
import os
import shutil
import sqlite3


DEFAULT_SOURCE = Path("/opt/anki-app/data")
DEFAULT_BACKUP_ROOT = Path("/var/backups/anki-app")
DATABASE_NAMES = ("subtitles.sqlite3", "anki_workspace.sqlite3")
DEFAULT_KEEP_DAYS = 30
DEFAULT_MIN_KEEP = 7


def _is_valid_snapshot_dir(folder: Path) -> date | None:
    if not folder.is_dir() or folder.is_symlink():
        return None
    try:
        day = date.fromisoformat(folder.name)
    except ValueError:
        return None
    if day.isoformat() != folder.name:
        return None
    return day


def prune_snapshots(
    backup_root: Path,
    *,
    keep_days: int = DEFAULT_KEEP_DAYS,
    min_keep: int = DEFAULT_MIN_KEEP,
    today: date | None = None,
) -> list[str]:
    """Remove expired YYYY-MM-DD backup directories while always preserving min_keep newest snapshots."""
    if keep_days < 1:
        raise ValueError("keep_days must be >= 1")
    if min_keep < 1:
        raise ValueError("min_keep must be >= 1")
    if not backup_root.is_dir():
        return []

    reference = today or date.today()
    cutoff = reference - timedelta(days=keep_days - 1)
    entries: list[tuple[date, Path]] = []
    for folder in backup_root.iterdir():
        day = _is_valid_snapshot_dir(folder)
        if day is not None:
            entries.append((day, folder))

    entries.sort(key=lambda item: item[0], reverse=True)
    removed: list[str] = []
    for index, (day, folder) in enumerate(entries):
        if index < min_keep or day >= cutoff:
            continue
        shutil.rmtree(folder)
        removed.append(folder.name)
    return removed


def run_backup(
    source: Path = DEFAULT_SOURCE,
    backup_root: Path = DEFAULT_BACKUP_ROOT,
    *,
    keep_days: int = DEFAULT_KEEP_DAYS,
    min_keep: int = DEFAULT_MIN_KEEP,
    today: date | None = None,
) -> tuple[Path, list[str]]:
    """Back up all live SQLite databases using SQLite's online backup API, then prune expired snapshots."""
    reference = today or date.today()
    backup = backup_root / reference.isoformat()
    backup.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(backup, 0o700)

    backed_up = 0
    for name in DATABASE_NAMES:
        origin = source / name
        if not origin.exists():
            continue
        temporary = backup / (name + ".tmp")
        with (
            closing(sqlite3.connect(origin.as_uri() + "?mode=ro", uri=True)) as incoming,
            closing(sqlite3.connect(temporary)) as outgoing,
        ):
            incoming.backup(outgoing)
            if outgoing.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise RuntimeError(f"Backup integrity check failed: {name}")
        os.chmod(temporary, 0o600)
        temporary.replace(backup / name)
        backed_up += 1

    if backed_up == 0:
        raise RuntimeError(f"No databases found to back up in {source}")

    removed = prune_snapshots(backup_root, keep_days=keep_days, min_keep=min_keep, today=reference)
    return backup, removed


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
    parser.add_argument("--backup-root", type=Path, default=DEFAULT_BACKUP_ROOT)
    parser.add_argument("--keep-days", type=int, default=DEFAULT_KEEP_DAYS)
    parser.add_argument("--min-keep", type=int, default=DEFAULT_MIN_KEEP)
    args = parser.parse_args()

    backup, removed = run_backup(
        args.source,
        args.backup_root,
        keep_days=args.keep_days,
        min_keep=args.min_keep,
    )
    print(f"SQLite backups complete: {backup}")
    if removed:
        print(f"Pruned {len(removed)} expired snapshot(s): {', '.join(removed)}")


if __name__ == "__main__":
    main()
