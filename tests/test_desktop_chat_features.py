"""Standalone chat feature contracts against synthetic SQLite source data."""
from __future__ import annotations

import csv
import datetime as dt
import hashlib
import json
from pathlib import Path
import sys
import unittest

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))
sys.path.insert(0, str(APP / "backend"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import desktop_backend as desktop
from chat_cache import CacheError
import test_desktop_chat as support
from test_chat_export import make_shard


FORMATS = {"html": "index.html", "json": "messages.json", "jsonl": "messages.jsonl",
           "txt": "messages.txt", "csv": "messages.csv", "markdown": "messages.md"}
LOCAL = dt.timezone(dt.timedelta(hours=8))


def timestamp(value):
    return int(dt.datetime.fromisoformat(value).timestamp())


class DesktopChatFeatureTests(unittest.TestCase):
    # Reuse the real source setup and job lifecycle without inheriting the
    # original test class or exposing an imported TestCase to discovery.
    setUp = support.DesktopChatTests.setUp
    finish = support.DesktopChatTests.finish
    prepare = support.DesktopChatTests.prepare
    rpc = support.DesktopChatTests.rpc

    def make_account(self, path):
        account = support.DesktopChatTests.make_account(self, path)
        make_shard(account / "db_storage/message/message_1.db", ["peer", "me", "group@chatroom"], {
            "peer": [
                (101, 1, 10, "peer", timestamp("2026-11-25T23:59:59+08:00"), "范围开始前一秒", 0),
                (102, 1, 11, "peer", timestamp("2026-11-26T00:00:00+08:00"), "范围开始整秒", 0),
                (103, 1, 12, "peer", timestamp("2026-11-26T12:00:00+08:00"), '=SUM(1,2)\n保留引号"与原文', 0),
                (104, 1, 13, "peer", timestamp("2026-11-26T17:00:00+00:00"), "UTC26日但东八区27日", 0),
                (105, 1, 14, "peer", timestamp("2026-11-27T23:59:59+08:00"), "范围结束最后一秒", 0),
                (106, 1, 15, "peer", timestamp("2026-11-28T00:00:00+08:00"), "范围结束后一秒", 0),
                (107, 1, 16, "me", None, "范围排除未知时间；完整导出保留", 0),
                (108, 49, 17, "peer", timestamp("2026-11-27T12:00:00+08:00"),
                 '<msg><appmsg><type>5</type><title>合成分享</title><url>https://example.com/synthetic</url></appmsg></msg>', 0),
            ],
            "group@chatroom": [
                (201, 1, 10, "peer", timestamp("2026-11-26T00:00:00+08:00"), "群聊日期范围正文", 0),
                (202, 1, 11, "me", None, "群聊未知时间", 0),
            ],
        })
        return account

    def whole(self, conversation=None):
        return list(self.backend._chat_revision.cache.iter_messages((conversation or self.peer)["id"]))

    def export(self, name, conversation=None, **params):
        base = {**self.params, "selected_ids": [(conversation or self.peer)["id"]],
                "output": str(self.root / name), "formats": list(FORMATS)}
        if params.get("scope") == "all":
            base.pop("selected_ids")
        return self.finish(self.backend.dispatch("chat.export", {**base, **params}))["result"]

    def assert_group(self, group, entries, formats=FORMATS, *, source_indices=False):
        count = len(entries)
        product = Path(group["path"])
        self.assertTrue(product.is_dir())
        self.assertEqual(group["message_count"], count)
        self.assertEqual({row["format"] for row in group["files"]}, set(formats))
        self.assertEqual(len(group["files"]), len(formats))
        for row in group["files"]:
            path = product / FORMATS[row["format"]]
            self.assertEqual(Path(row["path"]), path)
            self.assertEqual(Path(group[row["format"] + "_path"]), path)
            raw = path.read_bytes()
            self.assertEqual(row["sha256"], hashlib.sha256(raw).hexdigest())
            self.assertEqual(row["byte_length"], len(raw))
            self.assertEqual(row["message_count"], count)
            self.assertEqual(row["entry_sha256"], group["entry_sha256"])
        if "json" in formats:
            payload = json.loads((product / "messages.json").read_text(encoding="utf-8"))
            self.assertEqual(payload["messages"], [entry["record"] for entry in entries])
            self.assertEqual(len(payload["display_messages"]), count)
            self.assertEqual(payload["timezone"], "+08:00")
            for index, (entry, display) in enumerate(zip(entries, payload["display_messages"])):
                self.assertEqual(display["message_id"], entry["message_id"])
                self.assertEqual(display["record_index"], index)
                if source_indices:
                    self.assertEqual(display["source_record_index"], entry["record_index"])
                else:
                    self.assertNotIn("source_record_index", display)
        else:
            payload = None
        if "jsonl" in formats:
            rows = [json.loads(line) for line in (product / "messages.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(rows), count)
            for index, (entry, row) in enumerate(zip(entries, rows)):
                self.assertEqual(row["record"], entry["record"])
                self.assertEqual(row["message_id"], entry["message_id"])
                self.assertEqual(row["record_index"], index)
                if source_indices:
                    self.assertEqual(row["source_record_index"], entry["record_index"])
                else:
                    self.assertNotIn("source_record_index", row)
                if payload:
                    self.assertEqual(row["record"], payload["messages"][index])
                    self.assertEqual(row["display"], payload["display_messages"][index])
        if "csv" in formats:
            self.assertTrue((product / "messages.csv").read_bytes().startswith(b"\xef\xbb\xbf"))
            with (product / "messages.csv").open(encoding="utf-8-sig", newline="") as stream:
                rows = list(csv.DictReader(stream))
            self.assertEqual(len(rows), count)
            for entry, row in zip(entries, rows):
                escaped = json.loads(row["csv_escaped_fields"])
                original = row["content"][1:] if "content" in escaped else row["content"]
                self.assertEqual(original, entry["record"]["content"])
                self.assertEqual(row["server_id"], entry["record"]["server_id"])
        return payload

    def test_all_six_formats_share_exact_raw_and_display_records(self):
        self.prepare()
        expected = self.whole()
        result = self.export("six-formats")
        self.assertEqual(result["formats"], list(FORMATS))
        self.assertEqual(result["record_scope"], "all")
        self.assertEqual(result["counts"]["files"], 6)
        payload = self.assert_group(result["groups"][0], expected)
        self.assertEqual(payload["record_scope"], "all")
        self.assertIsNone(payload["date_from"])
        self.assertIsNone(payload["date_to"])
        self.assertIn('<title>合成分享</title>', payload["messages"][-1]["content"])

    def test_each_format_can_be_exported_independently(self):
        self.prepare()
        expected = self.whole()
        for format_name in FORMATS:
            with self.subTest(format=format_name):
                result = self.export("only-" + format_name, formats=[format_name])
                self.assertEqual(result["formats"], [format_name])
                group = result["groups"][0]
                self.assert_group(group, expected, [format_name])
                self.assertEqual({path.name for path in Path(group["path"]).iterdir() if path.name in FORMATS.values()}, {FORMATS[format_name]})
                for unselected in set(FORMATS) - {format_name}:
                    self.assertEqual(group[unselected + "_path"], "")

    def test_selected_friend_and_group_are_deduplicated_complete_products(self):
        self.prepare()
        expected = {row["id"]: self.whole(row) for row in (self.peer, self.group)}
        result = self.export("selected-batch", scope="selected",
                             selected_ids=[self.peer["id"], self.group["id"], self.peer["id"]])
        self.assertEqual(result["scope"], "selected")
        self.assertEqual(result["counts"]["conversations"], 2)
        self.assertEqual(result["counts"]["messages"], sum(map(len, expected.values())))
        self.assertEqual(result["counts"]["files"], 12)
        self.assertEqual({group["conversation_id"] for group in result["groups"]}, set(expected))
        self.assertEqual(len({group["path"] for group in result["groups"]}), 2)
        for group in result["groups"]:
            self.assertEqual(Path(group["path"]).parent, self.root / "selected-batch")
            self.assert_group(group, expected[group["conversation_id"]])

    def test_range_is_inclusive_in_utc_plus_eight_and_preserves_source_indices(self):
        self.prepare()
        whole = self.whole()
        expected = [entry for entry in whole if entry["record"]["server_id"] in {"102", "103", "104", "105", "108"}]
        result = self.export("inclusive-range", record_scope="range", date_from="2026-11-26", date_to="2026-11-27")
        payload = self.assert_group(result["groups"][0], expected, source_indices=True)
        self.assertEqual((result["record_scope"], result["date_from"], result["date_to"]), ("range", "2026-11-26", "2026-11-27"))
        self.assertEqual(payload["conversation"]["full_message_count"], len(whole))
        self.assertEqual(payload["conversation"]["message_count"], len(expected))
        self.assertEqual(payload["record_scope"], "range")
        self.assertTrue(all(entry["record"]["time"] is not None for entry in expected))
        shifted = next(entry for entry in expected if entry["record"]["server_id"] == "104")
        self.assertEqual(dt.datetime.fromtimestamp(shifted["record"]["time"], LOCAL).date().isoformat(), "2026-11-27")
        # UTC date 26 maps to local date 27 and must survive a 27-only range.
        day = self.export("timezone-single-day", record_scope="range", date_from="2026-11-27", date_to="2026-11-27", formats=["json", "jsonl"])
        day_entries = [entry for entry in whole if entry["record"]["server_id"] in {"104", "105", "108"}]
        self.assert_group(day["groups"][0], day_entries, ["json", "jsonl"], source_indices=True)

    def test_one_sided_ranges_include_the_boundary_and_exclude_unknown_times(self):
        self.prepare()
        whole = self.whole()
        cases = [({"date_from": "2026-11-27"}, {"104", "105", "106", "108"}),
                 ({"date_to": "2026-11-26"}, {"11", "", "101", "102", "103"})]
        for index, (dates, identifiers) in enumerate(cases):
            with self.subTest(dates=dates):
                expected = [entry for entry in whole if entry["record"]["server_id"] in identifiers and entry["record"]["time"] is not None]
                result = self.export("one-sided-" + str(index), record_scope="range", formats=["json", "jsonl"], **dates)
                self.assert_group(result["groups"][0], expected, ["json", "jsonl"], source_indices=True)
                self.assertEqual(result["date_from"], dates.get("date_from"))
                self.assertEqual(result["date_to"], dates.get("date_to"))

    def test_selected_batch_range_is_applied_to_each_friend_and_group(self):
        self.prepare()
        expected = {
            self.peer["id"]: [entry for entry in self.whole() if entry["record"]["server_id"] in {"102", "103", "104", "105", "108"}],
            self.group["id"]: [entry for entry in self.whole(self.group) if entry["record"]["server_id"] == "201"],
        }
        result = self.export("selected-range", scope="selected", selected_ids=[self.peer["id"], self.group["id"]],
                             record_scope="range", date_from="2026-11-26", date_to="2026-11-27", formats=["json", "jsonl"])
        self.assertEqual(result["counts"]["conversations"], 2)
        self.assertEqual(result["counts"]["messages"], 6)
        for group in result["groups"]:
            payload = self.assert_group(group, expected[group["conversation_id"]], ["json", "jsonl"], source_indices=True)
            self.assertEqual((payload["date_from"], payload["date_to"]), ("2026-11-26", "2026-11-27"))

    def test_valid_empty_range_publishes_six_empty_formats(self):
        self.prepare()
        result = self.export("empty-range", record_scope="range", date_from="2024-02-29", date_to="2024-02-29")
        payload = self.assert_group(result["groups"][0], [], source_indices=True)
        self.assertEqual(result["counts"]["messages"], 0)
        self.assertEqual(result["counts"]["files"], 6)
        self.assertFalse(result["partial"])
        self.assertEqual(payload["messages"], [])
        self.assertEqual(payload["display_messages"], [])

    def test_preview_search_dates_and_conversation_filter_do_not_reduce_default_export(self):
        self.prepare()
        expected = {row["id"]: self.whole(row) for row in self.rows}
        filtered = self.backend.dispatch("chat.conversations", {**self.params, "query": "备注合成甲", "limit": 1})
        self.assertEqual(len(filtered["items"]), 1)
        page = self.rpc("chat.messages", limit=1, date_from="2026-11-27", date_to="2026-11-27")
        self.assertEqual(page["total"], 3)
        search = self.rpc("chat.search", query="UTC26日", date_from="2026-11-27", date_to="2026-11-27", limit=1)
        self.assertEqual(search["total"], 1)
        for scope in ("current", "all"):
            with self.subTest(scope=scope):
                result = self.export("unfiltered-" + scope, scope=scope, formats=["json", "jsonl"])
                wanted = {self.peer["id"]} if scope == "current" else set(expected)
                self.assertEqual(result["record_scope"], "all")
                self.assertEqual({group["conversation_id"] for group in result["groups"]}, wanted)
                for group in result["groups"]:
                    self.assert_group(group, expected[group["conversation_id"]], ["json", "jsonl"])

    def test_invalid_scope_date_and_format_never_create_a_job_or_output(self):
        self.prepare()
        before_job = self.backend._job_id
        before_jobs = set(self.backend._jobs)
        settings = dict(self.backend.settings)
        cases = [
            ({"scope": "filtered"}, "invalid_scope"),
            ({"scope": "all", "selected_ids": [self.peer["id"]]}, "invalid_scope"),
            ({"scope": "current", "selected_ids": [self.peer["id"], self.group["id"]]}, "invalid_scope"),
            ({"selected_ids": []}, "empty_selection"),
            ({"record_scope": "selected"}, "invalid_params"),
            ({"record_scope": True}, "invalid_params"),
            ({"record_scope": "range"}, "invalid_params"),
            ({"record_scope": "all", "date_from": "2026-11-27"}, "invalid_params"),
            ({"record_scope": "range", "date_from": "2026-11-28", "date_to": "2026-11-27"}, "invalid_params"),
            ({"record_scope": "range", "date_from": "2026-02-29"}, "invalid_params"),
            ({"record_scope": "range", "date_to": "2026-11-27T00:00:00+08:00"}, "invalid_params"),
            ({"record_scope": "range", "date_from": 1795737600}, "invalid_params"),
            ({"formats": ["yaml"]}, "unsupported_format"),
            ({"formats": ["md"]}, "unsupported_format"),
            ({"formats": []}, "unsupported_format"),
            ({"formats": "jsonl"}, "unsupported_format"),
        ]
        for index, (invalid, code) in enumerate(cases):
            with self.subTest(invalid=invalid):
                output = self.root / ("invalid-" + str(index))
                params = {**self.params, "selected_ids": [self.peer["id"]], "formats": ["json"],
                          "output": str(output), **invalid}
                with self.assertRaises((desktop.BackendError, CacheError)) as caught:
                    self.backend.dispatch("chat.export", params)
                self.assertEqual(caught.exception.code, code)
                self.assertEqual(self.backend._job_id, before_job)
                self.assertEqual(set(self.backend._jobs), before_jobs)
                self.assertEqual(self.backend.settings, settings)
                self.assertFalse(output.exists())

    def test_legacy_start_job_retains_its_single_format_contract(self):
        self.prepare()
        read = self.finish(self.backend.dispatch("start_job", {**self.binding, "domain": "chat", "action": "read"}))
        self.assertEqual(read["plan"]["domain"], "chat")
        selected = next(key for key, row in self.backend._records["chat"].items() if row["username"] == "peer")
        done = self.finish(self.backend.dispatch("start_job", {**self.binding, "domain": "chat", "scope": "selected",
                          "selected_ids": [selected], "format": "json", "output": str(self.root / "legacy-export")}))
        self.assertEqual(done["plan"]["format"], "json")
        self.assertNotIn("formats", done["plan"])
        self.assertNotIn("record_scope", done["plan"])
        before = self.backend._job_id
        with self.assertRaises(desktop.BackendError) as caught:
            self.backend.dispatch("start_job", {**self.binding, "domain": "chat", "format": "jsonl", "output": str(self.root / "legacy-jsonl")})
        self.assertEqual(caught.exception.code, "unsupported_format")
        self.assertEqual(self.backend._job_id, before)


if __name__ == "__main__":
    unittest.main()
