"""Stream complete, verified server database snapshots over a restricted SSH key."""

from contextlib import closing
from datetime import date
from pathlib import Path
import sqlite3
import sys
import tarfile


BACKUP_ROOT = Path("/var/backups/anki-app")
DATABASE_NAMES = ("anki_workspace.sqlite3", "subtitles.sqlite3")


def main() -> None:
    snapshots = []
    for folder in sorted(BACKUP_ROOT.iterdir()):
        if not folder.is_dir() or folder.is_symlink():
            continue
        try:
            if date.fromisoformat(folder.name).isoformat() != folder.name:
                continue
        except ValueError:
            continue
        files = [folder / name for name in DATABASE_NAMES]
        if not all(path.is_file() and not path.is_symlink() for path in files):
            continue
        for path in files:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as connection:
                if connection.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise RuntimeError(f"Invalid database backup: {path}")
        snapshots.append((folder.name, files))

    if not snapshots:
        raise RuntimeError("No complete database snapshots are available.")

    with tarfile.open(fileobj=sys.stdout.buffer, mode="w|gz") as archive:
        for day, files in snapshots:
            for path in files:
                with path.open("rb") as source:
                    info = archive.gettarinfo(fileobj=source, arcname=f"{day}/{path.name}")
                    archive.addfile(info, source)


if __name__ == "__main__":
    main()
