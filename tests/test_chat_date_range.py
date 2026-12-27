"""Inclusive local-date filters and authenticated pagination on synthetic records."""
from __future__ import annotations

import datetime as dt
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))
sys.path.insert(0, str(APP / "backend"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from chat_cache import CacheError, ChatCache, TIMEZONE
from test_chat_export import make_shard


class ChatDateRangeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="chat-range-synthetic-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.shard = self.root / "message.db"
        stamps = ["2026-11-04T23:59:59", "2026-11-05T00:00:00", "2026-11-05T23:59:59",
                  "2026-11-06T00:00:00", "2026-11-06T23:59:59", "2026-11-07T00:00:00"]
        times = [int(dt.datetime.fromisoformat(stamp).replace(tzinfo=TIMEZONE).timestamp()) for stamp in stamps]
        times += [None, 0]
        make_shard(self.shard, ["peer"], {"peer": [
            (index + 1, 1, index, "peer", time, "Straße 中文🙂 100%_ " + str(index), 0)
            for index, time in enumerate(times)]})
        self.cache = ChatCache.build(self.root / "cache.sqlite", [self.shard], account_id="synthetic",
                                     source_generation=1, revision="range-revision", names={"peer": "合成好友"},
                                     read_at="2026-11-28T00:00:00+08:00")
        self.identifier = self.cache.list_conversations()[0]["id"]

    def test_both_days_are_inclusive_and_unknown_times_are_excluded_only_when_filtered(self):
        full = self.cache.messages(self.identifier)
        self.assertEqual((full["total"], full["message_count"]), (8, 8))
        page = self.cache.messages(self.identifier, date_from="2026-11-05", date_to="2026-11-06")
        self.assertEqual([entry["record_index"] for entry in page["items"]], [1, 2, 3, 4])
        self.assertEqual((page["total"], page["message_count"]), (4, 8))
        self.assertEqual((page["date_from"], page["date_to"]), ("2026-11-05", "2026-11-06"))
        self.assertEqual(self.cache.messages(self.identifier, date_from="2026-11-05")["total"], 5)
        self.assertEqual(self.cache.messages(self.identifier, date_to="2026-11-05")["total"], 3)
        empty = self.cache.messages(self.identifier, date_from="2026-11-08")
        self.assertEqual((empty["total"], empty["items"], empty["next_cursor"], empty["previous_cursor"]),
                         (0, [], None, None))

    def test_forward_backward_cursors_keep_the_range_and_anchor_checks(self):
        window = dict(date_from="2026-11-05", date_to="2026-11-06")
        cursor, indices = None, []
        while True:
            page = self.cache.messages(self.identifier, limit=1, cursor=cursor, **window)
            indices.extend(entry["record_index"] for entry in page["items"])
            cursor = page["next_cursor"]
            if cursor is None:
                break
        self.assertEqual(indices, [1, 2, 3, 4])
        latest = self.cache.messages(self.identifier, limit=2, direction="backward", **window)
        self.assertEqual([entry["record_index"] for entry in latest["items"]], [3, 4])
        prior = self.cache.messages(self.identifier, limit=2, direction="backward",
                                    cursor=latest["previous_cursor"], **window)
        self.assertEqual([entry["record_index"] for entry in prior["items"]], [1, 2])
        token = self.cache.messages(self.identifier, limit=1, **window)["next_cursor"]
        for incompatible in ({}, dict(date_from="2026-11-05", date_to="2026-11-07")):
            with self.subTest(incompatible=incompatible), self.assertRaises(CacheError) as error:
                self.cache.messages(self.identifier, cursor=token, **incompatible)
            self.assertEqual(error.exception.code, "invalid_cursor")
        outside = self.cache.messages(self.identifier, limit=1)["items"][0]["message_id"]
        with self.assertRaises(CacheError) as error:
            self.cache.messages(self.identifier, anchor_id=outside, **window)
        self.assertEqual(error.exception.code, "message_not_found")

    def test_search_count_cache_isolated_by_dates_and_literal_casefold(self):
        statements, cursor, found = [], None, []
        original = self.cache._connect

        def connect():
            connection = original()
            connection.set_trace_callback(statements.append)
            return connection

        with mock.patch.object(self.cache, "_connect", side_effect=connect):
            while True:
                page = self.cache.search(self.identifier, "STRASSE", limit=1, cursor=cursor,
                                         date_from="2026-11-05", date_to="2026-11-06")
                self.assertEqual(page["total"], 4)
                found.extend(entry["record_index"] for entry in page["items"])
                cursor = page["next_cursor"]
                if cursor is None:
                    break
            counts = [sql for sql in statements if sql.startswith("SELECT COUNT(*) FROM messages") and "instr(" in sql]
            self.assertEqual(len(counts), 1)
            self.assertEqual(found, [1, 2, 3, 4])
            self.assertEqual(self.cache.search(self.identifier, "%_", date_from="2026-11-05", date_to="2026-11-05")["total"], 2)
            self.assertEqual(self.cache.search(self.identifier, "中文🙂")["total"], 8)
        token = self.cache.search(self.identifier, "STRASSE", limit=1, date_from="2026-11-05")["next_cursor"]
        with self.assertRaises(CacheError) as error:
            self.cache.search(self.identifier, "strasse", cursor=token, date_from="2026-11-06")
        self.assertEqual(error.exception.code, "invalid_cursor")

    def test_filtered_export_iterator_retains_source_indices_and_counts(self):
        window = dict(date_from="2026-11-05", date_to="2026-11-06")
        entries = list(self.cache.iter_messages(self.identifier, **window))
        self.assertEqual([entry["record_index"] for entry in entries], [1, 2, 3, 4])
        self.assertEqual(self.cache.range_count(self.identifier, **window), len(entries))
        self.assertEqual(self.cache.range_count(self.identifier), 8)
        self.assertTrue(all(entry["record"]["content"].startswith("Straße") for entry in entries))

    def test_invalid_dates_and_reverse_ranges_are_rejected(self):
        invalid = [dict(date_from="2026-02-30"), dict(date_to="2026-1-5"), dict(date_from=True),
                   dict(date_to=[]), dict(date_from="2026-11-06", date_to="2026-11-05")]
        for window in invalid:
            for operation in (lambda: self.cache.messages(self.identifier, **window),
                              lambda: self.cache.search(self.identifier, "正文", **window),
                              lambda: list(self.cache.iter_messages(self.identifier, **window)),
                              lambda: self.cache.range_count(self.identifier, **window)):
                with self.subTest(window=window), self.assertRaises(CacheError) as error:
                    operation()
                self.assertEqual(error.exception.code, "invalid_params")


if __name__ == "__main__":
    unittest.main()
