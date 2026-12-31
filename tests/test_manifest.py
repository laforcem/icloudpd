import logging
import os
from collections.abc import Iterator
from pathlib import Path
from unittest import TestCase

import pytest

from icloudpd import manifest


class OpenManifestTestCase(TestCase):
    @pytest.fixture(autouse=True)
    def inject_fixtures(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.logger = logging.getLogger("test_manifest")

    def test_open_creates_db_file_under_dot_icloudpd(self) -> None:
        download_dir = str(self.tmp_path)
        handle = manifest.open(self.logger, download_dir)
        self.assertIsNotNone(handle)
        db_path = os.path.join(download_dir, ".icloudpd", "state.db")
        self.assertTrue(os.path.isfile(db_path))
        assert handle is not None
        manifest.close(handle)

    def test_open_creates_downloaded_assets_table(self) -> None:
        download_dir = str(self.tmp_path)
        handle = manifest.open(self.logger, download_dir)
        assert handle is not None
        cursor = handle.connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='downloaded_assets'"
        )
        self.assertEqual(cursor.fetchone()[0], "downloaded_assets")
        manifest.close(handle)

    def test_open_is_idempotent_across_processes(self) -> None:
        download_dir = str(self.tmp_path)
        handle1 = manifest.open(self.logger, download_dir)
        assert handle1 is not None
        manifest.close(handle1)
        handle2 = manifest.open(self.logger, download_dir)
        assert handle2 is not None
        manifest.close(handle2)

    def test_open_returns_none_and_logs_on_unwritable_directory(self) -> None:
        blocker_path = os.path.join(str(self.tmp_path), "blocked")
        with open(blocker_path, "w") as f:
            f.write("not a directory")
        handle = manifest.open(self.logger, blocker_path)
        self.assertIsNone(handle)


class RecordSeenTestCase(TestCase):
    @pytest.fixture(autouse=True)
    def inject_fixtures(self, tmp_path: Path) -> Iterator[None]:
        self.tmp_path = tmp_path
        self.logger = logging.getLogger("test_manifest")
        handle = manifest.open(self.logger, str(self.tmp_path))
        assert handle is not None
        self.handle = handle
        yield
        manifest.close(self.handle)

    def test_record_seen_inserts_new_row(self) -> None:
        manifest.record_seen(self.logger, self.handle, "REC1", "/data/IMG_1.JPG", 12345)
        rows = manifest.get_all_for_asset(self.handle, "REC1")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].record_name, "REC1")
        self.assertEqual(rows[0].local_path, "/data/IMG_1.JPG")
        self.assertEqual(rows[0].size_bytes, 12345)
        self.assertIsNone(rows[0].checksum)
        self.assertEqual(rows[0].first_downloaded_utc, rows[0].last_seen_utc)

    def test_record_seen_on_existing_row_updates_last_seen_only(self) -> None:
        manifest.record_seen(self.logger, self.handle, "REC1", "/data/IMG_1.JPG", 12345)
        first_seen = manifest.get_all_for_asset(self.handle, "REC1")[0].first_downloaded_utc

        manifest.record_seen(self.logger, self.handle, "REC1", "/data/IMG_1.JPG", 12345)
        rows = manifest.get_all_for_asset(self.handle, "REC1")

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].first_downloaded_utc, first_seen)

    def test_record_seen_different_local_path_same_record_name_adds_second_row(self) -> None:
        # e.g. a still photo and its Live Photo video component
        manifest.record_seen(self.logger, self.handle, "REC1", "/data/IMG_1.JPG", 12345)
        manifest.record_seen(self.logger, self.handle, "REC1", "/data/IMG_1_HEVC.MOV", 99999)

        rows = manifest.get_all_for_asset(self.handle, "REC1")
        self.assertEqual(len(rows), 2)
        paths = {row.local_path for row in rows}
        self.assertEqual(paths, {"/data/IMG_1.JPG", "/data/IMG_1_HEVC.MOV"})

    def test_record_seen_swallows_sqlite_errors(self) -> None:
        manifest.close(self.handle)  # closed connection -> sqlite3.ProgrammingError on use
        # Must not raise
        manifest.record_seen(self.logger, self.handle, "REC1", "/data/IMG_1.JPG", 12345)


