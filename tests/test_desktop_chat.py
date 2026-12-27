"""Chat-reader integration against synthetic SQLite and a real helper pipe."""
from __future__ import annotations

from contextlib import ExitStack, closing
import base64
import datetime as dt
import hashlib
import json
from pathlib import Path
import queue
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import desktop_backend as desktop
from chat_cache import CacheError, ChatCache
from test_chat_export import make_shard
from test_contact_export import make_contact_db, make_head_db, png_bytes


class DesktopChatTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="desktop-chat-中文-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(mock.patch("engine.MomentsEngine.detect_weixin", return_value={
            "pid": 7613, "version": "synthetic", "hook_supported": False}))
        self.key_scan = self.stack.enter_context(mock.patch("sns_snapshot.find_sns_key", side_effect=AssertionError("no live scan")))
        self.events = []
        self.backend = desktop.DesktopBackend(data_dir=self.root / "state", event_sink=self.events.append)
        self.addCleanup(self.backend.shutdown)
        self.account = self.make_account(self.root / "account")
        self.account_id = self.backend._register_account(self.account)["id"]
        self.finish(self.backend.connect({"account_id": self.account_id, "pid": 7613}))
        self.binding = {key: self.backend.status()[key] for key in ("account_id", "source_generation")}

    def make_account(self, path):
        storage = path / "db_storage"
        for source in ("message", "contact", "head_image"):
            (storage / source).mkdir(parents=True)
        make_shard(storage / "message" / "message_0.db", ["peer", "me", "group@chatroom", "unknown-person"], {
            "peer": [(11, 1, 1, "peer", 1794009600, "第一条合成原文", 0),
                     (12, 1, 2, "me", None, "未知时间合成回复", 0),
                     (0, 1, 3, "peer", 1794009720, "本地消息完整保留", 0),
                     (0, 1, 4, "peer", 1794009720, "本地消息完整保留", 0)],
            "group@chatroom": [(21, 1, 1, "peer", 1794009800, "群聊合成正文", 0),
                               (22, 1, 2, "unknown-person", 1794009920, "群聊缺失头像", 0)]})
        make_contact_db(storage / "contact" / "contact.db", people=[
            (1, "peer", "alias-peer", "备注合成甲", "同名", 0, 0, None),
            (2, "me", "", "", "合成回复者", 0, 0, None),
            (3, "group@chatroom", "", "", "合成群", 0, 1, None),
            (4, "unrelated", "", "", "同名", 0, 0, None)],
            rooms=[(1, "group@chatroom", "peer")], memberships=[(1, 1), (1, 2), (1, 999)])
        make_head_db(storage / "head_image" / "head_image.db", [("peer", png_bytes()), ("unrelated", png_bytes("red"))])
        return path

    def finish(self, job, expected=("succeeded",)):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            value = self.backend.get_job({"job_id": job["id"]})
            if value["state"] in desktop.FINAL_STATES:
                self.assertIn(value["state"], expected, value)
                return value
            self.backend._thread.join(.02)
        self.fail("chat job timed out")

    def prepare(self):
        job = self.finish(self.backend.dispatch("chat.prepare_cache", self.binding))
        self.params = {**self.binding, "cache_revision": job["result"]["cache_revision"]}
        self.rows, offset = [], 0
        while True:
            page = self.backend.dispatch("chat.conversations", {**self.params, "offset": offset})
            self.rows.extend(page["items"])
            if page["next_offset"] is None:
                break
            offset = page["next_offset"]
        self.peer = next(row for row in self.rows if row["username"] == "peer")
        self.group = next(row for row in self.rows if row["is_group"])
        return job

    def rpc(self, method, conversation=None, **extra):
        return self.backend.dispatch(method, {**self.params, "conversation_id": (conversation or self.peer)["id"], **extra})

    def assert_error(self, code, method, params):
        with self.assertRaises(desktop.BackendError) as caught:
            self.backend.dispatch(method, params)
        self.assertEqual(caught.exception.code, code)

    def test_real_source_cached_reading_profiles_assets_search_and_record(self):
        prepared = self.prepare()
        self.assertEqual(prepared["result"]["counts"]["messages"], 6)
        self.assertTrue(self.backend.dispatch("chat.status", self.binding)["ready"])
        page = self.rpc("chat.messages", limit=2)
        self.assertEqual([entry["record"]["server_id"] for entry in page["items"]], ["11", "12"])
        self.assertIsNone(page["items"][1]["record"]["time"])
        self.assertEqual(page["items"][0]["direction"], "unknown")
        second = self.rpc("chat.messages", cursor=page["next_cursor"], limit=2)
        self.assertEqual([entry["record"]["server_id"] for entry in second["items"]], ["", ""])
        self.assertNotEqual(second["items"][0]["message_id"], second["items"][1]["message_id"])
        search = self.rpc("chat.search", query="本地消息", limit=1)
        self.assertEqual(search["total"], 2)
        found = self.rpc("chat.locate", message_id=search["items"][0]["message_id"])
        self.assertEqual(found["record_index"], 2)
        detail = self.rpc("chat.record", message_id=found["message_id"], offset=0, limit=4)
        self.assertEqual(detail["text"], "本地消息")
        person = self.rpc("chat.profile", source_username="peer")["profile"]
        self.assertEqual((person["nickname"], person["remark"], person["alias"]), ("同名", "备注合成甲", "alias-peer"))
        self.assertIsNone(person["is_self"])
        avatar = self.rpc("chat.asset", source_username="peer", asset_id=person["avatar"]["asset_id"])
        raw = base64.b64decode(avatar["text"].split(",", 1)[1])
        self.assertEqual(hashlib.sha256(raw).hexdigest(), avatar["asset"]["sha256"])
        info = self.rpc("chat.conversation", self.group)
        self.assertEqual(info["conversation"]["group"]["unresolved_member_count"], 1)
        self.assertEqual(info["conversation"]["group"]["completeness"], "unknown")
        self.assert_error("person_not_in_conversation", "chat.profile", {**self.params, "conversation_id": self.peer["id"], "source_username": "unrelated"})
        self.key_scan.assert_not_called()
        public = json.dumps(self.events, ensure_ascii=False)
        self.assertNotIn(str(self.backend._chat_session), public)
        self.assertNotIn("第一条合成原文", public)

    def test_refresh_swaps_complete_revision_and_rejects_old_cursor(self):
        self.prepare()
        old = self.backend._chat_revision
        first = self.rpc("chat.messages", limit=1)
        with closing(sqlite3.connect(self.account / "db_storage" / "message" / "message_0.db")) as connection:
            digest = hashlib.md5(b"peer").hexdigest()
            connection.execute(f'INSERT INTO "Msg_{digest}"(server_id,local_type,sort_seq,real_sender_id,create_time,message_content,WCDB_CT_message_content) VALUES(30,1,5,1,1794009999,?,0)', ("刷新追加消息",))
            connection.commit()
        prepared = self.finish(self.backend.dispatch("chat.prepare_cache", self.binding))
        self.assertNotEqual(old.metadata["cache_revision"], prepared["result"]["cache_revision"])
        self.assertFalse(old.root.exists())
        self.assert_error("stale_cache", "chat.messages", {**self.params, "conversation_id": self.peer["id"]})
        self.params["cache_revision"] = prepared["result"]["cache_revision"]
        from chat_cache import CacheError
        with self.assertRaises(CacheError) as caught:
            self.rpc("chat.messages", cursor=first["next_cursor"])
        self.assertEqual(caught.exception.code, "invalid_cursor")
        self.assertEqual(self.rpc("chat.messages")["total"], 5)

    def test_large_pages_keep_exact_identities_and_bounded_wire_payloads(self):
        identities = [f"sender-{index:03}-" + "😀" * 3000 for index in range(60)]
        long_label = "备注😀" * 3000
        long_content = "合成长文本😀\n" * 3000
        storage = self.account / "db_storage"
        conversations = {username: [(3000 + index, 1, 1, username, 1794010000 + index, "合成单聊", 0)]
                         for index, username in enumerate(identities)}
        conversations["group@chatroom"] = [(1000 + index, 1, 100 + index, username,
                                             1794011000 + index, long_content, 0)
                                            for index, username in enumerate(identities)]
        make_shard(storage / "message" / "message_1.db", identities + ["group@chatroom"], conversations)
        with closing(sqlite3.connect(storage / "contact" / "contact.db")) as connection:
            for index, username in enumerate(identities, 10):
                connection.execute("INSERT INTO contact(id,username,remark,nick_name,alias,delete_flag) VALUES(?,?,?,?,?,?)",
                                   (index, username, long_label, long_label, long_label, index % 2))
                connection.execute("INSERT INTO chatroom_member(room_id,member_id) VALUES(1,?)", (index,))
            connection.commit()
        with closing(sqlite3.connect(storage / "head_image" / "head_image.db")) as connection:
            connection.execute("UPDATE head_image SET update_time=? WHERE username='peer'", (b"synthetic-update" * 8000,))
            connection.commit()
        self.prepare()
        maximum = 512 * 1024
        named = self.backend.dispatch("chat.conversations", {**self.params, "query": "备注😀"})
        self.assertEqual(named["total"], len(identities))
        offset, seen = 0, set()
        while True:
            page = self.backend.dispatch("chat.conversations", {**self.params, "limit": 200, "offset": offset})
            self.assertLessEqual(len(json.dumps(page, ensure_ascii=False).encode()), maximum)
            seen.update(row["username"] for row in page["items"])
            if page["next_offset"] is None:
                break
            self.assertGreater(page["next_offset"], offset)
            offset = page["next_offset"]
        self.assertTrue(set(identities).issubset(seen))
        seen_messages, cursor = [], None
        while True:
            page = self.rpc("chat.messages", self.group, limit=200, **({"cursor": cursor} if cursor else {}))
            self.assertLessEqual(len(json.dumps(page, ensure_ascii=False).encode()), maximum)
            seen_messages.extend(page["items"])
            cursor = page["next_cursor"]
            if cursor is None:
                break
        self.assertEqual(len(seen_messages), 62)
        self.assertEqual({entry["record"]["sender_username"] for entry in seen_messages if entry["record_index"] >= 2}, set(identities))
        long_entry = next(entry for entry in seen_messages if entry["content_truncated"])
        self.assertTrue(long_entry["sender_display_name_truncated"])
        fragments, offset = [], 0
        while True:
            chunk = self.rpc("chat.record", self.group, message_id=long_entry["message_id"], offset=offset)
            fragments.append(chunk["text"])
            if chunk["next_offset"] is None:
                break
            offset = chunk["next_offset"]
        self.assertEqual("".join(fragments), long_content)
        search = self.rpc("chat.search", self.group, query="合成长文本", limit=200)
        self.assertEqual(search["total"], 60)
        self.assertLessEqual(len(json.dumps(search, ensure_ascii=False).encode()), maximum)
        people, offset = set(), 0
        while True:
            page = self.rpc("chat.conversation", self.group, limit=100, offset=offset, member_limit=100)
            self.assertLessEqual(len(json.dumps(page, ensure_ascii=False).encode()), maximum)
            people.update(person["source_username"] for person in page["participants"])
            if page["next_offset"] is None:
                break
            offset = page["next_offset"]
        self.assertTrue(set(identities).issubset(people))
        members, member_offset = set(), 0
        while True:
            page = self.rpc("chat.conversation", self.group, limit=1, member_limit=100, member_offset=member_offset)
            group = page["conversation"]["group"]
            members.update(group["member_source_usernames"])
            self.assertTrue(set(group["deleted_member_source_usernames"]).issubset(group["member_source_usernames"]))
            self.assertLessEqual(len(json.dumps(page, ensure_ascii=False).encode()), maximum)
            if group["member_next_offset"] is None:
                break
            member_offset = group["member_next_offset"]
        self.assertTrue(set(identities).issubset(members))
        # Avatar metadata and the image use separate bounded requests.
        profile = self.rpc("chat.profile", source_username="peer")["profile"]
        self.assertIn("avatar.source_update_time_raw", profile["truncated_fields"])
        asset = self.rpc("chat.asset", source_username="peer", asset_id=profile["avatar"]["asset_id"])
        self.assertLessEqual(len(json.dumps(asset, ensure_ascii=False).encode()), maximum)
        self.assertIn("source_update_time_raw", asset["asset"]["sources"][0]["truncated_fields"])
        original = self.backend._chat_revision.profiles.avatar_asset("peer")
        self.assertGreater(len(original["sources"][0]["source_update_time_raw"]["value"]), 65536)

    def test_pinned_sources_and_failed_identity_mapping_keep_previous_cache(self):
        self.prepare()
        previous = self.backend._chat_revision
        old_profile = self.rpc("chat.profile", source_username="peer")["profile"]
        storage = self.account / "db_storage"
        with closing(sqlite3.connect(storage / "contact" / "contact.db")) as connection:
            connection.execute("UPDATE contact SET remark='来源已改变' WHERE username='peer'")
            connection.commit()
        with closing(sqlite3.connect(storage / "head_image" / "head_image.db")) as connection:
            connection.execute("UPDATE head_image SET image_buffer=? WHERE username='peer'", (png_bytes("green"),))
            connection.commit()
        with closing(sqlite3.connect(storage / "message" / "message_0.db")) as connection:
            connection.execute("DELETE FROM Name2Id WHERE user_name='peer'")
            connection.commit()
        self.assertEqual(self.rpc("chat.profile", source_username="peer")["profile"], old_profile)
        self.assertEqual(self.rpc("chat.messages")["total"], 4)
        self.finish(self.backend.dispatch("chat.prepare_cache", self.binding), ("failed",))
        self.assertIs(self.backend._chat_revision, previous)
        self.assertEqual(self.rpc("chat.profile", source_username="peer")["profile"], old_profile)
        self.assertEqual(list(self.backend._chat_session.glob("revision-*")), [previous.root])

    def test_many_short_messages_with_long_sender_metadata_stay_bounded(self):
        storage = self.account / "db_storage"
        make_shard(storage / "message" / "message_1.db", ["peer", "group@chatroom"], {
            "group@chatroom": [(1000 + index, 1, 100 + index, "peer", 1794011000 + index,
                                "预算检查合成消息", 0) for index in range(200)]})
        with closing(sqlite3.connect(storage / "contact" / "contact.db")) as connection:
            connection.execute("UPDATE contact SET remark=? WHERE username='peer'", ("😀" * 6000,))
            connection.commit()
        with closing(sqlite3.connect(storage / "head_image" / "head_image.db")) as connection:
            connection.execute("UPDATE head_image SET update_time=? WHERE username='peer'", ("😀" * 6000,))
            connection.commit()
        self.prepare()
        for method, query, expected in (("chat.messages", {}, 202), ("chat.search", {"query": "预算检查"}, 200)):
            with self.subTest(method=method):
                found, cursor = [], None
                while True:
                    page = self.rpc(method, self.group, limit=200, **query, **({"cursor": cursor} if cursor else {}))
                    self.assertLessEqual(len(json.dumps(page, ensure_ascii=False).encode()), 512 * 1024)
                    self.assertEqual(page["total"], expected)
                    found.extend(entry["message_id"] for entry in page["items"])
                    cursor = page["next_cursor"]
                    if cursor is None:
                        break
                self.assertEqual(len(found), expected)
                self.assertEqual(len(set(found)), expected)

    def test_owner_write_failure_does_not_leave_unmarked_cache_directories(self):
        def fail_marker(path, _payload):
            Path(path).write_text("partial-owner", encoding="utf-8")
            raise OSError("synthetic marker write failure")
        with mock.patch("desktop_chat._json_file", side_effect=fail_marker):
            self.finish(self.backend.dispatch("chat.prepare_cache", self.binding), ("failed",))
        cache_root = self.backend.data_dir / "desktop-cache" / "chat-sessions"
        self.assertEqual(list(cache_root.glob("session-*")), [])
        self.prepare()
        previous = self.backend._chat_revision
        with mock.patch("desktop_chat._json_file", side_effect=fail_marker):
            self.finish(self.backend.dispatch("chat.prepare_cache", self.binding), ("failed",))
        self.assertEqual(list(self.backend._chat_session.glob("revision-*")), [previous.root])
        self.assertEqual(self.rpc("chat.messages")["total"], 4)

    def test_failed_and_cancelled_refresh_leave_old_readable_cache(self):
        self.prepare()
        old = self.backend._chat_revision
        with mock.patch.object(ChatCache, "build", side_effect=RuntimeError("SECRET source body and path")):
            failed = self.finish(self.backend.dispatch("chat.prepare_cache", self.binding), ("failed",))
        self.assertEqual(failed["error"]["code"], "operation_failed")
        self.assertNotIn("SECRET", json.dumps(failed))
        self.assertIs(self.backend._chat_revision, old)
        self.assertEqual(self.rpc("chat.messages")["total"], 4)
        entered = threading.Event()
        def blocked(root, cancel):
            entered.set()
            cancel.wait(5)
            from sns_snapshot import check_cancel
            check_cancel(cancel)
        with mock.patch.object(self.backend, "_chat_capture", side_effect=blocked):
            job = self.backend.dispatch("chat.prepare_cache", self.binding)
            self.assertTrue(entered.wait(5))
            self.assertTrue(self.backend.dispatch("chat.status", self.binding)["preparing"])
            self.assertEqual(self.rpc("chat.messages")["total"], 4)
            self.backend.cancel({"job_id": job["id"]})
            self.finish(job, ("cancelled",))
        self.assertIs(self.backend._chat_revision, old)
        self.assertEqual(list(self.backend._chat_session.glob("revision-*")), [old.root])

    def test_optional_source_failure_is_explicit_and_keeps_messages(self):
        original = self.backend._service.open
        def failed_contact(path, cancel=None):
            if Path(path).name == "contact.db":
                raise PermissionError("secret path")
            return original(path, cancel=cancel)
        with mock.patch.object(self.backend._service, "open", side_effect=failed_contact):
            job = self.finish(self.backend.dispatch("chat.prepare_cache", self.binding), ("partial",))
        self.assertEqual(job["result"]["source_status"]["contact"]["status"], "unavailable")
        self.assertEqual(job["result"]["counts"]["messages"], 6)
        self.params = {**self.binding, "cache_revision": job["result"]["cache_revision"]}
        row = self.backend.dispatch("chat.conversations", self.params)["items"][0]
        self.assertEqual(self.rpc("chat.messages", row)["total"], row["message_count"])

    def test_invalid_params_do_not_start_job_and_source_requests_are_bound(self):
        self.prepare()
        before = self.backend._job_id
        settings = dict(self.backend.settings)
        self.assert_error("invalid_params", "chat.prepare_cache", {"account_id": self.account_id})
        self.assert_error("invalid_params", "chat.prepare_cache", {**self.binding, "source_generation": True})
        self.assert_error("stale_account", "chat.status", {**self.binding, "account_id": "other"})
        self.assert_error("stale_source", "chat.messages", {**self.params, "source_generation": self.binding["source_generation"] - 1})
        self.assert_error("empty_selection", "chat.export", {**self.params, "selected_ids": []})
        self.assert_error("unsupported_format", "chat.export", {**self.params, "selected_ids": [self.peer["id"]], "formats": ["yaml"]})
        self.assert_error("invalid_output", "chat.export", {**self.params, "selected_ids": [self.peer["id"]], "output": str(self.account)})
        self.assertEqual(self.backend._job_id, before)
        self.assertEqual(self.backend.settings, settings)
        old = dict(self.params)
        self.finish(self.backend.connect({"account_id": self.account_id, "pid": 7613}))
        self.assert_error("stale_source", "chat.messages", old)

    def test_exports_freeze_all_records_and_do_not_overwrite_same_named_files(self):
        self.prepare()
        self.rpc("chat.search", query="第一条")
        self.rpc("chat.messages", limit=1)
        expected = [entry["record"] for entry in self.backend._chat_revision.cache.iter_messages(self.peer["id"])]
        output = self.root / "exports"
        with mock.patch("desktop_chat._now", return_value="2026-11-07T12:34:56+08:00"):
            first = self.finish(self.backend.dispatch("chat.export", {**self.params, "selected_ids": [self.peer["id"]], "formats": ["html", "json"], "output": str(output)}))
            second = self.finish(self.backend.dispatch("chat.export", {**self.params, "selected_ids": [self.peer["id"]], "formats": ["html", "json"], "output": str(output)}))
        result = first["result"]
        self.assertEqual(result["counts"]["messages"], 4)
        payload = json.loads(Path(result["json_path"]).read_text(encoding="utf-8"))
        self.assertEqual(payload["messages"], expected)
        self.assertEqual(payload["cache"]["cache_revision"], self.params["cache_revision"])
        self.assertTrue(payload["assets"])
        self.assertEqual(Path(result["html_path"]).name, "index.html")
        self.assertEqual(Path(result["json_path"]).name, "messages.json")
        self.assertEqual(Path(result["output"]).name, "聊天记录_备注合成甲_2026-11-07_12-34-56")
        self.assertEqual(result["output_root"], str(output))
        self.assertEqual(Path(second["result"]["html_path"]).parent.name,
                         "聊天记录_备注合成甲_2026-11-07_12-34-56_02")
        latest = self.backend.settings["last_exports"][f"{self.account}|chat"]
        self.assertEqual(latest["output"], second["result"]["output"])
        self.assertEqual(latest["html_path"], second["result"]["html_path"])
        for file in result["files"]:
            self.assertEqual(hashlib.sha256(Path(file["path"]).read_bytes()).hexdigest(), file["sha256"])
        html = Path(result["html_path"]).read_text(encoding="utf-8")
        product = Path(result["output"])
        for asset in payload["assets"].values():
            relative = asset["path"]
            self.assertNotIn("data_uri", asset)
            self.assertTrue(relative.startswith("resources/avatars/"))
            resource = product / relative
            self.assertTrue(resource.is_relative_to(product))
            raw = resource.read_bytes()
            self.assertEqual(len(raw), asset["byte_length"])
            self.assertEqual(hashlib.sha256(raw).hexdigest(), asset["sha256"])
            self.assertIn('src="' + relative + '"', html)
        self.assertNotIn("data:image/png;base64,", html)
        self.assertNotIn(str(self.backend._chat_session), html)
        self.backend.disconnect()
        self.assertFalse(self.backend._chat_revision)
        self.assertTrue(Path(result["html_path"]).is_file())

    def test_selected_and_all_exports_have_independent_complete_conversation_products(self):
        self.prepare()
        filtered = self.backend.dispatch("chat.conversations", {**self.params, "query": "备注合成甲", "limit": 1})
        self.assertEqual(len(filtered["items"]), 1)
        self.assertLess(len(filtered["items"]), len(self.rows))
        self.rpc("chat.messages", limit=1)
        expected = {row["id"]: [entry["record"] for entry in
                    self.backend._chat_revision.cache.iter_messages(row["id"])] for row in self.rows}
        for scope in ("selected", "all"):
            with self.subTest(scope=scope):
                output = self.root / ("exports-" + scope)
                params = {**self.params, "scope": scope, "formats": ["html", "json"], "output": str(output)}
                if scope == "selected":
                    params["selected_ids"] = [self.peer["id"], self.group["id"], self.peer["id"]]
                result = self.finish(self.backend.dispatch("chat.export", params))["result"]
                wanted = set(expected) if scope == "all" else {self.peer["id"], self.group["id"]}
                self.assertEqual(result["scope"], scope)
                self.assertEqual(result["output"], str(output))
                self.assertEqual({group["conversation_id"] for group in result["groups"]}, wanted)
                self.assertEqual(result["counts"]["conversations"], len(wanted))
                self.assertEqual(result["counts"]["messages"], sum(len(expected[key]) for key in wanted))
                self.assertEqual(result["counts"]["files"], 2 * len(wanted))
                directories = set()
                for group in result["groups"]:
                    product = Path(group["path"])
                    self.assertEqual(product.parent, output)
                    self.assertTrue(product.name.startswith("聊天记录_"))
                    self.assertEqual(group["product_path"], str(product))
                    self.assertEqual(Path(group["html_path"]), product / "index.html")
                    self.assertEqual(Path(group["json_path"]), product / "messages.json")
                    payload = json.loads((product / "messages.json").read_text(encoding="utf-8"))
                    self.assertEqual(payload["messages"], expected[group["conversation_id"]])
                    self.assertTrue((product / "index.html").is_file())
                    directories.add(product)
                self.assertEqual(len(directories), len(wanted))

    def test_export_scope_requires_explicit_choice_without_starting_or_changing_settings(self):
        self.prepare()
        before, settings = self.backend._job_id, json.dumps(self.backend.settings, sort_keys=True)
        cases = [({}, "invalid_scope"),
                 ({"scope": "current", "selected_ids": []}, "empty_selection"),
                 ({"scope": "selected", "selected_ids": []}, "empty_selection"),
                 ({"scope": "current", "selected_ids": [self.peer["id"], self.group["id"]]}, "invalid_scope"),
                 ({"scope": "all", "selected_ids": [self.peer["id"]]}, "invalid_scope"),
                 ({"scope": "filtered", "selected_ids": [self.peer["id"]]}, "invalid_scope")]
        for params, code in cases:
            with self.subTest(params=params):
                self.assert_error(code, "chat.export", {**self.params, **params})
                self.assertEqual(self.backend._job_id, before)
                self.assertEqual(json.dumps(self.backend.settings, sort_keys=True), settings)

    def test_cancel_batch_after_first_product_keeps_previous_and_completed_exports(self):
        self.prepare()
        output = self.root / "exports-cancel"
        previous = self.finish(self.backend.dispatch("chat.export", {**self.params, "scope": "current",
            "selected_ids": [self.peer["id"]], "formats": ["html", "json"], "output": str(output)}))["result"]
        previous_product = Path(previous["output"])
        previous_bytes = {path.relative_to(previous_product).as_posix(): path.read_bytes()
                          for path in previous_product.rglob("*") if path.is_file()}
        self.assertTrue(any(path.startswith("resources/avatars/") for path in previous_bytes))
        original = self.backend._detail_progress
        def stop_after_first(detail):
            original(detail)
            if detail.get("stage") == "chat-export" and detail.get("completed") == 1:
                self.backend._cancel.set()
        with mock.patch.object(self.backend, "_detail_progress", side_effect=stop_after_first):
            stopped = self.finish(self.backend.dispatch("chat.export", {**self.params, "scope": "selected",
                "selected_ids": [self.peer["id"], self.group["id"]], "formats": ["html", "json"], "output": str(output)}), ("cancelled",))
        result = stopped["result"]
        self.assertTrue(result["partial"])
        self.assertTrue(result["cancelled"])
        self.assertEqual(result["counts"]["conversations"], 1)
        self.assertEqual(result["counts"]["messages"], 4)
        self.assertEqual(result["output_root"], str(output))
        self.assertNotEqual(result["output"], previous["output"])
        self.assertTrue(Path(result["html_path"]).is_file())
        self.assertTrue(Path(result["json_path"]).is_file())
        self.assertEqual({path.relative_to(previous_product).as_posix(): path.read_bytes()
                          for path in previous_product.rglob("*") if path.is_file()}, previous_bytes)
        self.assertEqual(len([path for path in output.iterdir() if path.is_dir()]), 2)
        self.assertFalse(list(output.glob(".chat-export-stage-*")))
        self.assertEqual(self.backend.settings["last_exports"][f"{self.account}|chat"]["output"], result["output"])

    def test_cache_preparation_emits_real_source_and_profile_progress_units(self):
        prepared = self.prepare()
        details = [event["data"]["progress_detail"] for event in self.events
                   if event.get("event") == "job" and event["data"]["id"] == prepared["id"]
                   and "progress_detail" in event["data"]]
        self.assertTrue(any(row["unit"] == "bytes" and row["total"] is not None
                            and row["completed"] == row["total"] and row["total"] > 0 for row in details))
        people = [row for row in details if row["stage"] == "chat-people"]
        self.assertTrue(people, details)
        self.assertTrue(all(row["unit"] == "items" for row in people))
        self.assertEqual(people[-1]["completed"], people[-1]["total"])
        groups = [row for row in details if row["stage"] == "chat-groups"]
        self.assertTrue(any(row["total"] is None and row["eta_seconds"] is None for row in groups))
        self.assertTrue(any(row["unit"] == "messages" for row in details))

    def test_calendar_api_is_bound_and_day_filter_does_not_reduce_current_or_all_exports(self):
        self.prepare()
        methods = self.backend.describe()["features"]["chat_reader"]["methods"]
        self.assertIn("chat.dates", methods)
        days = self.rpc("chat.dates")
        expected = {}
        whole = list(self.backend._chat_revision.cache.iter_messages(self.peer["id"]))
        for entry in whole:
            stamp = entry["record"]["time"]
            if stamp:
                day = dt.datetime.fromtimestamp(stamp, dt.timezone(dt.timedelta(hours=8))).date().isoformat()
                expected[day] = expected.get(day, 0) + 1
        expected_months = {}
        for day in sorted(expected):
            year, month, _ = day.split("-")
            months = expected_months.setdefault(year, [])
            if int(month) not in months:
                months.append(int(month))
        self.assertEqual(days["items"], [{"date": day, "message_count": count} for day, count in sorted(expected.items())])
        self.assertEqual(days["months_by_year"], expected_months)
        self.assertIs(days["months_complete"], True)
        self.assertEqual(days["month"], max(expected)[:7])
        self.assertEqual((days["message_count"], days["unknown_time_count"]), (4, 1))
        for field in ("account_id", "source_generation", "cache_revision"):
            self.assertEqual(days[field], self.params[field])
        self.assertEqual(days["conversation_id"], self.peer["id"])
        empty_month = "2024-02"
        self.assertFalse(any(day.startswith(empty_month) for day in expected))
        empty_days = self.rpc("chat.dates", month=empty_month)
        self.assertEqual((empty_days["month"], empty_days["items"]), (empty_month, []))
        self.assertEqual(empty_days["months_by_year"], expected_months)
        self.assertIs(empty_days["months_complete"], True)
        self.assertEqual((empty_days["message_count"], empty_days["unknown_time_count"]), (4, 1))
        for field in ("account_id", "source_generation", "cache_revision", "conversation_id", "first_date", "last_date"):
            self.assertEqual(empty_days[field], days[field])
        day = min(expected)
        preview = self.rpc("chat.messages", date=day, limit=1)
        self.assertEqual((preview["total"], preview["message_count"], preview["date"]), (3, 4, day))
        search = self.rpc("chat.search", query="合成", date=day)
        self.assertEqual((search["total"], search["message_count"], search["date"]), (1, 4, day))
        self.assertIsNone(self.rpc("chat.messages")["date"])
        self.assertIsNone(self.rpc("chat.search", query="合成")["date"])
        missing = self.rpc("chat.messages", date="2024-02-29")
        self.assertEqual((missing["items"], missing["total"], missing["message_count"]), ([], 0, 4))
        self.assertEqual([entry["record"] for entry in self.rpc("chat.messages")["items"]],
                         [entry["record"] for entry in whole])
        for scope in ("current", "all"):
            params = {**self.params, "scope": scope, "formats": ["html", "json"], "output": str(self.root / ("calendar-export-" + scope))}
            if scope == "current":
                params["selected_ids"] = [self.peer["id"]]
            result = self.finish(self.backend.dispatch("chat.export", params))["result"]
            group = next(row for row in result["groups"] if row["conversation_id"] == self.peer["id"])
            payload = json.loads(Path(group["json_path"]).read_text(encoding="utf-8"))
            self.assertEqual(payload["messages"], [entry["record"] for entry in whole])
            self.assertEqual(group["message_count"], 4)
            if scope == "all":
                self.assertEqual((result["counts"]["conversations"], result["counts"]["messages"]), (2, 6))

    def test_calendar_invalid_stale_and_cursor_requests_are_read_only(self):
        self.prepare()
        cache_before = self.backend._chat_revision.cache.path.read_bytes()
        source = self.account / "db_storage/message/message_0.db"
        source_before = source.read_bytes()
        old_job, settings = self.backend._job_id, json.dumps(self.backend.settings, sort_keys=True)
        for method, field, invalid in (("chat.dates", "month", [True, "2026-13", "2026-2", "0000-01"]),
                                       ("chat.messages", "date", [True, "2026-02-29", "2024-02-30", "2026-2-01"]),
                                       ("chat.search", "date", [True, "2026-02-29", "2024-02-30", "2026-2-01"])):
            for value in invalid:
                with self.subTest(method=method, value=value):
                    with self.assertRaises((desktop.BackendError, CacheError)) as caught:
                        self.rpc(method, **{field: value}, **({"query": "合成"} if method == "chat.search" else {}))
                    self.assertEqual(caught.exception.code, "invalid_params")
        for params, code in (({"cache_revision": "old-calendar-cache"}, "stale_cache"),
                             ({"source_generation": self.params["source_generation"] - 1}, "stale_source"),
                             ({"account_id": "another-account"}, "stale_account"),
                             ({"conversation_id": "unknown-conversation"}, "conversation_not_found")):
            with self.subTest(params=params), self.assertRaises((desktop.BackendError, CacheError)) as caught:
                self.backend.dispatch("chat.dates", {**self.params, "conversation_id": self.peer["id"], **params})
            self.assertEqual(caught.exception.code, code)
        day = self.rpc("chat.dates")["items"][0]["date"]
        page = self.rpc("chat.messages", date=day, limit=1)
        for target, date in ((self.peer, None), (self.peer, "2024-02-29"), (self.group, day)):
            with self.subTest(target=target["id"], date=date), self.assertRaises((desktop.BackendError, CacheError)) as caught:
                self.rpc("chat.messages", target, date=date, cursor=page["next_cursor"])
            self.assertEqual(caught.exception.code, "invalid_cursor")
        whole = self.rpc("chat.messages", limit=1)
        unknown = next(entry for entry in self.rpc("chat.messages")["items"] if entry["record"]["time"] is None)
        with self.assertRaises((desktop.BackendError, CacheError)) as caught:
            self.rpc("chat.messages", date=day, anchor_id=unknown["message_id"])
        self.assertEqual(caught.exception.code, "message_not_found")
        with self.assertRaises((desktop.BackendError, CacheError)) as caught:
            self.rpc("chat.messages", date=day, cursor=whole["next_cursor"])
        self.assertEqual(caught.exception.code, "invalid_cursor")
        self.assertEqual(self.backend._job_id, old_job)
        self.assertEqual(json.dumps(self.backend.settings, sort_keys=True), settings)
        self.assertEqual(self.backend._chat_revision.cache.path.read_bytes(), cache_before)
        self.assertEqual(source.read_bytes(), source_before)

    def test_cache_cleanup_is_account_scoped_and_preserves_unowned_dirs(self):
        self.prepare()
        session = self.backend._chat_session
        unowned = session.parent / "session-123-00000000000000000000000000000000"
        unowned.mkdir()
        sentinel = unowned / "keep.txt"
        sentinel.write_text("unowned", encoding="utf-8")
        self.backend.disconnect()
        self.assertFalse(session.exists())
        self.assertTrue(sentinel.is_file())
        self.assertFalse(self.backend.status()["chat_cache"]["ready"])


