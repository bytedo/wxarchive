"""Complete calendar availability from prepared synthetic conversation dates."""
from __future__ import annotations

from contextlib import closing
import datetime as dt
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

import chat_cache
from chat_cache import CacheError, ChatCache, MAX_PAGE_BYTES
from test_chat_export import make_shard


class ChatCalendarMonthTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="chat-calendar-synthetic-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.shard = self.root / "message_0.db"

    @staticmethod
    def stamp(value):
        return int(dt.datetime.fromisoformat(value).timestamp())

    def build(self, times, *, other_times=(), lazy=False):
        rows = lambda username, timestamps, base: [
            (base + index, 1, index, username, stamp, "match 合成 " + str(index), 0)
            for index, stamp in enumerate(timestamps)]
        make_shard(self.shard, ["peer", "other"], {
            "peer": rows("peer", times, 1), "other": rows("other", other_times, 1001)})
        cache = ChatCache.build(self.root / "records.sqlite", [self.shard],
                               account_id="synthetic", source_generation=3, revision="calendar-revision",
                               read_at="2026-11-29T00:00:00+08:00", names={"peer": "合成人物"}, lazy=lazy)
        identifier = next(row["id"] for row in cache.list_conversations() if row["username"] == "peer")
        return cache, identifier

    def assert_availability(self, page, expected):
        self.assertEqual(page["months_by_year"], expected)
        self.assertIs(page["months_complete"], True)
        self.assertEqual(list(page["months_by_year"]), sorted(expected))
        for year, months in page["months_by_year"].items():
            self.assertRegex(year, r"^[0-9]{4}$")
            self.assertGreaterEqual(int(year), 1)
            self.assertLessEqual(int(year), 9999)
            self.assertTrue(months)
            self.assertEqual(months, sorted(set(months)))
            self.assertTrue(all(type(month) is int and 1 <= month <= 12 for month in months))

    def test_sparse_years_months_are_unique_sorted_and_conversation_scoped(self):
        cache, identifier = self.build([
            self.stamp("2026-09-02T00:00:00+08:00"),
            self.stamp("2023-11-30T23:59:00+08:00"),
            self.stamp("2025-06-01T00:00:00+08:00"),
            self.stamp("2023-02-01T00:00:00+08:00"),
            self.stamp("2026-01-05T12:00:00+08:00"),
            self.stamp("2023-02-02T00:00:00+08:00"), None],
            other_times=[self.stamp("2024-07-01T00:00:00+08:00")])
        expected = {"2023": [2, 11], "2025": [6], "2026": [1, 9]}
        for requested in (None, "2023-02", "2024-07", "9999-12"):
            with self.subTest(requested=requested):
                page = cache.dates(identifier, month=requested)
                self.assert_availability(page, expected)
                self.assertEqual((page["first_date"], page["last_date"]), ("2023-02-01", "2026-09-02"))
                self.assertEqual((page["unknown_time_count"], page["message_count"]), (1, 7))
                self.assertEqual((page["account_id"], page["source_generation"], page["cache_revision"],
                                  page["conversation_id"]), ("synthetic", 3, "calendar-revision", identifier))
        self.assertEqual(cache.dates(identifier, month="2023-02")["items"], [
            {"date": "2023-02-01", "message_count": 1}, {"date": "2023-02-02", "message_count": 1}])
        self.assertEqual(cache.dates(identifier, month="2024-07")["items"], [])
        self.assertEqual(cache.dates(identifier)["month"], "2026-09")

    def test_availability_follows_saved_utc8_month_year_and_leap_day_boundaries(self):
        cache, identifier = self.build([self.stamp(value) for value in (
            "2023-12-31T15:59:59+00:00", "2023-12-31T16:00:00+00:00",
            "2024-02-28T15:59:59+00:00", "2024-02-28T16:00:00+00:00",
            "2024-02-29T15:59:59+00:00", "2024-02-29T16:00:00+00:00")])
        page = cache.dates(identifier, month="2024-02")
        self.assert_availability(page, {"2023": [12], "2024": [1, 2, 3]})
        self.assertEqual(page["items"], [{"date": "2024-02-28", "message_count": 1},
                                         {"date": "2024-02-29", "message_count": 2}])
        self.assertEqual((page["first_date"], page["last_date"]), ("2023-12-31", "2024-03-01"))

    def test_unknown_zero_and_out_of_range_times_never_create_months(self):
        cache, identifier = self.build([None, 0, 2 ** 63 - 1])
        with mock.patch.object(chat_cache.dt, "datetime", wraps=dt.datetime) as clock:
            clock.now.return_value = dt.datetime(2026, 12, 1, tzinfo=chat_cache.TIMEZONE)
            page = cache.dates(identifier)
            clock.now.assert_called_once_with(chat_cache.TIMEZONE)
        self.assert_availability(page, {})
        self.assertEqual(page["month"], "2026-12")
        self.assertEqual(page["items"], [])
        self.assertIsNone(page["first_date"])
        self.assertIsNone(page["last_date"])
        self.assertEqual((page["unknown_time_count"], page["message_count"]), (3, 3))
        self.assert_availability(cache.dates(identifier, month="2024-02"), {})

    def test_unconvertible_timestamp_has_complete_empty_availability(self):
        cache, identifier = self.build(["invalid-timestamp"])
        page = cache.dates(identifier, month="2024-02")
        self.assert_availability(page, {})
        self.assertEqual((page["unknown_time_count"], page["message_count"]), (1, 1))

    def test_empty_conversation_has_complete_empty_availability(self):
        cache, identifier = self.build([])
        page = cache.dates(identifier, month="2024-02")
        self.assert_availability(page, {})
        self.assertEqual(page["items"], [])
        self.assertEqual((page["unknown_time_count"], page["message_count"]), (0, 0))

    def test_lazy_conversation_rejects_unprepared_and_returns_full_directory_after_prepare(self):
        cache, identifier = self.build([self.stamp("2023-02-01T00:00:00+08:00"),
                                        self.stamp("2026-09-01T00:00:00+08:00")], lazy=True)
        with self.assertRaises(CacheError) as failure:
            cache.dates(identifier, month="2023-02")
        self.assertEqual(failure.exception.code, "conversation_not_ready")
        cache.ensure_conversation(identifier)
        with mock.patch.object(chat_cache.chat_export, "_connect", side_effect=AssertionError("source read")):
            self.assert_availability(cache.dates(identifier, month="2023-02"), {"2023": [2], "2026": [9]})

    def test_message_window_search_and_date_filters_preserve_full_calendar_directory(self):
        cache, identifier = self.build([self.stamp("2023-02-01T00:00:00+08:00"),
                                        self.stamp("2025-06-01T00:00:00+08:00"),
                                        self.stamp("2026-09-01T00:00:00+08:00"), None])
        first = cache.messages(identifier, limit=1)
        second = cache.messages(identifier, limit=1, cursor=first["next_cursor"])
        self.assertEqual([row["record_index"] for row in first["items"] + second["items"]], [0, 1])
        self.assertEqual(cache.messages(identifier, date="2025-06-01")["total"], 1)
        self.assertEqual(cache.search(identifier, "合成", date_from="2026-09-01", date_to="2026-09-01")["total"], 1)
        self.assertEqual(cache.search(identifier, "missing")["total"], 0)
        self.assert_availability(cache.dates(identifier, month="2025-06"), {"2023": [2], "2025": [6], "2026": [9]})

    def test_legacy_cache_dates_remain_readonly_and_decode_no_message_records(self):
        cache, identifier = self.build([self.stamp("2023-02-01T00:00:00+08:00"),
                                        self.stamp("2026-09-01T00:00:00+08:00")])
        with closing(sqlite3.connect(cache.path)) as connection:
            metadata = {**cache.metadata, "content_derivation_version": 2}
            connection.execute("UPDATE metadata SET value=? WHERE name='cache'", (json.dumps(metadata),))
            connection.execute("UPDATE messages SET record='invalid-json',search_text='legacy-sentinel'")
            connection.commit()
        cache_before, source_before = cache.path.read_bytes(), self.shard.read_bytes()
        legacy = ChatCache(cache.path)
        with mock.patch.object(legacy, "_connect", wraps=legacy._connect) as connections, \
                mock.patch.object(ChatCache, "_context_record", side_effect=AssertionError("record decode")), \
                mock.patch.object(chat_cache.chat_export, "_connect", side_effect=AssertionError("source read")):
            self.assert_availability(legacy.dates(identifier, month="2023-02"), {"2023": [2], "2026": [9]})
            connections.assert_called_once_with()
        self.assertEqual(legacy.metadata, metadata)
        with closing(legacy._connect()) as connection:
            with self.assertRaises(sqlite3.OperationalError):
                connection.execute("UPDATE messages SET date=NULL")
        self.assertEqual(cache.path.read_bytes(), cache_before)
        self.assertEqual(self.shard.read_bytes(), source_before)

    def test_full_supported_year_range_fits_wire_budget_without_truncation(self):
        cache, identifier = self.build([])
        expected = {f"{year:04d}": list(range(1, 13)) for year in range(1, 10000)}
        # Inject only stored date/index rows to cover the transport's worst case
        # independently of platform timestamp limits or source message decoding.
        with closing(sqlite3.connect(cache.path)) as connection:
            connection.executemany("INSERT INTO messages VALUES(?,?,?,?,?,?,?,?)", (
                (identifier, (year - 1) * 12 + month - 1, f"month:{year}:{month}", "", "peer",
                 f"{year:04d}-{month:02d}-01", "invalid-json", "")
                for year in range(1, 10000) for month in range(1, 13)))
            connection.execute("UPDATE conversations SET message_count=? WHERE id=?", (9999 * 12, identifier))
            connection.commit()
        with mock.patch.object(ChatCache, "_context_record", side_effect=AssertionError("record decode")):
            page = cache.dates(identifier, month="9999-12")
        self.assert_availability(page, expected)
        self.assertEqual((page["first_date"], page["last_date"]), ("0001-01-01", "9999-12-01"))
        self.assertEqual((page["unknown_time_count"], page["message_count"]), (0, 119988))
        encoded = json.dumps(page, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.assertLessEqual(len(encoded), MAX_PAGE_BYTES)
        self.assertEqual(json.loads(encoded)["months_by_year"], expected)


if __name__ == "__main__":
    unittest.main()
