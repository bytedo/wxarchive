"""Persistent decrypted-source cache tests on synthetic SQLite only."""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import threading
import unittest
from unittest import mock

APP_DIR = Path(__file__).resolve().parents[1]
TEST_DIR = Path(__file__).resolve().parent
import sys
sys.path.insert(0, str(APP_DIR))
sys.path.insert(0, str(APP_DIR / "backend"))
sys.path.insert(0, str(TEST_DIR))

from chat_source_cache import DatabaseSnapshotCache, SourceCacheError  # noqa: E402
from sns_snapshot import SnapshotCancelled  # noqa: E402


def make_db(path: Path, marker: str = "one"):
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("CREATE TABLE marker(value TEXT PRIMARY KEY)")
        connection.execute("INSERT INTO marker VALUES(?)", (marker,))
        connection.commit()


class DatabaseSnapshotCacheTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="source-cache-synthetic-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.source_root = self.root / "sources"
        self.source_root.mkdir()
        self.cache = DatabaseSnapshotCache(self.root / "software-cache", "account:synthetic")

    def source(self, name="message_0.db", marker="one", wal=False):
        path = self.source_root / name
        make_db(path, marker=marker)
        if wal:
            with closing(sqlite3.connect(path)) as connection:
                connection.execute("PRAGMA wal_autocheckpoint=0")
                connection.execute("UPDATE marker SET value=?", ("two",))
                connection.commit()
        return path

    def create(self, output: Path, marker="one"):
        make_db(output, marker=marker)

    def test_get_or_create_preserves_source_name_and_reuses_hit(self):
        source = self.source("message_0.db")
        calls = []
        path, reused = self.cache.get_or_create(source, lambda output: (calls.append(output), self.create(output))[1])
        self.assertEqual(path.name, "message_0.sqlite")
        self.assertFalse(reused)
        self.assertEqual([output.name for output in calls], [path.name])
        again, reused_again = self.cache.get_or_create(source, lambda output: self.create(output, marker="wrong"))
        self.assertEqual(again, path)
        self.assertTrue(reused_again)
        with closing(sqlite3.connect(path)) as connection:
            self.assertEqual(connection.execute("SELECT value FROM marker").fetchone()[0], "one")

    def test_manifest_is_safe_and_metadata_contains_no_message_content(self):
        source = self.source("message_1.db")
        path, reused = self.cache.get_or_create(source, self.create)
        manifest = json.loads(path.with_name("cache-manifest.json").read_text(encoding="utf-8"))
        metadata = manifest["metadata"]
        self.assertEqual(metadata["kind"], "database-snapshot")
        self.assertEqual(metadata["schema_version"], 1)
        self.assertEqual(metadata["account_id"], "account:synthetic")
        self.assertTrue(metadata["source_relative_path"].endswith(source.name))
        self.assertEqual(metadata["snapshot_name"], "message_1.sqlite")
        manifest_text = json.dumps(manifest).lower()
        self.assertTrue(manifest_text.count("message") == manifest_text.count("message_1"), "only allowed file label appears")
        self.assertIn("identity", manifest)

    def test_changed_database_only_misses_that_entry(self):
        first = self.source("message_0.db")
        second = self.source("message_1.db")
        first_path, _ = self.cache.get_or_create(first, self.create)
        second_path, _ = self.cache.get_or_create(second, self.create)
        with closing(sqlite3.connect(first)) as connection:
            connection.execute("INSERT INTO marker VALUES(?)", ("changed",))
            connection.commit()
        new_first, reused_first = self.cache.get_or_create(first, self.create)
        new_second, reused_second = self.cache.get_or_create(second, self.create)
        self.assertFalse(reused_first)
        self.assertNotEqual(new_first, first_path)
        self.assertTrue(reused_second)
        self.assertEqual(new_second, second_path)

    def test_wal_identity_changes_cache_key(self):
        source = self.source("message_0.db")
        first, _ = self.cache.get_or_create(source, self.create)
        with closing(sqlite3.connect(source)) as connection:
            connection.execute("PRAGMA wal_autocheckpoint=0")
            connection.execute("UPDATE marker SET value=? WHERE value=?", ("changed", "one"))
            connection.commit()
        second, reused = self.cache.get_or_create(source, self.create)
        self.assertFalse(reused)
        self.assertNotEqual(first, second)

    def test_identity_change_after_creation_discards_staging(self):
        source = self.source("message_0.db")
        def delayed_create(output: Path):
            self.create(output)
            with closing(sqlite3.connect(source)) as connection:
                connection.execute("UPDATE marker SET value=?", ("during",))
                connection.commit()
        with self.assertRaises(SourceCacheError) as caught:
            self.cache.get_or_create(source, delayed_create)
        self.assertEqual(caught.exception.code, "source_changed")
        self.assertFalse(list(self.cache.account_directory.glob("staging-*")))

    def test_get_rejects_modified_snapshot_and_unsafe_entries(self):
        source = self.source("message_0.db")
        path, reused = self.cache.get_or_create(source, self.create)
        self.assertFalse(reused)
        self.assertEqual(self.cache.get(source), path)
        with closing(sqlite3.connect(path)) as connection:
            connection.execute("INSERT INTO marker VALUES(?)", ("tampered",))
            connection.commit()
        self.assertIsNone(self.cache.get(source))
        manifest = json.loads(path.with_name("cache-manifest.json").read_text(encoding="utf-8"))
        manifest["metadata"]["account_id"] = "account:other"
        path.with_name("cache-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        self.assertIsNone(self.cache.get(source))

    def test_paths_must_stay_inside_program_cache(self):
        source = self.source("message_0.db")
        path, _ = self.cache.get_or_create(source, self.create)
        self.assertIn(str(self.cache.account_directory.resolve()), str(path.resolve()))
        self.assertIsNone(self.cache.get(self.root / "outside.db"))

    def test_progress_reports_reuse_and_create(self):
        source = self.source("message_0.db")
        events = []
        self.cache.get_or_create(source, self.create, progress=events.append)
        self.assertTrue(any(event.get("phase") != "reuse" for event in events))
        events.clear()
        self.cache.get_or_create(source, self.create, progress=events.append)
        self.assertEqual([event["phase"] for event in events], ["reuse"])

    def test_invalid_account_and_source_paths_are_safe(self):
        with self.assertRaises(SourceCacheError):
            DatabaseSnapshotCache(self.root / "cache", "")
        with self.assertRaises(SourceCacheError):
            self.cache.get_or_create(self.source_root / "missing.db", self.create)

    def test_cancel_prevents_creation_and_cleans_staging(self):
        source = self.source("message_0.db")
        stop = threading.Event()
        stop.set()
        with self.assertRaises(Exception):
            self.cache.get_or_create(source, self.create, cancel=stop)
        self.assertFalse(list(self.cache.account_directory.glob("staging-*")))

    def test_rejects_existing_junction_root_before_writes(self):
        target = self.root / "target-cache"
        target.mkdir()
        junction = self.root / "junction-cache"
        subprocess.run(["cmd", "/c", "mklink", "/J", str(junction), str(target)],
                       check=True, capture_output=True)
        with self.assertRaises(SourceCacheError):
            DatabaseSnapshotCache(junction, "account:synthetic")
        self.assertFalse((junction / "accounts").exists())
        self.assertFalse((target / "accounts").exists())

    def test_unsafe_creator_leaves_unknown_staging_and_no_entry(self):
        source = self.source("message_0.db")
        def unsafe_create(output: Path):
            output.write_bytes(b"not sqlite")
            staging = output.parent
            staging.joinpath("unknown.json").write_text("outside", encoding="utf-8")
        with self.assertRaises(SourceCacheError):
            self.cache.get_or_create(source, unsafe_create)
        self.assertTrue(list(self.cache.account_directory.glob("staging-*")))
        self.assertFalse(list(self.cache.account_directory.glob("entry-message_0-*")))

    def test_corrupt_cached_entry_is_repaired_without_deleting_it(self):
        source = self.source("message_0.db")
        original, reused = self.cache.get_or_create(source, self.create)
        self.assertFalse(reused)
        with closing(sqlite3.connect(original)) as connection:
            connection.execute("INSERT INTO marker VALUES(?)", ("tampered",))
            connection.commit()
        self.assertIsNone(self.cache.get(source))
        repaired, reused = self.cache.get_or_create(source, self.create)
        self.assertFalse(reused)
        self.assertNotEqual(repaired, original)
        self.assertTrue(original.exists())
        self.assertEqual(self.cache.get(source), repaired)

    def test_malformed_manifest_is_a_cache_miss_and_is_repaired(self):
        source = self.source("message_0.db")
        original, reused = self.cache.get_or_create(source, self.create)
        self.assertFalse(reused)
        manifest_path = original.with_name("cache-manifest.json")
        manifest_path.write_text(json.dumps({
            "metadata": None,
            "identity": {"account_id": "account:synthetic"},
            "artifact": {"size": 1, "mtime_ns": 1, "header_hash": "0"},
        }), encoding="utf-8")
        self.assertIsNone(self.cache.get(source))
        repaired, reused = self.cache.get_or_create(source, self.create)
        self.assertFalse(reused)
        self.assertNotEqual(repaired, original)
        self.assertTrue(original.exists())
        self.assertEqual(self.cache.get(source), repaired)

    def test_manifest_reparse_point_is_never_read(self):
        source = self.source("message_0.db")
        original, _ = self.cache.get_or_create(source, self.create)
        external = self.root / "external-manifest.json"
        external.write_text("outside", encoding="utf-8")
        manifest_path = original.with_name("cache-manifest.json")
        manifest_path.unlink()
        subprocess.run(["cmd", "/c", "mklink", "/H", str(manifest_path), str(external)],
                       check=True, capture_output=True)
        self.assertIsNone(self.cache.get(source))
        repaired, reused = self.cache.get_or_create(source, self.create)
        self.assertFalse(reused)
        self.assertNotEqual(repaired, original)

    def test_unexpected_snapshot_directory_is_preserved(self):
        source = self.source("message_0.db")
        unexpected = "message_0.sqlite"
        def unsafe_create(output: Path):
            staging = output.parent
            staging.joinpath(unexpected).mkdir()
            staging.joinpath(unexpected, "child.db").write_bytes(b"outside")
        with self.assertRaises(SourceCacheError):
            self.cache.get_or_create(source, unsafe_create)
        stagings = list(self.cache.account_directory.glob("staging-*"))
        self.assertEqual(len(stagings), 1)
        self.assertTrue((stagings[0] / unexpected / "child.db").exists())
        self.assertFalse(list(self.cache.account_directory.glob("entry-message_0-*")))

    def test_verify_cancel_is_translated_and_preserves_staging(self):
        source = self.source("message_0.db")
        class DelayedCancel:
            def __init__(self):
                self.calls = 0

            def is_set(self):
                self.calls += 1
                return self.calls > 4

        stop = DelayedCancel()
        with self.assertRaises(SnapshotCancelled):
            self.cache.get_or_create(source, self.create, cancel=stop)
        self.assertFalse(list(self.cache.account_directory.glob("staging-*")))
        self.assertFalse(list(self.cache.account_directory.glob("entry-message_0-*")))