class ChatWorkerTests(unittest.TestCase):
    def test_real_demo_jsonl_reader_export_and_eof_cleanup(self):
        with tempfile.TemporaryDirectory(prefix="chat-pipe-") as temporary:
            root = Path(temporary)
            process = subprocess.Popen([sys.executable, "-B", str(APP / "backend" / "desktop_worker.py"), "--demo", "--data-dir", str(root / "state")],
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       text=True, encoding="utf-8", cwd=APP,
                                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            packets = queue.Queue()
            def reader():
                for line in process.stdout:
                    packets.put(json.loads(line))
            thread = threading.Thread(target=reader, daemon=True)
            thread.start()
            count = 0
            events = []
            def rpc(method, params, expected_error=None):
                nonlocal count
                count += 1
                process.stdin.write(json.dumps({"id": str(count), "method": method, "params": params}) + "\n")
                process.stdin.flush()
                while True:
                    packet = packets.get(timeout=15)
                    if packet.get("event"):
                        events.append(packet["data"])
                    elif packet.get("id") == str(count):
                        if expected_error:
                            self.assertEqual(packet["error"]["code"], expected_error, packet)
                            return packet["error"]
                        self.assertNotIn("error", packet, packet)
                        return packet["result"]
            def finish(job):
                while True:
                    value = rpc("get_job", {"job_id": job["id"]})
                    if value["state"] in desktop.FINAL_STATES:
                        self.assertEqual(value["state"], "succeeded", value)
                        return value
                    time.sleep(.02)
            try:
                self.assertIn("chat.messages", rpc("describe", {})["features"]["chat_reader"]["methods"])
                connected = finish(rpc("connect", {"account_id": "demo-personal"}))
                binding = {key: connected["result"][key] for key in ("account_id", "source_generation")}
                prepared = finish(rpc("chat.prepare_cache", binding))
                params = {**binding, "cache_revision": prepared["result"]["cache_revision"]}
                rows = rpc("chat.conversations", params)
                params["conversation_id"] = rows["items"][0]["id"]
                full_records = rpc("chat.messages", params)["items"]
                expected_months = {}
                for entry in full_records:
                    stamp = entry["record"]["time"]
                    if stamp:
                        local = dt.datetime.fromtimestamp(stamp, dt.timezone(dt.timedelta(hours=8)))
                        expected_months.setdefault(f"{local.year:04d}", set()).add(local.month)
                expected_months = {year: sorted(months) for year, months in sorted(expected_months.items())}
                calendar = rpc("chat.dates", params)
                self.assertEqual(calendar["message_count"], 4)
                self.assertTrue(calendar["items"])
                self.assertEqual(calendar["months_by_year"], expected_months)
                self.assertIs(calendar["months_complete"], True)
                for field in ("account_id", "source_generation", "cache_revision", "conversation_id"):
                    self.assertEqual(calendar[field], params[field])
                empty_calendar = rpc("chat.dates", {**params, "month": "2024-02"})
                self.assertEqual((empty_calendar["month"], empty_calendar["items"]), ("2024-02", []))
                self.assertEqual(empty_calendar["months_by_year"], expected_months)
                self.assertIs(empty_calendar["months_complete"], True)
                self.assertEqual(empty_calendar["message_count"], calendar["message_count"])
                for field in ("account_id", "source_generation", "cache_revision", "conversation_id"):
                    self.assertEqual(empty_calendar[field], params[field])
                chosen_day = calendar["items"][0]["date"]
                dated = rpc("chat.messages", {**params, "date": chosen_day, "limit": 1})
                self.assertEqual(dated["date"], chosen_day)
                self.assertEqual(dated["message_count"], 4)
                self.assertEqual(dated["total"], calendar["items"][0]["message_count"])
                rpc("chat.messages", {**params, "cursor": dated["next_cursor"]}, expected_error="invalid_cursor")
                page = rpc("chat.messages", {**params, "limit": 1})
                self.assertEqual(page["total"], 4)
                self.assertIn("合成", page["items"][0]["record"]["content"])
                self.assertEqual(rpc("chat.search", {**params, "query": "JSON"})["total"], 1)
                other = next(row for row in rows["items"] if row["id"] != params["conversation_id"])
                rpc("chat.messages", {**params, "conversation_id": other["id"], "cursor": page["next_cursor"]},
                    expected_error="invalid_cursor")
                self.assertEqual(rpc("chat.messages", params)["total"], 4)
                exported = finish(rpc("chat.export", {**params, "selected_ids": [params["conversation_id"]], "formats": ["html", "json"], "output": str(root / "exports")}))
                self.assertEqual(exported["result"]["counts"]["files"], 2)
                process.stdin.close()
                process.wait(timeout=10)
                self.assertEqual(process.returncode, 0, process.stderr.read())
                self.assertEqual(list((root / "state" / "desktop-cache" / "chat-sessions").glob("session-*")), [])
                self.assertTrue(Path(exported["result"]["html_path"]).is_file())
                self.assertTrue(any(row["kind"] == "prepare_cache" and row["state"] == "succeeded" for row in events))
            finally:
                if not process.stdin.closed:
                    process.stdin.close()
                if process.poll() is None:
                    process.kill()
                    process.wait(5)
                thread.join(2)
                process.stdout.close()
                process.stderr.close()


if __name__ == "__main__":
    unittest.main()