class AllRecordsAndPruneTestCase(TestCase):
    @pytest.fixture(autouse=True)
    def inject_fixtures(self, tmp_path: Path) -> Iterator[None]:
        self.tmp_path = tmp_path
        self.logger = logging.getLogger("test_manifest")
        handle = manifest.open(self.logger, str(self.tmp_path))
        assert handle is not None
        self.handle = handle
        yield
        manifest.close(self.handle)

    def test_all_records_returns_every_row(self) -> None:
        manifest.record_seen(self.logger, self.handle, "REC1", "/data/a.jpg", 1)
        manifest.record_seen(self.logger, self.handle, "REC2", "/data/b.jpg", 2)

        rows = list(manifest.all_records(self.handle))
        self.assertEqual(len(rows), 2)
        record_names = {row.record_name for row in rows}
        self.assertEqual(record_names, {"REC1", "REC2"})

    def test_all_records_on_empty_manifest_returns_empty(self) -> None:
        rows = list(manifest.all_records(self.handle))
        self.assertEqual(rows, [])

    def test_prune_removes_only_matching_row(self) -> None:
        manifest.record_seen(self.logger, self.handle, "REC1", "/data/a.jpg", 1)
        manifest.record_seen(self.logger, self.handle, "REC1", "/data/a_HEVC.MOV", 2)

        manifest.prune(self.logger, self.handle, "REC1", "/data/a.jpg")

        rows = manifest.get_all_for_asset(self.handle, "REC1")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].local_path, "/data/a_HEVC.MOV")

    def test_prune_nonexistent_row_is_a_no_op(self) -> None:
        manifest.prune(self.logger, self.handle, "NOPE", "/data/nope.jpg")
        # Must not raise
        self.assertEqual(list(manifest.all_records(self.handle)), [])

    def test_prune_swallows_sqlite_errors(self) -> None:
        manifest.close(self.handle)  # closed connection -> sqlite3.ProgrammingError on use
        # Must not raise
        manifest.prune(self.logger, self.handle, "REC1", "/data/a.jpg")


class BatchedCommitTestCase(TestCase):
    """record_seen must not commit (fsync) per call: writes are batched and
    become durable on close() or after every FLUSH_THRESHOLD writes.
    Durability is observed through a second, independent connection to the
    same database file, which can only see committed data."""

    @pytest.fixture(autouse=True)
    def inject_fixtures(self, tmp_path: Path) -> Iterator[None]:
        self.tmp_path = tmp_path
        self.logger = logging.getLogger("test_manifest")
        handle = manifest.open(self.logger, str(self.tmp_path))
        assert handle is not None
        self.handle = handle
        self.db_path = os.path.join(str(self.tmp_path), ".icloudpd", "state.db")
        yield
        manifest.close(self.handle)

    def _committed_row_count(self) -> int:
        import sqlite3

        observer = sqlite3.connect(self.db_path)
        try:
            cursor = observer.execute("SELECT COUNT(*) FROM downloaded_assets")
            return int(cursor.fetchone()[0])
        finally:
            observer.close()

    def test_record_seen_does_not_commit_per_call(self) -> None:
        manifest.record_seen(self.logger, self.handle, "REC1", "/data/IMG_1.JPG", 12345)
        self.assertEqual(self._committed_row_count(), 0)

    def test_close_commits_pending_writes(self) -> None:
        manifest.record_seen(self.logger, self.handle, "REC1", "/data/IMG_1.JPG", 12345)
        manifest.close(self.handle)
        self.assertEqual(self._committed_row_count(), 1)

    def test_record_seen_auto_flushes_at_threshold(self) -> None:
        for i in range(manifest.FLUSH_THRESHOLD):
            manifest.record_seen(self.logger, self.handle, f"REC{i}", f"/data/IMG_{i}.JPG", i)
        self.assertEqual(self._committed_row_count(), manifest.FLUSH_THRESHOLD)

    def test_writes_below_threshold_stay_pending_until_close(self) -> None:
        for i in range(manifest.FLUSH_THRESHOLD - 1):
            manifest.record_seen(self.logger, self.handle, f"REC{i}", f"/data/IMG_{i}.JPG", i)
        self.assertEqual(self._committed_row_count(), 0)

    def test_close_is_safe_after_close(self) -> None:
        manifest.close(self.handle)
        # Must not raise
        manifest.close(self.handle)


