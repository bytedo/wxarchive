"""Lazy chat cache regressions on synthetic SQLite shards."""
from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest import mock

APP_DIR = Path(__file__).resolve().parents[1]
TEST_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(APP_DIR))
sys.path.insert(0, str(APP_DIR / "backend"))
sys.path.insert(0, str(TEST_DIR))

import chat_cache
from chat_cache import CacheError, ChatCache
import chat_export
from test_chat_export import make_shard
from test_contact_export import make_contact_db, make_head_db, png_bytes
from sns_snapshot import SnapshotCancelled


class LazyChatCacheTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="chat-lazy-synthetic-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.shard = self.root / "message_0.db"
        self.second = self.root / "message_1.db"
        self.names = {"peer": "备注甲", "other": "备注甲", "group@chatroom": "合成群"}
        make_shard(self.shard, ["peer", "other", "group@chatroom"], {
            "peer": [(11, 1, 1, "peer", 1794009600, "第一条懒加载", 0),
                     (12, 1, 2, "peer", 1794057600, "第二条懒加载", 0),
                     (13, 1, 3, "peer", 1794057601, "重复懒加载", 0)],
            "other": [(21, 1, 1, "other", 1794009700, "另一条懒加载", 0)],
            "group@chatroom": [(31, 1, 1, "peer", 1794009800, "懒加载群聊", 0)]})
        make_shard(self.second, ["peer"], {
            "peer": [(11, 1, 4, "peer", 1794057601, "重复懒加载", 0)]})

    def build(self, **kwargs):
        defaults = dict(account_id="lazy-account", source_generation=9,
                        revision="lazy-revision", read_at="2026-11-08T01:00:00+08:00",
                        names=self.names, lazy=True)
        defaults.update(kwargs)
        return ChatCache.build(self.root / (defaults["revision"] + ".sqlite"),
                               [self.shard, self.second], **defaults)

    def identifier(self, cache, username="peer"):
        return next(row["id"] for row in cache.list_conversations()
                    if row["username"] == username)

    def seed(self, messages, username="peer"):
        make_shard(self.shard, ["peer", "other", "group@chatroom"], {
            "peer": messages} if username == "peer" else {username: messages})

    def test_lazy_catalog_lists_all_conversations_without_decoding_messages(self):
        with self.assertNoLogs(chat_export.__name__):
            cache = self.build()
        self.assertEqual(cache.metadata["read_mode"], "lazy")
        self.assertEqual(cache.conversation_count(), 3)
        rows = cache.list_conversations()
        self.assertEqual(len(rows), 3)
        for row in rows:
            self.assertFalse(row["prepared"])
            self.assertFalse(row["records_ready"])
            self.assertEqual(row["load_state"], "pending")
            self.assertFalse(row["counts_exact"])
            self.assertEqual(row["last_message_preview"], "")
        self.assertEqual({row["message_count"] for row in rows}, {4, 1})
        self.assertFalse(cache.summary()["prepared"])
        self.assertEqual(cache.summary()["indexed_conversations"], 0)
        self.assertFalse(cache.summary()["counts_exact"])

    def test_ensure_conversation_indexes_exact_records_once_and_exposes_aliases(self):
        cache = self.build()
        identifier = self.identifier(cache)
        first = cache.ensure_conversation(identifier)
        self.assertTrue(first["prepared"])
        self.assertTrue(first["changed"])
        self.assertFalse(cache.ensure_conversation(identifier)["changed"])
        conversation = cache.conversation(identifier)
        self.assertTrue(all(conversation[key] for key in ("prepared", "records_ready", "counts_exact")))
        self.assertEqual(conversation["load_state"], "ready")
        self.assertEqual(conversation["message_count"], 3)
        self.assertEqual(conversation["last_message_preview"], "重复懒加载")
        self.assertEqual(cache.summary()["indexed_conversations"], 1)
        self.assertEqual(cache.summary()["counts_exact"], False)
        self.assertFalse(cache.is_prepared(self.identifier(cache, "other")))
        self.assertTrue(cache.is_prepared(identifier))
        self.assertEqual([entry["record"]["content"] for entry in cache.iter_messages(identifier)],
                         ["第一条懒加载", "第二条懒加载", "重复懒加载"])

    def test_lazy_reopen_preserves_committed_sources_and_wal_mode(self):
        cache = self.build()
        with closing(sqlite3.connect(cache.path)) as connection:
            self.assertEqual(connection.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        restored = ChatCache(cache.path, names=self.names)
        self.assertEqual(restored.metadata["shard_paths"], [str(self.shard), str(self.second)])
        identifier = self.identifier(restored)
        restored.ensure_conversation(identifier)
        self.assertEqual(restored.messages(identifier)["total"], 3)
        self.assertEqual(cache.messages(identifier)["items"], restored.messages(identifier)["items"])

    def test_catalog_counts_each_physical_table_once_across_shards(self):
        events, statements = [], []
        original = chat_export._connect

        def tracked(snapshot):
            connection = original(snapshot)
            connection.set_trace_callback(statements.append)
            return connection

        with mock.patch.object(chat_export, "_connect", side_effect=tracked):
            cache = self.build(detail_progress=events.append)
        counts = [sql for sql in statements if sql.startswith("SELECT COUNT(1),MIN(")]
        self.assertEqual(len(counts), 4, "each of the four shard tables is scanned once")
        self.assertEqual(events[-1]["total"], 6, "physical rows include one migrated duplicate")
        self.assertEqual(cache.summary()["messages"], 6)

    def test_missing_conversation_is_always_a_safe_cache_error(self):
        cache = self.build()
        for operation in (cache.is_prepared, cache.conversation, cache.ensure_conversation):
            with self.subTest(operation=operation), self.assertRaises(CacheError) as failure:
                operation("chat:missing")
            self.assertEqual(failure.exception.code, "conversation_not_found")

    def test_cancel_while_waiting_for_preparation_lock_returns_without_owning_it(self):
        cache = self.build()
        identifier = self.identifier(cache)
        waiting, cancel, errors = threading.Event(), threading.Event(), []

        def prepare():
            try:
                cache.ensure_conversation(identifier, cancel=cancel,
                                          detail_progress=lambda _detail: waiting.set())
            except BaseException as error:
                errors.append(error)

        with cache._ensure_lock:
            worker = threading.Thread(target=prepare)
            worker.start()
            try:
                self.assertTrue(waiting.wait(2))
                cancel.set()
                worker.join(2)
                self.assertFalse(worker.is_alive(), "cancellation must not wait for the preparation owner")
            finally:
                cancel.set()
        worker.join(5)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], SnapshotCancelled)
        self.assertFalse(cache.is_prepared(identifier))

    def test_prepare_sql_statistics_and_sort_deliver_interruptible_heartbeats(self):
        self.shard.unlink()
        self.seed([(index + 1, 1, 2500 - index, "peer", 1794009600 + index, "合成 SQL 心跳", 0)
                   for index in range(2500)])
        for stage_index, stage in enumerate(("正在统计消息数量", "正在整理消息顺序")):
            with self.subTest(stage=stage):
                cache = self.build(revision="sql-cancel-" + str(stage_index))
                identifier = self.identifier(cache)
                cancel, stages = threading.Event(), []

                def stop_during_sql(detail):
                    if detail["detail"] == stage:
                        stages.append(detail)
                        if len(stages) == 2:
                            cancel.set()

                with mock.patch.object(chat_cache, "DETAIL_INTERVAL_SECONDS", 0):
                    with self.assertRaises(SnapshotCancelled):
                        cache.ensure_conversation(identifier, cancel=cancel, detail_progress=stop_during_sql)
                self.assertEqual(len(stages), 2, "second heartbeat occurs inside the statistics/sort SQL VM")
                self.assertFalse(cache.is_prepared(identifier))
                with closing(sqlite3.connect(cache.path)) as connection:
                    self.assertEqual(connection.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 0)
                    self.assertEqual(connection.execute("PRAGMA quick_check").fetchone()[0], "ok")

    def test_cancelled_lazy_build_removes_only_owned_sqlite_files(self):
        unowned = self.root / "keep-wal.sqlite-wal"
        unowned.write_bytes(b"unrelated")
        cancel = threading.Event()

        def stop(detail):
            if detail["detail"] == "正在保存聊天缓存":
                cancel.set()

        with self.assertRaises(SnapshotCancelled):
            self.build(revision="cancel-owned", cancel=cancel, detail_progress=stop)
        for suffix in ("", "-journal", "-wal", "-shm"):
            self.assertFalse((self.root / ("cancel-owned.sqlite" + suffix)).exists())
        self.assertEqual(unowned.read_bytes(), b"unrelated")

    def test_build_preserves_preexisting_same_name_sqlite_sidecars(self):
        for suffix in ("-journal", "-wal", "-shm"):
            with self.subTest(suffix=suffix):
                revision = "existing" + suffix
                sidecar = self.root / (revision + ".sqlite" + suffix)
                sidecar.write_bytes(b"unrelated sidecar")
                with self.assertRaises(CacheError) as failure:
                    self.build(revision=revision)
                self.assertEqual(failure.exception.code, "cache_exists")
                self.assertFalse((self.root / (revision + ".sqlite")).exists())
                self.assertEqual(sidecar.read_bytes(), b"unrelated sidecar")

    def test_empty_migration_shard_does_not_break_conversation_statistics(self):
        self.second.unlink()
        make_shard(self.second, ["peer"], {"peer": []})
        cache = self.build()
        identifier = self.identifier(cache)
        self.assertEqual(cache.conversation(identifier)["message_count"], 3)
        self.assertTrue(cache.ensure_conversation(identifier)["prepared"])
        self.assertEqual(cache.messages(identifier)["total"], 3)

    def test_lazy_reads_require_prepared_and_do_not_decode(self):
        cache = self.build()
        identifier = self.identifier(cache)
        for operation in (
                lambda: cache.messages(identifier),
                lambda: cache.search(identifier, "懒加载"),
                lambda: cache.dates(identifier),
                lambda: cache.locate(identifier, date="2026-11-06"),
                lambda: cache.record(identifier, "message:missing"),
                lambda: cache.participant_usernames(identifier),
                lambda: cache.has_participant(identifier, "peer"),
                lambda: list(cache.iter_messages(identifier))):
            with self.subTest(operation=operation):
                with self.assertRaises(CacheError) as failure:
                    operation()
                self.assertEqual(failure.exception.code, "conversation_not_ready")

    def test_ensure_failure_keeps_pending_state_and_cache_consistent(self):
        cache = self.build()
        identifier = self.identifier(cache)
        original = cache.path.read_bytes()
        missing = self.root / "message_missing.db"
        cache._shard_paths = [str(missing)]
        with self.assertRaises(CacheError) as failure:
            cache.ensure_conversation(identifier)
        self.assertEqual(failure.exception.code, "source_missing")
        self.assertFalse(cache.is_prepared(identifier))
        self.assertTrue(cache.conversation(identifier)["message_count"] >= 0)

    def test_catalog_order_does_not_change_while_a_middle_conversation_is_indexed(self):
        cache = self.build()
        rows = cache.list_conversations(limit=2)
        self.assertEqual(len(rows), 2)
        first_page = [row["id"] for row in rows]
        cache.ensure_conversation(rows[1]["id"])
        second_page = cache.list_conversations(offset=2, limit=10)
        self.assertEqual([row["id"] for row in second_page],
                         [row["id"] for row in cache.list_conversations(offset=2, limit=10)])
        self.assertNotIn(rows[1]["id"], [row["id"] for row in second_page])
        self.assertEqual(first_page, [row["id"] for row in cache.list_conversations(limit=2)])

    def test_lazy_exact_records_match_eager_records_and_names(self):
        eager = self.build(lazy=False, revision="eager-revision")
        lazy = self.build()
        eager_id = self.identifier(eager)
        lazy_id = self.identifier(lazy)
        eager_entries = list(eager.iter_messages(eager_id))
        lazy.ensure_conversation(lazy_id)
        lazy_entries = list(lazy.iter_messages(lazy_id))
        self.assertEqual(lazy_entries, eager_entries)

    def test_legacy_cache_schema_without_lazy_columns_is_ready(self):
        cache = self.build(lazy=False, revision="legacy-schema")
        identifier = self.identifier(cache)
        with closing(sqlite3.connect(cache.path)) as connection:
            connection.executescript("""
                ALTER TABLE conversations DROP COLUMN prepared;
                ALTER TABLE conversations DROP COLUMN catalog_order_time;
                UPDATE metadata SET value=replace(value,',"read_mode":"eager"','') WHERE name='cache';
            """)
            connection.commit()
        restored = ChatCache(cache.path, names=self.names)
        self.assertTrue(restored.is_prepared(identifier))
        self.assertTrue(restored.conversation(identifier)["prepared"])
        self.assertEqual(restored.summary()["prepared"], True)
        self.assertEqual([entry["record"]["content"] for entry in restored.iter_messages(identifier)],
                         ["第一条懒加载", "第二条懒加载", "重复懒加载"])

    def test_large_conversation_reads_continue_while_ensure_spills_pages(self):
        long_content = "合成溢出正文" * 1500
        self.shard.unlink()
        make_shard(self.shard, ["peer", "other"], {
            "peer": [(index + 1, 1, index, "peer", 1794009600 + index, long_content, 0)
                     for index in range(300)],
            "other": [(801, 1, 1, "other", 1794009600, "已提交的会话", 0)]})
        original = chat_cache.ChatCache._build_conversation

        def small_write_cache(target, *args, **kwargs):
            target.execute("PRAGMA cache_size=8")
            return original(target, *args, **kwargs)

        for stop in (False, True):
            with self.subTest(cancel=stop):
                cache = self.build(revision="spill-cancel" if stop else "spill-commit")
                pending, ready = self.identifier(cache), self.identifier(cache, "other")
                cache.ensure_conversation(ready)
                committed = cache.messages(ready)
                entered, release, cancel = threading.Event(), threading.Event(), threading.Event()
                results, reader_results, errors = {}, {}, []

                def paused(detail):
                    if detail["detail"] == "正在读取聊天消息" and detail["completed"] >= 256 and not entered.is_set():
                        entered.set()
                        release.wait(10)

                def prepare():
                    try:
                        results["value"] = cache.ensure_conversation(pending, cancel=cancel, detail_progress=paused)
                    except BaseException as error:
                        errors.append(error)

                def read_committed():
                    try:
                        restored = ChatCache(cache.path, names=self.names)
                        reader_results.update(page=restored.messages(ready), pending=restored.is_prepared(pending),
                                              summary=restored.summary())
                    except BaseException as error:
                        reader_results["error"] = error

                with mock.patch.object(chat_cache.ChatCache, "_build_conversation", side_effect=small_write_cache), \
                        mock.patch.object(chat_cache, "DETAIL_INTERVAL_SECONDS", 0):
                    worker = threading.Thread(target=prepare)
                    worker.start()
                    reader = None
                    try:
                        self.assertTrue(entered.wait(10))
                        wal = cache.path.with_name(cache.path.name + "-wal")
                        self.assertGreater(wal.stat().st_size, 32, "writer has spilled real uncommitted SQLite pages")
                        reader = threading.Thread(target=read_committed)
                        reader.start()
                        reader.join(2)
                        self.assertFalse(reader.is_alive(), "a reader must not wait for the paused writer")
                        self.assertNotIn("error", reader_results)
                        self.assertEqual(reader_results["page"], committed)
                        self.assertFalse(reader_results["pending"])
                        self.assertEqual(reader_results["summary"]["indexed_conversations"], 1)
                        if stop:
                            cancel.set()
                    finally:
                        release.set()
                        worker.join(10)
                        if reader is not None:
                            reader.join(10)
                self.assertFalse(worker.is_alive())
                self.assertEqual(cache.messages(ready), committed)
                if stop:
                    self.assertEqual(len(errors), 1)
                    self.assertIsInstance(errors[0], SnapshotCancelled)
                    self.assertFalse(cache.is_prepared(pending))
                    with closing(sqlite3.connect(cache.path)) as connection:
                        self.assertEqual(connection.execute("SELECT COUNT(*) FROM messages WHERE conversation_id=?",
                                                            (pending,)).fetchone()[0], 0)
                        self.assertEqual(connection.execute("PRAGMA quick_check").fetchone()[0], "ok")
                    self.assertTrue(cache.ensure_conversation(pending)["changed"], "a cancelled write remains retryable")
                else:
                    self.assertFalse(errors)
                    self.assertTrue(results["value"]["prepared"])
                    self.assertTrue(cache.is_prepared(pending))
                self.assertEqual(cache.summary()["indexed_conversations"], 2)

    def test_cancel_before_commit_keeps_conversation_pending_and_other_ready(self):
        cache = self.build()
        first = self.identifier(cache)
        second = self.identifier(cache, "other")
        self.assertTrue(cache.ensure_conversation(first)["prepared"])
        cancel = threading.Event()
        entered = threading.Event()
        errors = []
        original = chat_cache.ChatCache._build_conversation

        def blocked_build(*args, **kwargs):
            entered.set()
            cancel.wait(5)
            return original(*args, **kwargs)

        with mock.patch.object(chat_cache.ChatCache, "_build_conversation", side_effect=blocked_build):
            def prepare():
                try:
                    cache.ensure_conversation(second, cancel=cancel)
                except BaseException as error:
                    errors.append(error)

            worker = threading.Thread(target=prepare)
            worker.start()
            self.assertTrue(entered.wait(5))
            cancel.set()
            worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], SnapshotCancelled)
        self.assertTrue(cache.is_prepared(first))
        self.assertFalse(cache.is_prepared(second))
        self.assertTrue(cache.summary()["indexed_conversations"], 1)


if __name__ == "__main__":
    unittest.main()
