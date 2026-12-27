"""Synthetic media catalogs: streaming, cancellation, identity and cleanup."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

import chat_media
from chat_media_catalog import MediaCatalogError, MediaFileCatalog
import chat_media_catalog
from sns_snapshot import SnapshotCancelled


class MediaCatalogTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="media-catalog-synthetic-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def catalog(self, **kwargs):
        catalog = MediaFileCatalog(self.root, **kwargs)
        self.addCleanup(catalog.close)
        return catalog

    def test_allocation_is_lazy_and_close_preserves_its_parent(self):
        keep = self.root / "keep.txt"
        keep.write_text("synthetic unrelated file", encoding="utf-8")
        catalog = self.catalog()
        self.assertEqual(catalog.stats(), {"trees": 0, "files": 0, "bytes": 0})
        self.assertEqual(list(self.root.iterdir()), [keep])
        catalog.ensure("msg/video", lambda: iter([("clip.mp4", "msg/video/clip.mp4")]))
        temporary = catalog._path.parent
        self.assertTrue(temporary.is_dir())
        catalog.close()
        catalog.close()
        self.assertFalse(temporary.exists())
        self.assertEqual(keep.read_text("utf-8"), "synthetic unrelated file")

    def test_tree_scan_is_reused_and_unicode_names_keep_their_scope(self):
        catalog = self.catalog()
        scan = mock.Mock(return_value=iter([("Straße.PNG", "msg/attach/peer/Straße.PNG")]))
        catalog.ensure("peer", scan)
        with mock.patch.object(catalog, "_connect", side_effect=AssertionError("ready trees need no database open")):
            catalog.ensure("peer", scan)
        catalog.ensure("other", lambda: iter([("STRASSE.png", "msg/attach/other/STRASSE.png")]))
        scan.assert_called_once_with()
        self.assertEqual(list(catalog.iter_paths("peer", "STRASSE.png")), ["msg/attach/peer/Straße.PNG"])
        self.assertEqual(list(catalog.iter_paths("other", "straße.PNG")), ["msg/attach/other/STRASSE.png"])
        self.assertEqual(list(catalog.iter_paths("missing", "STRASSE.png")), [])
        self.assertEqual(catalog.stats()["files"], 2)

    def test_cancelled_scan_rolls_back_written_batches_and_can_retry(self):
        catalog = self.catalog()
        catalog.ensure("ready", lambda: iter([("ready.png", "ready/ready.png")]))
        cancel = threading.Event()

        def scan():
            for index in range(600):
                if index == 330:
                    cancel.set()
                yield f"file-{index}.dat", f"pending/file-{index}.dat"

        with self.assertRaises(SnapshotCancelled):
            catalog.ensure("pending", scan, cancel)
        self.assertEqual(catalog.stats()["files"], 1)
        self.assertEqual(catalog.stats()["trees"], 1)
        cancel.clear()
        catalog.ensure("pending", lambda: iter([("new.dat", "pending/new.dat")]), cancel)
        self.assertEqual(list(catalog.iter_paths("pending", "new.dat")), ["pending/new.dat"])

    def test_failed_scan_keeps_only_previously_committed_trees(self):
        catalog = self.catalog()

        def broken():
            for index in range(300):
                yield str(index), f"video/{index}"
            raise PermissionError("synthetic scanner failure")

        with self.assertRaises(MediaCatalogError) as captured:
            catalog.ensure("video", broken)
        self.assertEqual(captured.exception.code, "media_database_unavailable")
        self.assertEqual(catalog.stats()["files"], 0)
        self.assertEqual(catalog.stats()["trees"], 0)
        catalog.ensure("video", lambda: iter([("ok", "video/ok")]))
        self.assertEqual(list(catalog.iter_paths("video", "ok")), ["video/ok"])

    def test_waiting_scan_can_cancel_without_stopping_another_owner(self):
        catalog = self.catalog()
        entered, release, cancelled = threading.Event(), threading.Event(), threading.Event()
        cancel = threading.Event()
        errors = []

        def scan():
            entered.set()
            if not release.wait(3):
                raise RuntimeError("synthetic scanner was not released")
            yield "ready", "ready/ready"

        def owner():
            try:
                catalog.ensure("ready", scan)
            except BaseException as error:
                errors.append(error)

        def waiter():
            try:
                catalog.ensure("pending", lambda: iter([]), cancel)
            except SnapshotCancelled:
                cancelled.set()
            except BaseException as error:
                errors.append(error)

        first = threading.Thread(target=owner)
        second = threading.Thread(target=waiter)
        first.start()
        try:
            self.assertTrue(entered.wait(2))
            second.start()
            cancel.set()
            self.assertTrue(cancelled.wait(2))
        finally:
            release.set()
            first.join(3)
            if second.ident is not None:
                second.join(3)
        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(catalog.stats()["trees"], 1)

    def test_disk_limit_is_explicit_and_does_not_publish_partial_results(self):
        catalog = self.catalog(maximum_bytes=64 * 1024)
        catalog.ensure("ready", lambda: iter([("ready", "ready/ready")]))
        rows = lambda: ((f"file-{index}.dat", f"video/{'x' * 160}/file-{index}.dat") for index in range(4000))
        with self.assertRaises(MediaCatalogError) as captured:
            catalog.ensure("large", rows)
        self.assertEqual(captured.exception.code, "media_lookup_limit")
        self.assertEqual(catalog.stats()["files"], 1)
        self.assertEqual(catalog.stats()["trees"], 1)
        self.assertEqual(list(catalog.iter_paths("ready", "ready")), ["ready/ready"])
        scanner = mock.Mock()
        with self.assertRaises(MediaCatalogError):
            catalog.ensure("large", scanner)
        scanner.assert_not_called()

    def test_invalid_paths_and_oversized_fields_never_enter_the_index(self):
        catalog = self.catalog()
        for relative, name in (("../outside.png", "outside.png"), ("C:/outside.png", "outside.png"),
                               ("/outside.png", "outside.png"), ("good/ok.png", "x" * 241)):
            with self.subTest(relative=relative, name_length=len(name)), self.assertRaises(MediaCatalogError):
                catalog.ensure("tree", lambda: iter([(name, relative)]))
            self.assertEqual(catalog.stats()["files"], 0)

    def test_connection_is_closed_when_pragma_initialisation_fails(self):
        catalog = self.catalog()
        catalog.ensure("ready", lambda: iter([]))
        connection = mock.Mock()
        connection.execute.side_effect = sqlite3.DatabaseError("synthetic pragma failure")
        with mock.patch.object(chat_media_catalog.sqlite3, "connect", return_value=connection):
            with self.assertRaises(sqlite3.DatabaseError):
                catalog._connect()
        connection.close.assert_called_once_with()

    def test_ready_tree_memory_cache_is_bounded_and_evicted_trees_remain_available(self):
        catalog = self.catalog()
        for index in range(chat_media_catalog.CATALOG_READY_TREES + 1):
            catalog.ensure(f"tree-{index}", lambda: iter([]))
        self.assertEqual(len(catalog._ready_trees), chat_media_catalog.CATALOG_READY_TREES)
        self.assertNotIn("tree-0", catalog._ready_trees)
        scanner = mock.Mock()
        catalog.ensure("tree-0", scanner)
        scanner.assert_not_called()
        self.assertIn("tree-0", catalog._ready_trees)
        self.assertEqual(len(catalog._ready_trees), chat_media_catalog.CATALOG_READY_TREES)


class ResolverCatalogTests(unittest.TestCase):
    setUp = MediaCatalogTests.setUp

    def resolver(self):
        account = self.root / "account"
        account.mkdir(exist_ok=True)
        resolver = chat_media.ChatMediaResolver(account, mock.Mock(), index_dir=self.root)
        self.addCleanup(resolver.close)
        return resolver

    def test_duplicate_names_remain_ambiguous_and_surviving_files_are_not_truncated(self):
        resolver = self.resolver()
        files = []
        for index in range(chat_media.MAX_CANDIDATES + 7):
            path = resolver.account_root / "msg/video" / str(index) / "same.mp4"
            path.parent.mkdir(parents=True)
            path.write_bytes(b"synthetic clip")
            files.append(path)
        with self.assertRaises(chat_media.SourceUnavailable) as captured:
            resolver._find_media_paths("video", ["same.mp4"])
        self.assertEqual(captured.exception.code, "media_ambiguous")
        # Delete the first 65 discovered files, beyond the old in-memory cap.
        # The complete disk index must still find the surviving later files.
        indexed = list(resolver._file_index.iter_paths("msg/video", "same.mp4"))
        for relative in indexed[:chat_media.MAX_CANDIDATES + 1]:
            (resolver.account_root / relative).unlink()
        matches = resolver._find_media_paths("video", ["SAME.MP4", "same.mp4"])
        self.assertEqual(set(matches), {path for path in files if path.exists()})
        self.assertEqual(len(matches), 6)

    def test_image_paths_are_limited_to_the_selected_conversation(self):
        resolver = self.resolver()
        expected = {}
        for username in ("synthetic-peer", "synthetic-other"):
            digest = hashlib.md5(username.encode()).hexdigest()
            path = resolver.account_root / "msg/attach" / digest / "2026-11/Img/image.dat"
            path.parent.mkdir(parents=True)
            path.write_bytes(b"synthetic image")
            expected[username] = path
        for username in expected:
            matches = resolver._find_media_paths("image", ["image.dat"], conversation_username=username)
            self.assertEqual(matches, [expected[username]])

    def test_explicit_refresh_observes_new_files_and_discards_the_old_catalog(self):
        resolver = self.resolver()
        self.assertEqual(resolver._find_media_paths("video", ["new.mp4"]), [])
        previous = resolver._file_index._path.parent
        path = resolver.account_root / "msg/video/new.mp4"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"synthetic clip")
        self.assertEqual(resolver._find_media_paths("video", ["new.mp4"]), [])
        resolver.refresh_sources()
        self.assertFalse(previous.exists())
        self.assertEqual(resolver._find_media_paths("video", ["new.mp4"]), [path])

    def test_large_single_directory_checks_cancel_during_entry_iteration(self):
        resolver = self.resolver()
        base = resolver.account_root / "msg/video"
        base.mkdir(parents=True)
        for index in range(100):
            (base / f"clip-{index}.mp4").write_bytes(b"synthetic clip")
        cancel = threading.Event()
        actual_scandir = chat_media.os.scandir

        @contextmanager
        def interrupted_scan(path):
            with actual_scandir(path) as entries:
                def interrupting_entries():
                    for index, entry in enumerate(entries):
                        if index == 35:
                            cancel.set()
                        yield entry
                yield interrupting_entries()

        with mock.patch.object(chat_media.os, "scandir", side_effect=interrupted_scan):
            with self.assertRaises(SnapshotCancelled):
                resolver._find_media_paths("video", ["clip-0.mp4"], cancel)
        self.assertEqual(resolver._file_index.stats()["trees"], 0)
        self.assertEqual(resolver._file_index.stats()["files"], 0)


if __name__ == "__main__":
    unittest.main()
