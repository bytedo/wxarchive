"""Global catalog ordering is stable across windows and lazy indexing."""
from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))
sys.path.insert(0, str(APP / "backend"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from chat_cache import CacheError, ChatCache
from test_chat_export import make_shard


class ChatCatalogOrderTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="chat-catalog-order-synthetic-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def build(self, shards, names, *, lazy=False, revision="order"):
        return ChatCache.build(self.root / (revision + ".sqlite"), shards,
                               account_id="synthetic-order", source_generation=7,
                               revision=revision, read_at="2026-11-09T08:00:00+08:00",
                               names=names, lazy=lazy)

    def test_sort_applies_to_whole_catalog_before_multiple_bounded_pages(self):
        users = [f"peer-{index:03d}" for index in range(211)]
        names = {user: f"合成{210 - index:03d}" for index, user in enumerate(users)}
        rows = {user: [(index * 10 + offset + 1, 1, offset, user,
                        1794009600 + index, "合成内容", 0)
                       for offset in range(index % 5 + 1)]
                for index, user in enumerate(users)}
        source = self.root / "message_0.db"
        make_shard(source, users, rows)
        cache = self.build([source], names)
        expected = {
            "recent": list(reversed(users)),
            "name": list(reversed(users)),
            "count": sorted(users, key=lambda user: (
                -(users.index(user) % 5 + 1), -users.index(user))),
        }
        for order, wanted in expected.items():
            with self.subTest(order=order):
                paged = [row["username"] for offset in range(0, 211, 37)
                         for row in cache.list_conversations(order=order, offset=offset, limit=37)]
                self.assertEqual(paged, wanted)
                self.assertEqual(len(set(paged)), 211)
        self.assertEqual(cache.list_conversations(query="合成00", order="name", limit=100)[0]["title"],
                         "合成000")

    def test_name_order_is_case_insensitive_and_deterministic_for_common_chinese(self):
        names = {"z": "许清", "y": "松风", "x": "林然", "w": "阿青",
                 "b": "Bravo", "a": "alpha"}
        source = self.root / "message_0.db"
        make_shard(source, list(names), {user: [(index + 1, 1, 1, user,
                                               1794009600 + index, "合成", 0)]
                                        for index, user in enumerate(names)})
        cache = self.build([source], names)
        self.assertEqual([row["title"] for row in cache.list_conversations(order="name")],
                         ["alpha", "Bravo", "阿青", "林然", "松风", "许清"])
        self.assertEqual([row["username"] for row in cache.list_conversations(order="name", offset=2, limit=2)],
                         ["w", "x"])

    def test_lazy_count_and_recent_order_do_not_move_rows_after_deduplication(self):
        source, second = self.root / "message_0.db", self.root / "message_1.db"
        names = {"peer": "合成甲", "other": "合成乙", "group@chatroom": "合成群"}
        make_shard(source, list(names), {
            "peer": [(11, 1, 1, "peer", 1794009600, "最早原始内容", 0)],
            "other": [(21 + index, 1, index, "other", 1794009700 + index, "合成乙", 0)
                      for index in range(3)],
            "group@chatroom": [(31, 1, 1, "peer", 1794009800, "合成群", 0)]})
        make_shard(second, ["peer"], {"peer": [
            (11, 1, 2 + index, "peer", 1794019600 + index, "迁移重复", 0)
            for index in range(3)]})
        cache = self.build([source, second], names, lazy=True)
        before = {order: [row["id"] for row in cache.list_conversations(order=order)]
                  for order in ("count", "recent", "name")}
        peer = next(row for row in cache.list_conversations() if row["username"] == "peer")
        self.assertEqual((peer["message_count"], peer["catalog_order_count"]), (4, 4))
        cache.ensure_conversation(peer["id"])
        self.assertEqual(cache.conversation(peer["id"])["message_count"], 1)
        for order, expected in before.items():
            with self.subTest(order=order):
                paged = [row["id"] for offset in range(3)
                         for row in cache.list_conversations(order=order, offset=offset, limit=1)]
                self.assertEqual(paged, expected)
        self.assertEqual(cache.conversation(peer["id"])["catalog_order_count"], 4)

    def test_legacy_schema_and_omitted_order_keep_recent_default(self):
        source = self.root / "message_0.db"
        make_shard(source, ["a", "b"], {
            "a": [(11, 1, 1, "a", 1794009600, "合成甲", 0)],
            "b": [(21, 1, 1, "b", 1794009800, "合成乙", 0),
                  (22, 1, 2, "b", 1794009900, "合成乙二", 0)]})
        cache = self.build([source], {"a": "甲", "b": "乙"})
        expected = [row["id"] for row in cache.list_conversations()]
        with closing(sqlite3.connect(cache.path)) as connection:
            connection.executescript("""
                ALTER TABLE conversations DROP COLUMN catalog_order_time;
                ALTER TABLE conversations DROP COLUMN catalog_order_count;
            """)
            connection.commit()
        restored = ChatCache(cache.path)
        self.assertEqual([row["id"] for row in restored.list_conversations()], expected)
        self.assertEqual([row["id"] for row in restored.list_conversations(order="recent")], expected)
        self.assertEqual([row["username"] for row in restored.list_conversations(order="count")], ["b", "a"])

    def test_invalid_sort_cannot_change_cache_or_be_interpolated_into_sql(self):
        source = self.root / "message_0.db"
        make_shard(source, ["peer"], {"peer": [(11, 1, 1, "peer", None, "合成", 0)]})
        cache = self.build([source], {"peer": "合成甲"})
        before = cache.path.read_bytes()
        for order in (None, "invalid", "name; DROP TABLE conversations", [], 1):
            with self.subTest(order=order), self.assertRaises(CacheError) as failure:
                cache.list_conversations(order=order)
            self.assertEqual(failure.exception.code, "invalid_params")
        self.assertEqual(cache.path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
