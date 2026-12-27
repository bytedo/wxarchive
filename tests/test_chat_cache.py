"""Chat cache tests on synthetic SQLite shards without live WeChat access."""
from __future__ import annotations

import base64
from contextlib import closing
import datetime as dt
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from chat_cache import CacheError, ChatCache, ENRICHMENT_BUDGET, MAX_FIELD_BYTES, MAX_PAGE_BYTES, MAX_PREVIEW_CHARS
import chat_cache
import chat_export
from chat_content import CONTENT_DERIVATION_VERSION
from sns_snapshot import SnapshotCancelled
from test_chat_export import make_shard


class ChatCacheTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="chat-cache-synthetic-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.shard = self.root / "message_0.db"
        self.names = {"peer": "备注甲", "me": "我", "group@chatroom": "测试群", "other": "备注甲"}

    def build(self, shards=None, **kwargs):
        defaults = dict(account_id="test-account", source_generation=3,
                        revision="revision-a", read_at="2026-11-07T01:00:00+08:00", names=self.names)
        defaults.update(kwargs)
        return ChatCache.build(self.root / (defaults["revision"] + ".sqlite"), shards or [self.shard], **defaults)

    def seed(self, messages=None, other=False):
        conversations = {"peer": messages or [
            (101, 1, 1, "peer", 1793971200, "第一条周末计划", 0),
            (102, 1, 2, "me", 1794057600, "第二条回复", 0),
            (103, 1, 3, "peer", 1793971201, "又回到前一天", 0)]}
        if other:
            conversations["other"] = [(101, 1, 1, "other", 1793971200, "同server不同会话", 0)]
        make_shard(self.shard, ["peer", "me", "other"], conversations)

    def peer(self, cache):
        return next(row for row in cache.list_conversations() if row["username"] == "peer")["id"]

    def test_message_detail_progress_counts_source_rows_and_keeps_legacy_units(self):
        rows = [(index + 1, 1, index, "peer", None, "合成正文", 0) for index in range(1200)]
        self.seed(rows)
        second = self.root / "message_1.db"
        make_shard(second, ["peer"], {"peer": rows})
        events, legacy = [], []
        clock = iter(index * 0.201 for index in range(100000))
        title = "合成显示名" * 40
        with mock.patch.object(chat_cache.time, "monotonic", side_effect=lambda: next(clock)):
            cache = self.build([self.shard, second], names={"peer": title}, detail_progress=events.append,
                               progress=lambda done, total: legacy.append((done, total)))
        self.assertEqual(legacy, [(1, 1)])
        self.assertEqual(cache.summary()["messages"], 1200)
        self.assertEqual(events[0]["total"], None)
        self.assertEqual((events[-1]["completed"], events[-1]["total"]), (2400, 2400))
        self.assertEqual((events[-1]["items_completed"], events[-1]["items_total"]), (1, 1))
        self.assertTrue(any(0 < row["completed"] < 2400 and row["items_completed"] == 0 for row in events))
        self.assertTrue(any(row["detail"] == "正在整理消息顺序" for row in events), "SQL sorting emits heartbeats")
        self.assertTrue(any(row["detail"] == "正在统计消息数量" for row in events), "SQL counting emits heartbeats")
        self.assertEqual([row["completed"] for row in events], sorted(row["completed"] for row in events))
        for row in events:
            self.assertEqual(row["phase"], "reading")
            self.assertEqual(row["unit"], "messages")
            self.assertLessEqual(len(row["current_item"]), 120)
            self.assertNotIn("合成正文", row["detail"] + row["current_item"])
            self.assertNotIn(str(self.root), json.dumps(row))
            self.assertIn(row["current_item"], ("", title[:120]))

    def test_detail_progress_throttles_events_and_never_exposes_source_usernames(self):
        events = []
        notifier = chat_cache._BuildDetail(events.append)
        clock = [0, 0.01, 0.05, 0.1, 0.19, 0.21, 0.22, 0.43]
        with mock.patch.object(chat_cache.time, "monotonic", side_effect=clock):
            for number in range(len(clock)):
                notifier.completed = number
                notifier.emit()
        self.assertEqual([row["completed"] for row in events], [0, 5, 7])
        self.seed([(1, 1, 1, "peer", None, "合成", 0)])
        events = []
        self.build(names={}, detail_progress=events.append)
        self.assertTrue(all(row["current_item"] in ("", "未命名会话") for row in events))

    def test_detail_progress_can_cancel_single_conversation_and_long_sql_sort(self):
        self.seed([(index + 1, 1, index, "peer", None, "合成消息", 0) for index in range(1800)])
        old = self.build()
        original = old.path.read_bytes()
        for stage in ("正在统计消息数量", "正在整理消息顺序", "message_batch"):
            with self.subTest(stage=stage):
                cancel, events = threading.Event(), []
                clock = iter(index * 0.201 for index in range(100000))

                def stop(row):
                    events.append(row)
                    if row["detail"] == stage or (stage == "message_batch" and row["completed"] >= 256):
                        cancel.set()

                revision = "cancel-" + stage
                with mock.patch.object(chat_cache.time, "monotonic", side_effect=lambda: next(clock)):
                    with self.assertRaises(SnapshotCancelled):
                        self.build(revision=revision, cancel=cancel, detail_progress=stop)
                self.assertTrue(cancel.is_set())
                self.assertFalse((self.root / (revision + ".sqlite")).exists())
                self.assertEqual(old.path.read_bytes(), original)
                self.assertTrue(events)

    def test_duplicate_source_records_are_skipped_before_decoding(self):
        self.seed([(101, 1, 1, "peer", None, "第一份", 0), (0, 1, 2, "peer", None, "本地", 0)])
        second = self.root / "message_1.db"
        make_shard(second, ["peer"], {"peer": [(101, 1, 3, "peer", None, b"\xff", 0)]})
        original_decode = chat_export._decode_message_row
        with mock.patch.object(chat_export, "_decode_message_row", wraps=original_decode) as decode:
            cache = self.build([self.shard, second])
        self.assertEqual(decode.call_count, 2)
        records = list(cache.iter_messages(self.peer(cache)))
        self.assertEqual([row["record"]["content"] for row in records], ["第一份", "本地"])
        self.assertEqual(cache.summary()["decode_errors"], 0)

    def test_stream_preserves_original_records_deduplicates_and_scopes_identity(self):
        self.seed(other=True)
        second = self.root / "message_1.db"
        make_shard(second, ["me", "peer"], {"peer": [
            (101, 1, 1, "peer", 1793971200, "第一条周末计划", 0),
            (0, 1, 4, "me", None, "本地一", 0),
            (0, 1, 4, "peer", None, "本地二", 0),
            (104, (2000 << 32) | 49, 5, "peer", 1794144000,
             "<msg><appmsg><title>一篇文章</title><type>5</type></appmsg></msg>", 0),
            (105, 1, 6, "peer", None, b"\xff\xfe", 0)]})
        expected = [chat_export._message_record(row, self.names)
                    for row in chat_export.load_messages([self.shard, second], "peer")]
        expected = [chat_export.readable_record({**record, "conversation_username": "peer"}) for record in expected]
        with mock.patch.object(chat_export, "load_messages", side_effect=AssertionError("must stream")):
            cache = self.build([self.shard, second])
        identifier = self.peer(cache)
        entries = list(cache.iter_messages(identifier))
        self.assertEqual([entry["record"] for entry in entries], expected)
        self.assertEqual([entry["record_index"] for entry in entries], list(range(len(entries))))
        self.assertEqual(len({entry["message_id"] for entry in entries}), len(entries))
        self.assertEqual(cache.summary()["messages"], 8)
        self.assertEqual(cache.summary()["decode_errors"], 1)
        self.assertEqual(cache.conversation(identifier)["message_count"], 7)
        conversation = cache.conversation(identifier)
        self.assertEqual(conversation["message_count"], 7)
        self.assertEqual(conversation["last_message_id"], entries[-1]["message_id"])
        self.assertEqual(conversation["last_record_index"], entries[-1]["record_index"])
        self.assertEqual(conversation["last_message_preview"], "[不可解析] 内容解码失败")
        self.assertFalse(conversation["summary_truncated"])
        preview = conversation["last_message_preview"]
        self.assertLessEqual(len(preview), MAX_PREVIEW_CHARS)
        self.assertEqual(cache.participant_usernames(identifier), ["me", "peer"])
        self.assertEqual(identifier, "chat:" + hashlib.sha256(b"peer").hexdigest()[:24])
        self.assertEqual(entries[-1]["record"]["raw_content_b64"], base64.b64encode(b"\xff\xfe").decode())
        restored = ChatCache(cache.path)
        self.assertEqual(list(restored.iter_messages(identifier)), entries)

    def test_pagination_anchor_reverse_and_cursor_scope(self):
        self.seed(other=True)
        cache = self.build()
        identifier = self.peer(cache)
        first = cache.messages(identifier, limit=1)
        second = cache.messages(identifier, limit=1, cursor=first["next_cursor"])
        self.assertEqual(second["items"][0]["record_index"], 1)
        previous = cache.messages(identifier, limit=1, cursor=second["previous_cursor"], direction="backward")
        self.assertEqual(previous["items"], first["items"])
        last = cache.messages(identifier, limit=2, direction="backward")
        self.assertEqual([entry["record_index"] for entry in last["items"]], [1, 2])
        anchored = cache.messages(identifier, anchor_id=second["items"][0]["message_id"])
        self.assertEqual(anchored["items"][0]["record_index"], 1)
        other = next(row["id"] for row in cache.list_conversations() if row["username"] == "other")
        for target, params in ((other, {"cursor": first["next_cursor"]}),
                               (identifier, {"cursor": first["next_cursor"], "direction": "backward"}),
                               (identifier, {"cursor": first["next_cursor"][:-4] + "xxxx"})):
            with self.assertRaises(CacheError) as failure:
                cache.messages(target, **params)
            self.assertEqual(failure.exception.code, "invalid_cursor")
        other_version = self.build(revision="revision-b")
        with self.assertRaises(CacheError):
            other_version.messages(identifier, cursor=first["next_cursor"])
        self.assertNotIn(str(self.root), json.dumps(first))

    def test_conversation_count_same_names_empty_cache_and_group_filter(self):
        make_shard(self.shard, ["peer", "me", "other", "group@chatroom"], {
            "peer": [(1, 1, 1, "peer", None, "合成一", 0)],
            "other": [(2, 1, 1, "other", None, "合成二", 0)],
            "group@chatroom": [(3, 1, 1, "me", None, "合成群消息", 0)]})
        cache = self.build()
        self.assertEqual(cache.conversation_count(), 3)
        self.assertEqual(cache.conversation_count(query="备注甲"), 2)
        self.assertEqual(cache.conversation_count(kind="group"), 1)
        page = cache.list_conversations(query="备注甲", offset=1, limit=1)
        self.assertEqual(len(page), 1)
        self.assertEqual(cache.conversation_count(kind="direct"), 2)
        latest = cache.list_conversations()[0]
        self.assertEqual(latest["last_message_preview"], "合成群消息")
        self.assertFalse(latest["summary_truncated"])
        self.assertLessEqual(len(latest["last_message_preview"]), MAX_PREVIEW_CHARS)
        self.assertEqual(page[0]["source_username"], page[0]["username"])
        empty = self.root / "message_empty.db"
        make_shard(empty, ["peer"], {"peer": []})
        empty_cache = self.build([empty], revision="empty")
        preview_row = empty_cache.list_conversations()[0]
        self.assertIsNone(preview_row["last_message_id"])
        self.assertIsNone(preview_row["last_record_index"])
        self.assertEqual(preview_row["last_message_preview"], "")
        self.assertFalse(preview_row["summary_truncated"])
        identifier = self.peer(empty_cache)
        self.assertEqual(empty_cache.summary()["messages"], 0)
        self.assertEqual(empty_cache.messages(identifier)["items"], [])
        self.assertIsNone(empty_cache.messages(identifier)["next_cursor"])
        self.assertEqual(empty_cache.search(identifier, "合成")["total"], 0)

    def test_search_matches_readable_fields_and_keeps_date_sequence(self):
        self.seed([
            (101, 1, 1, "peer", 1793971200, "Weekend 周末", 0),
            (102, 49, 2, "peer", 1794057600,
             "<msg><appmsg><title>周末文章</title><type>5</type><url>https://secret.invalid/private</url></appmsg></msg>", 0),
            (103, 1, 3, "me", 1793971201, "weekend 再见", 0),
            (104, 1, 4, "me", None, b"\xff", 0)])
        cache = self.build()
        identifier = self.peer(cache)
        first = cache.search(identifier, "WEEKEND", limit=1)
        self.assertEqual(first["total"], 2)
        second = cache.search(identifier, "weekend", limit=1, cursor=first["next_cursor"])
        self.assertEqual(second["items"][0]["record_index"], 2)
        with self.assertRaises(CacheError):
            cache.search(identifier, "周末", cursor=first["next_cursor"])
        self.assertEqual(cache.search(identifier, "周末")["total"], 2)
        for query in ("secret.invalid", "raw_content", "104", "/w=="):
            self.assertEqual(cache.search(identifier, query)["total"], 0)
        located = cache.locate(identifier, date="2026-11-06")
        self.assertEqual(located["record_index"], 0)
        self.assertEqual(located["matches"], 2)
        self.assertIsNone(cache.locate(identifier, date="2025-01-01")["message_id"])
        self.assertEqual(cache.locate(identifier, message_id=second["items"][0]["message_id"])["record_index"], 2)

    def test_calendar_dates_use_utc8_month_boundaries_and_report_unknown_times(self):
        timestamp = lambda value: int(dt.datetime.fromisoformat(value).timestamp())
        self.seed([(1, 1, 1, "peer", timestamp("2024-02-28T15:59:59+00:00"), "午夜前", 0),
                   (2, 1, 2, "peer", timestamp("2024-02-28T16:00:00+00:00"), "闰日零点", 0),
                   (3, 1, 3, "peer", timestamp("2024-02-29T15:59:59+00:00"), "闰日结束", 0),
                   (4, 1, 4, "peer", timestamp("2024-02-29T16:00:00+00:00"), "三月零点", 0),
                   (5, 1, 5, "peer", None, "未知时间", 0),
                   (6, 1, 6, "peer", 0, "零时间", 0)], other=True)
        cache = self.build()
        identifier = self.peer(cache)
        before, source_before = cache.path.read_bytes(), self.shard.read_bytes()
        february = cache.dates(identifier, month="2024-02")
        self.assertEqual(february["items"], [{"date": "2024-02-28", "message_count": 1},
                                             {"date": "2024-02-29", "message_count": 2}])
        self.assertEqual((february["first_date"], february["last_date"]), ("2024-02-28", "2024-03-01"))
        self.assertEqual((february["unknown_time_count"], february["message_count"]), (2, 6))
        self.assertEqual(cache.dates(identifier)["month"], "2024-03")
        self.assertEqual(cache.dates(identifier)["items"], [{"date": "2024-03-01", "message_count": 1}])
        self.assertEqual(cache.dates(identifier, month="2024-04")["items"], [])
        self.assertEqual(cache.dates(identifier, month="9999-12")["items"], [])
        selected = cache.messages(identifier, date="2024-02-29")
        self.assertEqual([item["record_index"] for item in selected["items"]], [1, 2])
        self.assertEqual((selected["date"], selected["total"], selected["message_count"]), ("2024-02-29", 2, 6))
        self.assertEqual(february["cache_revision"], "revision-a")
        self.assertEqual(february["conversation_id"], identifier)
        self.assertEqual(cache.path.read_bytes(), before)
        self.assertEqual(self.shard.read_bytes(), source_before)

    def test_calendar_without_known_dates_uses_current_utc8_month_and_empty_days(self):
        self.seed([(1, 1, 1, "peer", None, "无日期", 0)])
        cache = self.build()
        with mock.patch.object(chat_cache.dt, "datetime", wraps=dt.datetime) as clock:
            clock.now.return_value = dt.datetime(2026, 12, 1, 0, 0, tzinfo=chat_cache.TIMEZONE)
            days = cache.dates(self.peer(cache))
            clock.now.assert_called_once_with(chat_cache.TIMEZONE)
        self.assertEqual(days["month"], "2026-12")
        self.assertEqual(days["items"], [])
        self.assertIsNone(days["first_date"])
        self.assertIsNone(days["last_date"])
        self.assertEqual((days["unknown_time_count"], days["message_count"]), (1, 1))
        empty = self.root / "message_empty.db"
        make_shard(empty, ["peer"], {"peer": []})
        empty_cache = self.build([empty], revision="no-messages")
        self.assertEqual(empty_cache.dates(self.peer(empty_cache), month="2024-02")["unknown_time_count"], 0)

    def test_filtered_calendar_pagination_crosses_gaps_in_both_directions_without_empty_pages(self):
        first_day, second_day = "2026-11-06", "2026-11-07"
        self.seed([(index + 1, 1, index, "peer", (1793971200, 1794057600, None)[index % 3],
                    "match " + str(index), 0) for index in range(903)])
        cache = self.build()
        identifier = self.peer(cache)
        for date, residue in ((first_day, 0), (second_day, 1)):
            expected = list(range(residue, 903, 3))
            with self.subTest(date=date):
                forward, cursor = [], None
                while True:
                    page = cache.messages(identifier, date=date, limit=200, cursor=cursor)
                    self.assertTrue(page["items"])
                    self.assertEqual((page["total"], page["message_count"]), (301, 903))
                    self.assertEqual(page["date"], date)
                    self.assertLessEqual(len(json.dumps(page, ensure_ascii=False).encode()), MAX_PAGE_BYTES)
                    if not forward:
                        self.assertIsNone(page["previous_cursor"])
                    forward.extend(row["record_index"] for row in page["items"])
                    cursor = page["next_cursor"]
                    if cursor is None:
                        break
                self.assertEqual(forward, expected)
                backward, cursor = [], None
                while True:
                    page = cache.messages(identifier, date=date, limit=200, cursor=cursor, direction="backward")
                    self.assertTrue(page["items"])
                    if not backward:
                        self.assertIsNone(page["next_cursor"])
                    backward = [row["record_index"] for row in page["items"]] + backward
                    cursor = page["previous_cursor"]
                    if cursor is None:
                        break
                self.assertEqual(backward, expected)
                first = cache.messages(identifier, date=date, limit=1)
                second = cache.messages(identifier, date=date, limit=1, cursor=first["next_cursor"])
                previous = cache.messages(identifier, date=date, limit=1, cursor=second["previous_cursor"], direction="backward")
                self.assertEqual(first["items"], previous["items"])
                anchor = cache.messages(identifier, date=date, anchor_id=second["items"][0]["message_id"], limit=1)
                self.assertEqual(anchor["items"], second["items"])
        missing = cache.messages(identifier, date="2026-11-08", direction="backward")
        self.assertEqual(missing["items"], [])
        self.assertEqual(missing["total"], 0)
        self.assertIsNone(missing["next_cursor"])
        self.assertIsNone(missing["previous_cursor"])

    def test_date_cursors_bind_day_query_conversation_and_cache_and_anchor_rejects_other_days(self):
        self.seed(other=True)
        cache = self.build()
        identifier = self.peer(cache)
        other = next(row["id"] for row in cache.list_conversations() if row["username"] == "other")
        dated = cache.messages(identifier, date="2026-11-06", limit=1)
        whole = cache.messages(identifier, limit=1)
        for day, token in ((None, dated["next_cursor"]), ("2026-11-07", dated["next_cursor"]),
                           ("2026-11-06", whole["next_cursor"])):
            with self.subTest(day=day), self.assertRaises(CacheError) as failure:
                cache.messages(identifier, date=day, cursor=token)
            self.assertEqual(failure.exception.code, "invalid_cursor")
        anchor = cache.messages(identifier, date="2026-11-07")["items"][0]["message_id"]
        with self.assertRaises(CacheError) as failure:
            cache.messages(identifier, date="2026-11-06", anchor_id=anchor)
        self.assertEqual(failure.exception.code, "message_not_found")
        search = cache.search(identifier, "条", date="2026-11-06", limit=1)
        self.assertIsNone(search["next_cursor"])
        self.assertEqual((search["total"], search["message_count"], search["date"]), (1, 3, "2026-11-06"))
        self.assertIsNone(cache.messages(identifier)["date"])
        self.assertIsNone(cache.search(identifier, "条")["date"])
        newer = self.build(revision="new-date-cache")
        for target in (other, identifier):
            with self.assertRaises(CacheError) as failure:
                (cache if target == other else newer).messages(target, date="2026-11-06", cursor=dated["next_cursor"])
            self.assertEqual(failure.exception.code, "invalid_cursor")
        payload = json.loads(base64.urlsafe_b64decode(dated["next_cursor"] + "=" * (-len(dated["next_cursor"]) % 4))[:-32])
        self.assertEqual(payload["date"], "2026-11-06")

    def test_date_search_pages_only_same_day_and_cursors_cannot_switch_filter(self):
        self.seed([(index + 1, 1, index, "peer", (1793971200, 1794057600, None)[index % 3],
                    "Search 日历匹配" if index % 2 == 0 else "别的内容", 0) for index in range(603)])
        cache = self.build()
        identifier = self.peer(cache)
        expected = list(range(0, 603, 6))
        matched, cursor = [], None
        while True:
            page = cache.search(identifier, "SEARCH", date="2026-11-06", limit=5, cursor=cursor)
            self.assertEqual(page["total"], len(expected))
            self.assertEqual(page["message_count"], 603)
            self.assertEqual(page["date"], "2026-11-06")
            self.assertTrue(page["items"])
            matched.extend(row["record_index"] for row in page["items"])
            cursor = page["next_cursor"]
            if cursor is None:
                break
        self.assertEqual(matched, expected)
        cursor = cache.search(identifier, "search", date="2026-11-06", limit=1)["next_cursor"]
        for query, day in (("search", None), ("search", "2026-11-07"), ("别的", "2026-11-06")):
            with self.subTest(query=query, day=day), self.assertRaises(CacheError) as failure:
                cache.search(identifier, query, date=day, cursor=cursor)
            self.assertEqual(failure.exception.code, "invalid_cursor")
        unfiltered = cache.search(identifier, "search", limit=1)["next_cursor"]
        with self.assertRaises(CacheError):
            cache.search(identifier, "search", date="2026-11-06", cursor=unfiltered)

    def test_calendar_strict_validation_never_changes_cache_or_source(self):
        self.seed()
        cache = self.build()
        identifier = self.peer(cache)
        before, source_before = cache.path.read_bytes(), self.shard.read_bytes()
        invalid_dates = [True, 20261106, "", "2026-2-01", "2026-02-29", "2024-02-30", "2026-11-31",
                         "0000-01-01", "2026-13-01", "2026-11-06T00:00:00", "２０２６-１１-０６", " 2026-11-06"]
        for date in invalid_dates:
            for call in (lambda: cache.messages(identifier, date=date),
                         lambda: cache.search(identifier, "条", date=date),
                         lambda: cache.locate(identifier, date=date)):
                with self.subTest(date=date), self.assertRaises(CacheError) as failure:
                    call()
                self.assertEqual(failure.exception.code, "invalid_params")
        for month in (True, 202611, "", "2026-1", "2026-00", "2026-13", "0000-01", "2026-11-06", "２０２６-１１"):
            with self.subTest(month=month), self.assertRaises(CacheError) as failure:
                cache.dates(identifier, month=month)
            self.assertEqual(failure.exception.code, "invalid_params")
        with self.assertRaises(CacheError) as failure:
            cache.dates("missing-conversation", month="2026-11")
        self.assertEqual(failure.exception.code, "conversation_not_found")
        self.assertEqual(cache.path.read_bytes(), before)
        self.assertEqual(self.shard.read_bytes(), source_before)

    def test_legacy_group_cache_rederives_prefixed_text_for_dates_search_and_exports_without_writes(self):
        sender = "wxid_calendar_member"
        group = "calendar@chatroom"
        raw = sender + ":\n日历正文 A < B & C\n🙂"
        make_shard(self.shard, [sender, group], {group: [(1, 1, 1, sender, 1793971200, raw, 0)]})
        cache = self.build()
        identifier = cache.list_conversations()[0]["id"]
        fresh = list(cache.iter_messages(identifier))[0]
        self.assertEqual(fresh["record"]["content"], raw)
        self.assertEqual(fresh["record"]["content_text"], "日历正文 A < B & C\n🙂")
        self.assertEqual(cache.metadata["content_derivation_version"], CONTENT_DERIVATION_VERSION)
        with closing(sqlite3.connect(cache.path)) as connection:
            old_metadata = {key: value for key, value in cache.metadata.items() if key != "content_derivation_version"}
            polluted = {**fresh["record"], "content_text": raw, "summary": raw, "content_fields": {}}
            polluted.pop("conversation_username", None)
            connection.execute("UPDATE metadata SET value=? WHERE name='cache'", (json.dumps(old_metadata),))
            connection.execute("UPDATE messages SET record=?,search_text=?", (json.dumps(polluted), raw.casefold()))
            connection.commit()
        original = cache.path.read_bytes()
        legacy = ChatCache(cache.path)
        self.assertEqual(legacy.metadata["content_schema_version"], 1)
        for entry in (legacy.messages(identifier, date="2026-11-06")["items"][0],
                      legacy.record(identifier, fresh["message_id"]),
                      next(legacy.iter_messages(identifier)),
                      legacy.search(identifier, "日历正文", date="2026-11-06")["items"][0]):
            self.assertEqual(entry["message_id"], fresh["message_id"])
            self.assertEqual(entry["record_index"], fresh["record_index"])
            self.assertEqual(entry["record"]["content"], raw)
            self.assertEqual(entry["record"]["content_text"], "日历正文 A < B & C\n🙂")
        self.assertEqual(legacy.search(identifier, sender, date="2026-11-06")["total"], 0)
        self.assertEqual(legacy.search(identifier, sender)["total"], 0)
        self.assertEqual(legacy.conversation(identifier)["last_message_preview"], "日历正文 A < B & C\n🙂")
        self.assertEqual(legacy.list_conversations()[0]["last_message_preview"], "日历正文 A < B & C\n🙂")
        self.assertEqual(legacy.dates(identifier)["items"], [{"date": "2026-11-06", "message_count": 1}])
        self.assertEqual(cache.path.read_bytes(), original)

    def test_v2_voip_cache_rederives_single_and_group_records_search_and_previews_without_writes(self):
        bubble = ('<voipmsg type="VoIPBubbleMsg"><VoIPBubbleMsg><msg>通话时长 00:08</msg>'
                  '<roomid>900000001</roomid><identity>private-identity</identity><duration>0</duration>'
                  '</VoIPBubbleMsg></voipmsg>')
        declined = '<voip><msg>对方已拒绝</msg><roomkey>private-key</roomkey></voip>'
        authored = '<voip><msg>用户手写 XML</msg></voip>'
        group_raw = 'groupmate:\r\n' + bubble
        make_shard(self.shard, ['peer', 'groupmate', 'group@chatroom'], {
            'peer': [(101, 1, 1, 'peer', 1793971200, authored, 0),
                     (102, 64, 2, 'peer', 1793971201, declined, 0),
                     (103, 50, 3, 'peer', 1793971202, bubble, 0)],
            'group@chatroom': [(201, 64, 1, 'groupmate', 1793971200, group_raw, 0)]})
        source_before = self.shard.read_bytes()
        built = self.build()
        original_entries = {row['id']: list(built.iter_messages(row['id'])) for row in built.list_conversations()}
        with closing(sqlite3.connect(built.path)) as connection:
            metadata = {**built.metadata, 'content_derivation_version': 2}
            connection.execute("UPDATE metadata SET value=? WHERE name='cache'", (json.dumps(metadata),))
            for entries in original_entries.values():
                for entry in entries:
                    record = dict(entry['record'])
                    if record['base_type'] in (50, 64):
                        record.update(content_text=record['content'], content_format='text',
                                      content_parse_status='unsupported', summary=record['content'],
                                      kind='未知类型 ' + str(record['base_type']),
                                      content_fields=({'group_sender_protocol_prefix': 'groupmate'}
                                                      if record.get('conversation_username', '').endswith('@chatroom') else {}))
                        record.pop('conversation_username', None)
                    connection.execute('UPDATE messages SET record=?,search_text=? WHERE message_id=?',
                                       (json.dumps(record, ensure_ascii=False), record['content'].casefold(), entry['message_id']))
            connection.commit()
        before = built.path.read_bytes()
        legacy = ChatCache(built.path)
        self.assertEqual(legacy.metadata['content_derivation_version'], 2)
        for conversation in legacy.list_conversations():
            identifier = conversation['id']
            expected = ([authored, '对方已拒绝', '通话时长 00:08'] if conversation['username'] == 'peer'
                        else ['通话时长 00:08'])
            for entries in (list(legacy.iter_messages(identifier)), legacy.messages(identifier)['items'],
                            legacy.messages(identifier, date='2026-11-06')['items']):
                self.assertEqual([entry['record']['content_text'] for entry in entries], expected)
                for old, entry in zip(original_entries[identifier], entries):
                    self.assertEqual(entry['message_id'], old['message_id'])
                    self.assertEqual(entry['record_index'], old['record_index'])
                    for field in ('content', 'server_id', 'sort_seq', 'local_type', 'base_type', 'sender_username'):
                        self.assertEqual(entry['record'][field], old['record'][field])
                    full = legacy.record(identifier, entry['message_id'])
                    self.assertEqual(full['record']['content_text'], entry['record']['content_text'])
                    self.assertEqual(legacy.record_chunk(identifier, entry['message_id'], field='content_text')['text'],
                                     entry['record']['content_text'])
                    self.assertEqual(legacy.record_chunk(identifier, entry['message_id'], field='content')['text'],
                                     old['record']['content'])
                    if entry['record']['base_type'] in (50, 64):
                        self.assertEqual(entry['record']['kind'], '通话')
                        self.assertEqual(entry['record']['summary'], entry['record']['content_text'])
                        self.assertEqual(entry['record']['content_fields']['kind'], 'call')
            self.assertEqual(conversation['last_message_preview'], '通话时长 00:08')
            self.assertEqual(legacy.conversation(identifier)['last_message_preview'], '通话时长 00:08')
            self.assertEqual(legacy.search(identifier, '通话时长')['total'], 1)
            self.assertEqual(legacy.search(identifier, '通话时长', date='2026-11-06')['total'], 1)
            for query in ('900000001', 'private-identity', 'private-key', 'roomid', 'identity', '<voipmsg', 'groupmate'):
                with self.subTest(conversation=conversation['username'], query=query):
                    self.assertEqual(legacy.search(identifier, query)['total'], 0)
            if conversation['username'] == 'peer':
                self.assertEqual(legacy.search(identifier, '用户手写 XML')['total'], 1)
                self.assertEqual(legacy.search(identifier, 'voip')['total'], 1, 'Authored XML remains searchable')
            else:
                self.assertEqual(legacy.record(identifier, original_entries[identifier][0]['message_id'])['record']
                                 ['content_fields']['group_sender_protocol_prefix'], 'groupmate')
        self.assertEqual(built.path.read_bytes(), before)
        self.assertEqual(self.shard.read_bytes(), source_before)

    def test_new_v3_call_cache_uses_derived_search_index_without_reparsing_readable_records(self):
        bubble = ('<voipmsg type="VoIPBubbleMsg"><VoIPBubbleMsg><msg>通话时长 00:08</msg>'
                  '<roomid>900000001</roomid></VoIPBubbleMsg></voipmsg>')
        self.seed([(101, 1, 1, 'peer', 1793971200, '普通合成正文', 0),
                   (102, 50, 2, 'peer', 1793971201, bubble, 0)])
        cache = self.build()
        identifier = self.peer(cache)
        self.assertEqual(cache.metadata['content_schema_version'], 1)
        self.assertEqual(cache.metadata['content_derivation_version'], CONTENT_DERIVATION_VERSION)
        before = cache.path.read_bytes()
        with closing(sqlite3.connect(cache.path)) as connection:
            indexed = [row[0] for row in connection.execute('SELECT search_text FROM messages ORDER BY record_index')]
        self.assertEqual(indexed, ['普通合成正文', '通话时长 00:08'])
        with mock.patch.object(chat_cache, '_readable', side_effect=AssertionError('Current search must use its index')), \
             mock.patch.object(chat_export, 'parse_message_content', side_effect=AssertionError('Current readable records must be reused')):
            self.assertEqual(cache.search(identifier, '通话时长')['total'], 1)
            self.assertEqual(cache.search(identifier, '普通')['total'], 1)
            self.assertEqual(cache.search(identifier, '900000001')['total'], 0)
            self.assertEqual(cache.conversation(identifier)['last_message_preview'], '通话时长 00:08')
        self.assertEqual(cache.path.read_bytes(), before)

    def test_large_messages_are_bounded_but_full_records_remain(self):
        text = "很长的合成正文" * 16000
        self.seed([(index + 1, 1, index, "peer", None, text, 0) for index in range(40)])
        cache = self.build()
        identifier = self.peer(cache)
        page = cache.messages(identifier, limit=200)
        self.assertLessEqual(len(json.dumps(page, ensure_ascii=False).encode()), MAX_PAGE_BYTES)
        self.assertTrue(page["next_cursor"])
        self.assertTrue(page["items"][0]["content_truncated"])
        message_id = page["items"][0]["message_id"]
        self.assertEqual(cache.record(identifier, message_id)["record"]["content"], text)
        chunks, offset = [], 0
        while True:
            chunk = cache.record_chunk(identifier, message_id, offset=offset)
            self.assertLessEqual(len(chunk["text"]), 8192)
            chunks.append(chunk["text"])
            if chunk["next_offset"] is None:
                break
            self.assertGreater(chunk["next_offset"], offset)
            offset = chunk["next_offset"]
        self.assertEqual("".join(chunks), text)
        first_char = cache.record_chunk(identifier, message_id, limit=1)
        self.assertEqual(first_char["text"], text[0])
        self.assertEqual(first_char["next_offset"], 1)
        search = cache.search(identifier, "合成", limit=200)
        self.assertLessEqual(len(json.dumps(search, ensure_ascii=False).encode()), MAX_PAGE_BYTES)
        self.assertEqual(search["total"], 40)
        self.assertTrue(search["next_cursor"])

    def test_protocol_metadata_is_excluded_from_bodies_search_and_previews(self):
        notice = ('<sysmsg type="revokemsg"><revokemsg><newmsgid>protocol-secret-id</newmsgid>'
                  '<replacemsg>小林撤回了一条消息</replacemsg></revokemsg></sysmsg>')
        ordinary = 'A < B & C\n周末回复\n<msgsource><atuserlist>protocol-secret-peer</atuserlist></msgsource>'
        link = ('<msg><appmsg><type>5</type><title>周末文章</title><des>图书馆新书介绍</des>'
                '<url>https://secret.invalid/</url><aeskey>protocol-secret-key</aeskey></appmsg></msg>')
        self.seed([(101, 1, 1, "peer", None, ordinary, 0),
                   (102, 49, 2, "me", None, link, 0),
                   (103, 10002, 3, "peer", None, notice, 0)])
        source_before = self.shard.read_bytes()
        cache = self.build()
        identifier = self.peer(cache)
        cache_before = cache.path.read_bytes()
        page = cache.messages(identifier)
        records = [entry["record"] for entry in page["items"]]
        self.assertEqual([row["content"] for row in records], [ordinary, link, notice])
        self.assertEqual([row["content_text"] for row in records],
                         ['A < B & C\n周末回复', '周末文章\n图书馆新书介绍', '小林撤回了一条消息'])
        self.assertEqual(cache.conversation(identifier)["last_message_preview"], "小林撤回了一条消息")
        self.assertEqual(cache.list_conversations()[0]["last_message_preview"], "小林撤回了一条消息")
        self.assertEqual(cache.search(identifier, "周末")["total"], 2)
        self.assertEqual(cache.search(identifier, "图书馆")["total"], 1)
        self.assertEqual(cache.search(identifier, "撤回")["total"], 1)
        for query in ("protocol-secret", "newmsgid", "atuserlist", "aeskey", "secret.invalid", "revokemsg"):
            with self.subTest(query=query):
                self.assertEqual(cache.search(identifier, query)["total"], 0)
        last = page["items"][-1]
        self.assertEqual(cache.record_chunk(identifier, last["message_id"], field="content_text")["text"],
                         "小林撤回了一条消息")
        self.assertEqual(cache.record_chunk(identifier, last["message_id"], field="content")["text"], notice)
        self.assertEqual(cache.path.read_bytes(), cache_before)
        self.assertEqual(self.shard.read_bytes(), source_before)

    def test_legacy_cache_uses_readable_derivation_without_rewriting_data(self):
        notice = ('<sysmsg type="revokemsg"><revokemsg><newmsgid>protocol-secret-id</newmsgid>'
                  '<replacemsg>旧缓存撤回通知</replacemsg></revokemsg></sysmsg>')
        self.seed([(101, 10002, 1, "peer", None, notice, 0)])
        built = self.build()
        identifier = self.peer(built)
        original_entry = next(built.iter_messages(identifier))
        with closing(sqlite3.connect(built.path)) as connection:
            metadata = dict(built.metadata)
            del metadata["content_schema_version"]
            connection.execute("UPDATE metadata SET value=? WHERE name='cache'", (json.dumps(metadata),))
            legacy = dict(original_entry["record"])
            for field in ("content_text", "content_format", "content_parse_status", "content_fields"):
                del legacy[field]
            legacy["summary"] = notice
            connection.execute("UPDATE messages SET record=?,search_text=?", (json.dumps(legacy), notice.casefold()))
            connection.commit()
        before = built.path.read_bytes()
        restored = ChatCache(built.path)
        entry = restored.messages(identifier)["items"][0]
        self.assertEqual(entry["message_id"], original_entry["message_id"])
        self.assertEqual(entry["record"]["content"], notice)
        self.assertEqual(entry["record"]["content_text"], "旧缓存撤回通知")
        self.assertEqual(restored.conversation(identifier)["last_message_preview"], "旧缓存撤回通知")
        self.assertEqual(restored.search(identifier, "撤回")["total"], 1)
        self.assertEqual(restored.search(identifier, "protocol-secret")["total"], 0)
        self.assertEqual(restored.record_chunk(identifier, entry["message_id"], field="content_text")["text"],
                         "旧缓存撤回通知")
        self.assertEqual(built.path.read_bytes(), before)

    def test_nested_protocol_fields_are_bounded_and_complete_text_can_expand(self):
        quoted = '完整引用 A < B & C\n🙂' * 10000
        source = ('<msg><appmsg><type>57</type><title>简短回复</title><refermsg><type>1</type>'
                  '<displayname>小林</displayname><content><![CDATA[' + quoted + ']]></content>'
                  '</refermsg></appmsg></msg>')
        raw_only = '<sysmsg><technical>' + 'protocol-secret' * 20000 + '</technical><content>简短通知</content></sysmsg>'
        self.seed([(101, 49, 1, "peer", None, source, 0),
                   (102, 10000, 2, "peer", None, raw_only, 0)])
        cache = self.build()
        identifier = self.peer(cache)
        page = cache.messages(identifier)
        first, second = page["items"]
        self.assertLessEqual(len(json.dumps(page, ensure_ascii=False).encode("utf-8")), MAX_PAGE_BYTES)
        self.assertTrue(first["content_truncated"])
        self.assertIn("content_text", first["truncated_fields"])
        self.assertIn("content_fields", first["truncated_fields"])
        self.assertLessEqual(len(json.dumps(first["record"]["content_fields"], ensure_ascii=False,
                                            separators=(",", ":")).encode("utf-8")), MAX_FIELD_BYTES)
        complete = cache.record(identifier, first["message_id"])["record"]
        self.assertEqual(complete["content"], source)
        self.assertEqual(complete["content_fields"]["quote"]["content"], quoted)
        self.assertEqual(complete["content_text"], '简短回复\n引用 小林：' + quoted)
        chunks, offset = [], 0
        while True:
            chunk = cache.record_chunk(identifier, first["message_id"], field="content_text", offset=offset)
            chunks.append(chunk["text"])
            if chunk["next_offset"] is None:
                break
            offset = chunk["next_offset"]
        self.assertEqual(''.join(chunks), complete["content_text"])
        self.assertFalse(second["content_truncated"], "Raw XML truncation must not offer readable-text expansion")
        self.assertIn("content", second["truncated_fields"])
        self.assertEqual(second["record"]["content_text"], "简短通知")
        self.assertEqual(cache.search(identifier, "protocol-secret")["total"], 0)

    def test_enriched_page_stays_within_root_budget(self):
        text = "很长的合成正文" * 140
        self.seed([(index + 1, 1, index, "peer", None, text, 0) for index in range(40)])
        cache = self.build()
        identifier = self.peer(cache)
        root_pages = []
        cursor = None
        sizes = []
        while True:
            page = cache.messages(identifier, limit=50, cursor=cursor)
            for entry in page["items"]:
                entry["sender_display_name"] = "备注甲" * 512
                entry["avatar"] = {"status": "available", "data_uri": "data:image/png;base64," + "A" * 2048}
                entry["direction"] = "incoming"
            payload = json.dumps(page, ensure_ascii=False).encode("utf-8")
            sizes.append(len(payload))
            self.assertLessEqual(len(payload), MAX_PAGE_BYTES + ENRICHMENT_BUDGET)
            root_pages.append(payload)
            cursor = page["next_cursor"]
            if cursor is None:
                break
        self.assertLessEqual(len(root_pages), 40)
        self.assertLessEqual(max(sizes), MAX_PAGE_BYTES + ENRICHMENT_BUDGET)

    def test_null_sequence_and_ties_keep_deterministic_local_order(self):
        self.seed([(0, 1, None, "peer", None, "空序号", 0),
                   (0, 1, 1, "peer", None, "本地一", 0),
                   (0, 1, 1, "peer", None, "本地二", 0)])
        cache = self.build()
        records = list(cache.iter_messages(self.peer(cache)))
        self.assertEqual([entry["record"]["content"] for entry in records], ["空序号", "本地一", "本地二"])
        self.assertEqual(records[0]["record"]["sort_seq"], "")
        self.assertTrue(all(entry["record"]["time"] is None for entry in records))
        newer = self.build(revision="revision-b")
        self.assertEqual([entry["message_id"] for entry in newer.iter_messages(self.peer(newer))],
                         [entry["message_id"] for entry in records])

    def test_local_message_identity_survives_shard_list_reordering(self):
        self.seed([(0, 1, 1, "peer", None, "第零片", 0)])
        second = self.root / "message_1-refreshed.sqlite"
        make_shard(second, ["peer"], {"peer": [(0, 1, 2, "peer", None, "第一片", 0)]})
        before = self.build([self.shard, second])
        after = self.build([second, self.shard], revision="reordered")
        self.assertEqual(list(before.iter_messages(self.peer(before))), list(after.iter_messages(self.peer(after))))

    def test_unmapped_message_table_fails_instead_of_silently_losing_records(self):
        self.seed()
        with closing(sqlite3.connect(self.shard)) as connection:
            connection.execute("DELETE FROM Name2Id WHERE user_name='peer'")
            connection.commit()
        with self.assertRaises(CacheError) as failure:
            self.build()
        self.assertEqual(failure.exception.code, "source_incomplete")
        self.assertFalse((self.root / "revision-a.sqlite").exists())

    def test_cancel_failure_and_existing_file_never_replace_old_cache(self):
        self.seed()
        cache = self.build()
        original = cache.path.read_bytes()
        with self.assertRaises(CacheError) as failure:
            self.build()
        self.assertEqual(failure.exception.code, "cache_exists")
        self.assertEqual(cache.path.read_bytes(), original)
        cancel = threading.Event()
        def stop(done, total):
            cancel.set()
        with self.assertRaises(SnapshotCancelled):
            self.build(revision="cancelled", cancel=cancel, progress=stop)
        self.assertFalse((self.root / "cancelled.sqlite").exists())
        malformed = self.root / "malformed.sqlite"
        malformed.write_bytes(b"not sqlite private content")
        with self.assertRaises(CacheError) as failure:
            self.build([malformed], revision="failed")
        self.assertEqual(failure.exception.code, "source_unreadable")
        self.assertNotIn("private", str(failure.exception))
        self.assertFalse((self.root / "failed.sqlite").exists())
        self.assertEqual(cache.path.read_bytes(), original)
        self.assertEqual(cache.summary()["messages"], 3)

    def test_queries_reject_invalid_parameters_and_do_not_change_cache(self):
        self.seed()
        cache = self.build()
        identifier = self.peer(cache)
        original = cache.path.read_bytes()
        operations = [lambda: cache.messages(identifier, limit=True),
                      lambda: cache.messages(identifier, limit=201),
                      lambda: cache.search(identifier, "  "),
                      lambda: cache.search(identifier, "a" * 257),
                      lambda: cache.locate(identifier, date="2026-02-30"),
                      lambda: cache.record_chunk(identifier, "unknown", field="server_id"),
                      lambda: cache.list_conversations(kind="contacts"),
                      lambda: cache.list_conversations(offset=-1),
                      lambda: cache.conversation("missing")]
        for operation in operations:
            with self.assertRaises(CacheError):
                operation()
        self.assertEqual(cache.path.read_bytes(), original)
        cache.path.rename(self.root / "closed-handles.sqlite")


if __name__ == "__main__":
    unittest.main()