class PerDirectoryIsolationTestCase(TestCase):
    """Two download directories must get independent manifest databases,
    with no cross-directory visibility of rows - matching icloudpd's
    existing per-account/per-directory isolation model (see design spec)."""

    @pytest.fixture(autouse=True)
    def inject_fixtures(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.logger = logging.getLogger("test_manifest")

    def test_two_directories_get_independent_manifest_files_and_rows(self) -> None:
        dir_a = os.path.join(str(self.tmp_path), "library_a")
        dir_b = os.path.join(str(self.tmp_path), "library_b")
        os.makedirs(dir_a)
        os.makedirs(dir_b)

        handle_a = manifest.open(self.logger, dir_a)
        handle_b = manifest.open(self.logger, dir_b)
        assert handle_a is not None
        assert handle_b is not None
        try:
            manifest.record_seen(self.logger, handle_a, "REC-A", "/library_a/a.jpg", 111)
            manifest.record_seen(self.logger, handle_b, "REC-B", "/library_b/b.jpg", 222)

            db_a = os.path.join(dir_a, ".icloudpd", "state.db")
            db_b = os.path.join(dir_b, ".icloudpd", "state.db")
            self.assertTrue(os.path.isfile(db_a))
            self.assertTrue(os.path.isfile(db_b))
            self.assertNotEqual(db_a, db_b)

            rows_a = list(manifest.all_records(handle_a))
            rows_b = list(manifest.all_records(handle_b))
            self.assertEqual([row.record_name for row in rows_a], ["REC-A"])
            self.assertEqual([row.record_name for row in rows_b], ["REC-B"])

            # Neither directory's manifest knows about the other's asset
            self.assertEqual(manifest.get_all_for_asset(handle_a, "REC-B"), [])
            self.assertEqual(manifest.get_all_for_asset(handle_b, "REC-A"), [])
        finally:
            manifest.close(handle_a)
            manifest.close(handle_b)


class OpenManifestStateDirectoryTestCase(TestCase):
    @pytest.fixture(autouse=True)
    def inject_fixtures(self, tmp_path: Path) -> None:
        self.library = str(tmp_path / "library")
        self.state = str(tmp_path / "state")
        os.makedirs(self.library)
        self.logger = logging.getLogger("test_manifest_state_dir")

    def _close(self, handle: "manifest.ManifestHandle | None") -> None:
        assert handle is not None
        manifest.close(handle)

    def _make_db(self, directory: str) -> None:
        os.makedirs(directory, exist_ok=True)
        with open(os.path.join(directory, "state.db"), "wb"):
            pass

    def test_open_with_state_directory_puts_db_there_and_creates_nothing_in_library(self) -> None:
        handle = manifest.open(self.logger, self.library, self.state)
        self._close(handle)
        self.assertTrue(os.path.isfile(os.path.join(self.state, "state.db")))
        self.assertFalse(os.path.exists(os.path.join(self.library, ".icloudpd")))

    def test_open_with_state_directory_creates_missing_state_directory(self) -> None:
        nested = os.path.join(self.state, "a", "b")
        handle = manifest.open(self.logger, self.library, nested)
        self._close(handle)
        self.assertTrue(os.path.isfile(os.path.join(nested, "state.db")))

    def test_open_with_state_directory_warns_when_legacy_db_exists(self) -> None:
        legacy_dir = os.path.join(self.library, ".icloudpd")
        self._make_db(legacy_dir)
        with self.assertLogs(self.logger, level="WARNING") as captured:
            handle = manifest.open(self.logger, self.library, self.state)
        self._close(handle)
        message = "\n".join(captured.output)
        self.assertIn(os.path.join(legacy_dir, "state.db"), message)
        self.assertIn(os.path.join(self.state, "state.db"), message)

    def test_open_with_state_directory_does_not_warn_when_new_db_exists(self) -> None:
        self._make_db(os.path.join(self.library, ".icloudpd"))
        handle = manifest.open(self.logger, self.library, self.state)
        self._close(handle)
        with self.assertNoLogs(self.logger, level="WARNING"):
            handle = manifest.open(self.logger, self.library, self.state)
        self._close(handle)

    def test_open_with_unwritable_state_directory_returns_none(self) -> None:
        blocker = os.path.join(self.library, "blocker")
        with open(blocker, "w") as f:
            f.write("not a directory")
        handle = manifest.open(self.logger, self.library, os.path.join(blocker, "state"))
        self.assertIsNone(handle)
