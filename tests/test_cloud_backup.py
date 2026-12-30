import sqlite3
import unittest
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from maintenance.cloud_backup import DATABASE_NAMES, prune_local_snapshots
from maintenance.cloud_server_backup import prune_snapshots, run_backup


def _make_sqlite(path: Path, value: str = "ok") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("CREATE TABLE IF NOT EXISTS items (v TEXT)")
        connection.execute("INSERT INTO items (v) VALUES (?)", (value,))
        connection.commit()


class CloudServerBackupTests(unittest.TestCase):
    def test_run_backup_copies_databases_and_prunes_beyond_30_days(self):
        today = date(2026, 12, 24)
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "data"
            backups = root / "backups"
            for name in DATABASE_NAMES:
                _make_sqlite(source / name, "live")

            # Seed 35 historical days plus an unrelated folder that must be preserved.
            for offset in range(1, 36):
                day = (today - timedelta(days=offset)).isoformat()
                for name in DATABASE_NAMES:
                    _make_sqlite(backups / day / name, day)
            unrelated = backups / "manual-notes"
            unrelated.mkdir(parents=True)
            (unrelated / "keep.txt").write_text("keep", encoding="utf-8")

            created, removed = run_backup(source, backups, keep_days=30, min_keep=7, today=today)
            self.assertEqual(created.name, "2026-12-24")
            self.assertTrue((created / "subtitles.sqlite3").is_file())
            self.assertTrue((created / "anki_workspace.sqlite3").is_file())
            # 36 total days (today + 35 previous) -> keep 30 newest, prune 6 oldest (offsets 30..35).
            self.assertEqual(len(removed), 6)
            expected_removed = {(today - timedelta(days=o)).isoformat() for o in range(30, 36)}
            self.assertEqual(set(removed), expected_removed)
            self.assertTrue((backups / (today - timedelta(days=29)).isoformat()).is_dir())
            self.assertTrue((unrelated / "keep.txt").is_file())

    def test_cloud_prune_never_drops_below_min_keep(self):
        today = date(2026, 12, 24)
        with TemporaryDirectory() as tmp:
            backups = Path(tmp)
            # All 10 snapshots are older than 30 days.
            for offset in range(40, 50):
                day = (today - timedelta(days=offset)).isoformat()
                (backups / day).mkdir()

            removed = prune_snapshots(backups, keep_days=30, min_keep=7, today=today)
            self.assertEqual(len(removed), 3)
            remaining = sorted(p.name for p in backups.iterdir() if p.is_dir())
            self.assertEqual(len(remaining), 7)
            self.assertEqual(remaining[0], (today - timedelta(days=46)).isoformat())
            self.assertEqual(remaining[-1], (today - timedelta(days=40)).isoformat())


class LocalBackupRetentionTests(unittest.TestCase):
    def test_local_prune_respects_keep_days_and_min_keep_and_ignores_other_files(self):
        today = date(2026, 12, 24)
        with TemporaryDirectory() as tmp:
            dest = Path(tmp)
            (dest / "backup.log").write_text("log", encoding="utf-8")
            (dest / "custom-dir").mkdir()

            # Create 20 snapshots spanning 0..19 days plus 5 expired snapshots at 95..99 days ago.
            for idx, offset in enumerate([*range(20), *range(95, 100)]):
                day = (today - timedelta(days=offset)).isoformat()
                folder = dest / f"{day}-{idx:016x}"
                for name in DATABASE_NAMES:
                    _make_sqlite(folder / name, day)

            removed = prune_local_snapshots(dest, keep_days=90, min_keep=14, today=today)
            self.assertEqual(len(removed), 5)
            self.assertTrue(all(name.startswith(("2026-09-1", "2026-09-2")) for name in removed))
            self.assertTrue((dest / "backup.log").is_file())
            self.assertTrue((dest / "custom-dir").is_dir())

    def test_local_prune_preserves_min_keep_when_all_snapshots_are_old(self):
        today = date(2026, 12, 24)
        with TemporaryDirectory() as tmp:
            dest = Path(tmp)
            for idx, offset in enumerate(range(100, 118)):
                day = (today - timedelta(days=offset)).isoformat()
                folder = dest / f"{day}-{idx:016x}"
                for name in DATABASE_NAMES:
                    _make_sqlite(folder / name, day)

            removed = prune_local_snapshots(dest, keep_days=90, min_keep=14, today=today)
            self.assertEqual(len(removed), 4)
            remaining = [p for p in dest.iterdir() if p.is_dir()]
            self.assertEqual(len(remaining), 14)


if __name__ == "__main__":
    unittest.main()
