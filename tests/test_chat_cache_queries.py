"""Bounded query regressions using synthetic read-only SQLite snapshots."""
from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

APP_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP_DIR))
sys.path.insert(0, str(APP_DIR / "backend"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from chat_cache import CacheError, ChatCache, MAX_SEARCH_TOTALS
from test_chat_export import make_shard


class ChatCacheQueryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="chat-query-synthetic-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.shard = self.root / "message_0.db"
        self.names = {"peer": "合成人物", "other": "另一人物"}
        make_shard(self.shard, ["peer", "other"], {
            "peer": [(index + 1, 1, index, "peer", 1793971200 if index % 2 == 0 else 1794057600,
                      "Straße 中文🙂 100%_ literal " + str(index), 0) for index in range(20)],
            "other": [(501, 1, 1, "other", 1793971200, "other literal", 0)]})

    def build(self, *, lazy=False):
        return ChatCache.build(self.root / "records.sqlite", [self.shard],
                               account_id="synthetic", source_generation=1, revision="synthetic-revision",
                               read_at="2026-11-27T00:00:00+08:00", names=self.names, lazy=lazy)

    @staticmethod
    def identifier(cache, username="peer"):
        return next(row["id"] for row in cache.list_conversations() if row["username"] == username)

    @staticmethod
    def tracing(cache, statements):
        original = cache._connect

        def connect():
            connection = original()
            connection.set_trace_callback(statements.append)
            return connection

        return mock.patch.object(cache, "_connect", side_effect=connect)

    @staticmethod
    def search_counts(statements):
        return [sql for sql in statements if sql.startswith("SELECT COUNT(*) FROM messages") and "instr(" in sql]

    def test_each_read_uses_one_connection_and_decodes_only_requested_records(self):
        cache = self.build()
        identifier = self.identifier(cache)
        first = cache.messages(identifier, limit=1)["items"][0]
        calls = (
            (lambda: cache.messages(identifier, limit=1), 1),
            (lambda: cache.messages(identifier, limit=1, anchor_id=first["message_id"]), 1),
            (lambda: cache.record(identifier, first["message_id"]), 1),
            (lambda: cache.record_chunk(identifier, first["message_id"]), 1),
            (lambda: cache.dates(identifier, month="2026-11"), 0),
            (lambda: cache.locate(identifier, date="2026-11-06"), 0),
            (lambda: cache.locate(identifier, message_id=first["message_id"]), 0),
            (lambda: cache.has_participant(identifier, "peer"), 0),
            (lambda: cache.participant_usernames(identifier), 0),
            (lambda: cache.is_prepared(identifier), 0),
            (lambda: list(cache.iter_messages(identifier)), 20),
        )
        for operation, decoded in calls:
            with self.subTest(operation=operation), \
                    mock.patch.object(cache, "_connect", wraps=cache._connect) as connections, \
                    mock.patch.object(ChatCache, "_context_record", wraps=ChatCache._context_record) as records:
                operation()
                self.assertEqual(connections.call_count, 1)
                self.assertEqual(records.call_count, decoded, "read checks must not decode the final message preview")

    def test_known_search_pages_count_once_and_keep_literal_unicode_semantics(self):
        cache = self.build()
        identifier = self.identifier(cache)
        statements, matched, cursor, pages = [], [], None, 0
        with self.tracing(cache, statements), \
                mock.patch.object(ChatCache, "_context_record", wraps=ChatCache._context_record) as decoded:
            while True:
                page = cache.search(identifier, "STRASSE", limit=3, cursor=cursor)
                pages += 1
                self.assertEqual(page["total"], 20)
                matched.extend(item["record_index"] for item in page["items"])
                cursor = page["next_cursor"]
                if cursor is None:
                    break
            self.assertEqual(decoded.call_count, 20, "SQL counting and lookahead never decode result records")
        self.assertEqual(matched, list(range(20)))
        self.assertEqual(len(self.search_counts(statements)), 1)
        self.assertFalse(any("readable_message(" in sql for sql in statements))
        self.assertFalse(any("table_info(" in sql for sql in statements), "schema is inspected once when opening the cache")
        self.assertEqual(cache.search(identifier, "中文🙂")["total"], 20)
        self.assertEqual(cache.search(identifier, "%_")["total"], 20, "wildcards remain literal characters")
        self.assertEqual(cache.search(identifier, "%' OR 1=1 --")["total"], 0)
        self.assertEqual(cache.search(identifier, "strasse", date="2026-11-06")["total"], 10)
        self.assertEqual(cache.search(identifier, "strasse", date="2026-11-07")["total"], 10)

    def test_calendar_availability_reads_only_the_covering_date_index(self):
        cache = self.build()
        identifier = self.identifier(cache)
        statements = []
        with self.tracing(cache, statements), \
                mock.patch.object(ChatCache, "_context_record", wraps=ChatCache._context_record) as records:
            result = cache.dates(identifier, month="2026-10")
        self.assertEqual(result["months_by_year"], {"2026": [11]})
        self.assertIs(result["months_complete"], True)
        self.assertEqual(result["items"], [])
        records.assert_not_called()
        date_queries = [sql for sql in statements if "FROM messages" in sql]
        self.assertEqual(len(date_queries), 3)
        with closing(cache._connect()) as connection:
            for statement in date_queries:
                with self.subTest(statement=statement):
                    plan = [row[3] for row in connection.execute("EXPLAIN QUERY PLAN " + statement)]
                    self.assertTrue(any("COVERING INDEX message_date" in detail for detail in plan), plan)
                    self.assertFalse(any("SCAN messages" in detail for detail in plan), plan)

    def test_search_total_lru_is_bounded_and_separates_query_date_and_conversation(self):
        cache = self.build()
        identifier, other = self.identifier(cache), self.identifier(cache, "other")
        statements = []
        with self.tracing(cache, statements):
            cache.search(identifier, "literal")
            cache.search(identifier, "LITERAL")
            cache.search(identifier, "literal", date="2026-11-06")
            cache.search(other, "literal")
            self.assertEqual(len(self.search_counts(statements)), 3)
            for number in range(MAX_SEARCH_TOTALS):
                cache.search(identifier, "missing " + str(number))
            self.assertEqual(len(cache._search_totals), MAX_SEARCH_TOTALS)
            before = len(self.search_counts(statements))
            cache.search(identifier, "literal")
            self.assertEqual(len(self.search_counts(statements)), before + 1, "evicted totals are recomputed")
        token = cache.search(identifier, "literal", limit=1)["next_cursor"]
        with self.assertRaises(CacheError) as failure:
            cache.search(identifier, "literal", date="2026-11-06", cursor=token)
        self.assertEqual(failure.exception.code, "invalid_cursor")

    def test_preparing_another_conversation_preserves_cached_totals_and_commits_invalidation(self):
        cache = self.build(lazy=True)
        identifier, other = self.identifier(cache), self.identifier(cache, "other")
        cache.ensure_conversation(identifier)
        statements = []
        with self.tracing(cache, statements), \
                mock.patch.object(cache, "_invalidate_search_counts", wraps=cache._invalidate_search_counts) as invalidated:
            self.assertEqual(cache.search(identifier, "literal")["total"], 20)
            cache.ensure_conversation(other)
            invalidated.assert_called_once_with(other)
            self.assertEqual(cache.search(identifier, "literal")["total"], 20)
            self.assertEqual(len(self.search_counts(statements)), 1)
            self.assertFalse(cache.ensure_conversation(other)["changed"])
            invalidated.assert_called_once_with(other)

    def test_legacy_search_counts_once_rederives_text_and_keeps_snapshot_bytes(self):
        original = self.build()
        identifier = self.identifier(original)
        with closing(sqlite3.connect(original.path)) as connection:
            metadata = {**original.metadata, "content_derivation_version": 2}
            connection.execute("UPDATE metadata SET value=? WHERE name='cache'", (json.dumps(metadata),))
            connection.execute("UPDATE messages SET search_text='legacy-index-sentinel'")
            connection.commit()
        before = original.path.read_bytes()
        legacy = ChatCache(original.path)
        statements, matched, cursor = [], [], None
        with self.tracing(legacy, statements):
            while True:
                page = legacy.search(identifier, "STRASSE", limit=4, cursor=cursor)
                self.assertEqual(page["total"], 20)
                matched.extend(item["record_index"] for item in page["items"])
                cursor = page["next_cursor"]
                if cursor is None:
                    break
        self.assertEqual(matched, list(range(20)))
        self.assertEqual(len(self.search_counts(statements)), 1)
        self.assertTrue(any("readable_message(record)" in sql for sql in self.search_counts(statements)))
        self.assertEqual(legacy.search(identifier, "legacy-index-sentinel")["total"], 0)
        self.assertEqual(original.path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
