"""List-first chat and durable snapshot integration, using synthetic sources only."""
from __future__ import annotations

from contextlib import ExitStack, closing
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))
sys.path.insert(0, str(APP / "backend"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import chat_export
from chat_cache import ChatCache
from chat_profiles import ProfileStore
import desktop_backend as desktop
import sns_snapshot
import test_desktop_chat as chat_fixtures


class OnDemandChatTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="chat-on-demand-synthetic-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(mock.patch("engine.MomentsEngine.detect_weixin", return_value={
            "pid": 7613, "version": "synthetic", "hook_supported": False}))
        self.key_scan = self.stack.enter_context(mock.patch("sns_snapshot.find_sns_key", side_effect=AssertionError("no live scan")))
        self.events = []
        self.account = chat_fixtures.DesktopChatTests.make_account(self, self.root / "account")
        self.cache_dir = self.root / "software" / "cache"
        self.backend = self.new_backend("state")
        self.binding = {key: self.backend.status()[key] for key in ("account_id", "source_generation")}

    def new_backend(self, name):
        backend = desktop.DesktopBackend(data_dir=self.root / name, cache_dir=self.cache_dir,
                                         event_sink=self.events.append)
        self.addCleanup(backend.shutdown)
        identifier = backend._register_account(self.account)["id"]
        self.finish(backend.connect({"account_id": identifier, "pid": 7613}), backend=backend)
        return backend

    def finish(self, job, expected=("succeeded",), backend=None):
        backend = backend or self.backend
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            value = backend.get_job({"job_id": job["id"]})
            if value["state"] in desktop.FINAL_STATES:
                self.assertIn(value["state"], expected, value)
                return value
            backend._thread.join(.02)
        self.fail("synthetic chat job timed out")

    def prepare(self):
        job = self.finish(self.backend.dispatch("chat.prepare_cache", {**self.binding, "load_mode": "on_demand"}))
        self.params = {**self.binding, "cache_revision": job["result"]["cache_revision"]}
        self.rows = self.backend.dispatch("chat.conversations", self.params)["items"]
        self.peer = next(row for row in self.rows if row["username"] == "peer")
        self.group = next(row for row in self.rows if row["is_group"])
        return job

    def ensure(self, row=None):
        prepared = self.rpc("chat.prepare_conversation", row)
        if not prepared["ready"]:
            self.finish(prepared["job"])
        return prepared

    def rpc(self, method, row=None, **extra):
        return self.backend.dispatch(method, {**self.params, "conversation_id": (row or self.peer)["id"], **extra})

    def test_list_is_ready_without_decoding_messages_or_avatars(self):
        with mock.patch.object(chat_export, "_message_record", wraps=chat_export._message_record) as decode, \
                mock.patch.object(ProfileStore, "_decode_avatar", side_effect=AssertionError("list must not decode images")):
            prepared = self.prepare()
            decode.assert_not_called()
        self.assertEqual(len(self.rows), 2)
        self.assertEqual(self.peer["title"], "备注合成甲")
        self.assertFalse(prepared["result"]["counts_exact"])
        self.assertTrue(all(not row["records_ready"] and not row["counts_exact"] for row in self.rows))
        self.assertEqual(self.peer["avatar"]["status"], "pending")
        with closing(sqlite3.connect(self.backend._chat_revision.cache.path)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 0)

    def test_catalog_rpc_sorts_globally_and_returns_requested_order(self):
        self.prepare()
        for order in ("recent", "name", "count"):
            with self.subTest(order=order):
                expected = self.backend._chat_revision.cache.list_conversations(order=order)
                pages = [self.backend.dispatch("chat.conversations", {
                    **self.params, "order": order, "offset": offset, "limit": 1})
                    for offset in range(len(expected))]
                self.assertEqual([page["items"][0]["id"] for page in pages],
                                 [row["id"] for row in expected])
                self.assertTrue(all(page["order"] == order for page in pages))
                self.assertTrue(all(page["order_count_basis"] == "catalog_candidates" for page in pages))
        with self.assertRaises(desktop.BackendError) as failure:
            self.backend.dispatch("chat.conversations", {**self.params, "order": "unsupported"})
        self.assertEqual(failure.exception.code, "invalid_params")

    def test_click_indexes_only_that_conversation_and_repeat_click_reuses_it(self):
        self.prepare()
        with mock.patch.object(chat_export, "_message_record", wraps=chat_export._message_record) as decode:
            prepared = self.ensure()
            self.assertFalse(prepared["ready"])
            self.assertEqual(prepared["job"]["plan"]["conversation_id"], self.peer["id"])
            self.assertEqual(decode.call_count, 4)
            repeated = self.ensure()
            self.assertTrue(repeated["ready"])
            self.assertIsNone(repeated["job"])
            self.assertEqual(decode.call_count, 4)
        self.assertFalse(self.backend._chat_revision.cache.conversation(self.group["id"])["records_ready"])
        page = self.rpc("chat.messages")
        self.assertEqual(page["total"], 4)
        self.assertEqual([entry["record"]["server_id"] for entry in page["items"]], ["11", "12", "", ""])
        self.assertNotEqual(page["items"][2]["message_id"], page["items"][3]["message_id"])

    def test_unprepared_read_requests_are_fast_and_never_start_hidden_indexing(self):
        self.prepare()
        cache = self.backend._chat_revision.cache
        cases = (("chat.messages", {}), ("chat.dates", {}), ("chat.search", {"query": "合成"}),
                 ("chat.locate", {"date": "2026-11-08"}), ("chat.record", {"message_id": "missing"}))
        with mock.patch.object(cache, "ensure_conversation", side_effect=AssertionError("must be an explicit task")):
            for method, extra in cases:
                with self.subTest(method=method), self.assertRaises(desktop.BackendError) as caught:
                    self.rpc(method, **extra)
                self.assertEqual(caught.exception.code, "conversation_not_ready")

    def test_full_records_match_eager_cache_including_names_and_local_identities(self):
        self.prepare()
        self.ensure()
        root = self.root / "reference"
        root.mkdir()
        shards = chat_export.message_shards(self.account / "db_storage" / "message")
        cache = ChatCache.build(root / "records.sqlite", shards, account_id=self.binding["account_id"],
                                source_generation=1, revision="reference", read_at="2026-11-08T00:00:00+08:00",
                                names=self.backend._chat_revision.profiles.names)
        actual = list(self.backend._chat_revision.cache.iter_messages(self.peer["id"]))
        self.assertEqual(actual, list(cache.iter_messages(self.peer["id"])))

    def test_single_export_reads_complete_conversation_after_day_preview(self):
        self.prepare()
        self.ensure()
        self.assertEqual(self.rpc("chat.messages", date="2024-02-29")["total"], 0)
        self.assertEqual(self.rpc("chat.search", query="本地消息", limit=1)["total"], 2)
        result = self.finish(self.backend.dispatch("chat.export", {**self.params, "scope": "current",
            "selected_ids": [self.peer["id"]], "formats": ["html", "json"], "output": str(self.root / "exports")}))["result"]
        self.assertEqual(result["counts"]["messages"], 4)
        payload = json.loads(Path(result["json_path"]).read_text(encoding="utf-8"))
        expected = [entry["record"] for entry in self.backend._chat_revision.cache.iter_messages(self.peer["id"])]
        self.assertEqual(payload["messages"], expected)
        self.assertTrue(payload["assets"])
        self.assertTrue(Path(result["output"]).name.startswith("聊天记录_备注合成甲_"))
        self.assertTrue(Path(result["html_path"]).is_file())
        self.assertFalse(self.backend._chat_revision.cache.conversation(self.group["id"])["records_ready"])

    def test_all_export_prepares_unopened_conversations_and_keeps_independent_directories(self):
        self.prepare()
        result = self.finish(self.backend.dispatch("chat.export", {**self.params, "scope": "all",
            "formats": ["json"], "output": str(self.root / "all-export")}))["result"]
        self.assertEqual(result["counts"]["messages"], 6)
        self.assertEqual(result["counts"]["conversations"], 2)
        self.assertEqual(len({group["path"] for group in result["groups"]}), 2)
        self.assertTrue(all(Path(group["json_path"]).is_file() for group in result["groups"]))
        self.assertTrue(self.backend._chat_revision.cache.summary()["counts_exact"])

    def test_database_snapshots_survive_disconnect_and_new_helper_skips_decryption(self):
        self.prepare()
        snapshots = tuple(self.cache_dir.rglob("*.sqlite"))
        self.assertEqual(len(snapshots), 3)
        digests = {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in snapshots}
        session = self.backend._chat_session
        self.backend.shutdown()
        self.assertFalse(session.exists())
        self.assertTrue(all(path.is_file() for path in snapshots))
        with mock.patch.object(sns_snapshot, "snapshot_streaming", side_effect=AssertionError("durable hit must not decrypt")):
            self.backend = self.new_backend("second-state")
            self.binding = {key: self.backend.status()[key] for key in ("account_id", "source_generation")}
            job = self.prepare()
            self.ensure()
            self.assertEqual(self.rpc("chat.messages")["total"], 4)
        self.assertEqual(job["result"]["source_status"]["messages"]["cached_shards"], 1)
        self.assertTrue(job["result"]["source_status"]["contact"]["cache_reused"])
        self.assertEqual(digests, {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in snapshots})
        self.key_scan.assert_not_called()

    def test_refresh_only_decrypts_changed_shard_and_preserves_previous_snapshot_bytes(self):
        self.prepare()
        old_snapshots = {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in self.cache_dir.rglob("*.sqlite")}
        shard = self.account / "db_storage" / "message" / "message_0.db"
        with closing(sqlite3.connect(shard)) as connection:
            table = "Msg_" + hashlib.md5(b"peer").hexdigest()
            connection.execute(f'UPDATE "{table}" SET message_content=? WHERE server_id=11', ("合成更新正文",))
            connection.commit()
        with mock.patch.object(sns_snapshot, "snapshot_streaming", wraps=sns_snapshot.snapshot_streaming) as decrypt:
            job = self.prepare()
        self.assertEqual(decrypt.call_count, 1)
        self.assertEqual(Path(decrypt.call_args.args[1]), shard)
        self.assertEqual(job["result"]["source_status"]["messages"]["cached_shards"], 0)
        self.assertTrue(job["result"]["source_status"]["contact"]["cache_reused"])
        self.assertTrue(job["result"]["source_status"]["head_image"]["cache_reused"])
        self.ensure()
        self.assertEqual(self.rpc("chat.messages")["items"][0]["record"]["content_text"], "合成更新正文")
        self.assertEqual(old_snapshots, {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in old_snapshots})

    def test_list_and_job_progress_remain_available_while_one_conversation_prepares(self):
        self.prepare()
        entered, release, observed = threading.Event(), threading.Event(), threading.Event()
        cache = self.backend._chat_revision.cache
        original = cache.ensure_conversation

        def delayed(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise AssertionError("synthetic preparation was not released")
            return original(*args, **kwargs)

        def read_list():
            try:
                self.backend.dispatch("chat.conversations", self.params)
                observed.set()
            except Exception:
                pass

        with mock.patch.object(cache, "ensure_conversation", side_effect=delayed):
            prepared = self.rpc("chat.prepare_conversation")
            try:
                self.assertTrue(entered.wait(2))
                observer = threading.Thread(target=read_list)
                observer.start()
                self.assertTrue(observed.wait(2), "list was blocked by conversation preparation")
                job = self.backend.get_job({"job_id": prepared["job"]["id"]})
                self.assertEqual(job["kind"], "prepare_conversation")
                self.assertEqual(job["state"], "running")
            finally:
                release.set()
            observer.join(5)
            self.finish(prepared["job"])
        progress = [event["data"].get("progress_detail", {}) for event in self.events
                    if event.get("data", {}).get("id") == prepared["job"]["id"]]
        self.assertTrue(any(detail.get("unit") == "messages" and detail.get("total") == 4 for detail in progress))

    def test_cancelled_preparation_keeps_other_prepared_conversation_readable(self):
        self.prepare()
        self.ensure()
        cache = self.backend._chat_revision.cache
        entered, release = threading.Event(), threading.Event()
        original = cache.ensure_conversation

        def delayed(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise AssertionError("synthetic preparation was not released")
            return original(*args, **kwargs)

        with mock.patch.object(cache, "ensure_conversation", side_effect=delayed):
            prepared = self.rpc("chat.prepare_conversation", self.group)
            try:
                self.assertTrue(entered.wait(2))
                self.backend.cancel({**self.params, "job_id": prepared["job"]["id"]})
            finally:
                release.set()
            self.finish(prepared["job"], expected=("cancelled",))
        self.assertEqual(self.rpc("chat.messages")["total"], 4)
        self.assertFalse(cache.conversation(self.group["id"])["records_ready"])

    def test_pending_avatars_and_group_members_are_derived_only_when_requested(self):
        self.prepare()
        profiles = self.backend._chat_revision.profiles
        self.assertTrue(profiles._pending_groups)
        self.assertEqual(profiles._avatar_identity_count, 0)
        person = self.rpc("chat.profile", source_username="peer")["profile"]
        self.assertEqual(person["avatar"]["status"], "available")
        self.assertEqual(profiles._avatar_identity_count, 1)
        self.ensure(self.group)
        group = self.rpc("chat.conversation", self.group)["conversation"]["group"]
        self.assertEqual(group["unresolved_member_count"], 1)
        self.assertFalse(profiles._pending_groups)

    def test_cache_is_not_an_export_destination_and_mode_validation_is_explicit(self):
        self.prepare()
        with self.assertRaises(desktop.BackendError) as caught:
            self.backend.dispatch("chat.export", {**self.params, "scope": "current", "selected_ids": [self.peer["id"]],
                                                    "output": str(self.cache_dir / "products")})
        self.assertEqual(caught.exception.code, "invalid_output")
        with self.assertRaises(desktop.BackendError) as caught:
            self.backend.dispatch("chat.prepare_cache", {**self.binding, "load_mode": []})
        self.assertEqual(caught.exception.code, "invalid_params")


if __name__ == "__main__":
    unittest.main()
