"""Media integration runs only on a synthetic account and isolated cache."""
from __future__ import annotations

from contextlib import ExitStack, closing
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest import mock
import wave


APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))
sys.path.insert(0, str(APP / "backend"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import desktop_backend as desktop
import chat_image_key
import chat_export
from chat_media import ChatMediaResolver
from chat_voice import synthetic_silk_fixture
from test_chat_export import make_shard
from test_contact_export import make_contact_db, make_head_db, png_bytes
from test_chat_media_index import packed
from test_chat_media_recovery import SYNTHETIC_IMAGE_KEY, v2_container
from sns_snapshot import SnapshotCancelled


class DesktopChatMediaTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="desktop-chat-media-synthetic-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(mock.patch.dict("os.environ", {
            "APPDATA": str(self.root / "synthetic-roaming"),
            "USERPROFILE": str(self.root / "synthetic-profile")}))
        self.stack.enter_context(mock.patch("engine.MomentsEngine.detect_weixin", return_value={
            "pid": 7613, "version": "synthetic", "hook_supported": False}))
        self.stack.enter_context(mock.patch("sns_snapshot.find_sns_key", side_effect=AssertionError("no live scan")))
        self.events = []
        self.account = self.root / "account"
        storage = self.account / "db_storage"
        for source in ("message", "contact", "head_image"):
            (storage / source).mkdir(parents=True)
        make_shard(storage / "message" / "message_0.db", ["peer", "me", "other"], {
            "peer": [(11, 1, 1, "peer", 1794009600, "完整文本", 0),
                     (12, 3, 2, "peer", 1794009720, '<msg><img md5="synthetic-missing"/></msg>', 0),
                     (13, 34, 3, "me", 1794009820, '<msg><voicemsg voicelength="1000"/></msg>', 0)],
            "other": [(14, 1, 4, "other", 1794009920, "另一会话", 0)]})
        make_contact_db(storage / "contact" / "contact.db", people=[
            (1, "peer", "", "合成朋友", "朋友", 0, 0, None),
            (2, "me", "", "", "合成我", 0, 0, None),
            (3, "other", "", "", "另一朋友", 0, 0, None)])
        make_head_db(storage / "head_image" / "head_image.db", [("peer", png_bytes())])
        self.voice = storage / "message" / "media_0.db"
        self.silk = synthetic_silk_fixture()
        with closing(sqlite3.connect(self.voice)) as connection:
            connection.execute("CREATE TABLE VoiceInfo(message_svr_id INTEGER, voice_data BLOB)")
            connection.execute("INSERT INTO VoiceInfo VALUES(?,?)", (13, self.silk))
            connection.commit()
        self.backend = desktop.DesktopBackend(data_dir=self.root / "state", cache_dir=self.root / "cache",
                                              event_sink=self.events.append)
        self.addCleanup(self.backend.shutdown)
        identifier = self.backend._register_account(self.account)["id"]
        self.finish(self.backend.connect({"account_id": identifier, "pid": 7613}))
        self.binding = {key: self.backend.status()[key] for key in ("account_id", "source_generation")}

    def finish(self, job, expected=("succeeded",)):
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            value = self.backend.get_job({"job_id": job["id"]})
            if value["state"] in desktop.FINAL_STATES:
                self.assertIn(value["state"], expected, value)
                return value
            self.backend._thread.join(.02)
        self.fail("synthetic job timed out")

    def prepare(self):
        result = self.finish(self.backend.dispatch("chat.prepare_cache", {**self.binding, "load_mode": "on_demand"}))["result"]
        self.params = {**self.binding, "cache_revision": result["cache_revision"]}
        self.rows = self.backend.dispatch("chat.conversations", self.params)["items"]
        self.peer = next(row for row in self.rows if row["username"] == "peer")
        return result

    def save(self, formats=("html", "json"), expected=("succeeded", "partial")):
        return self.finish(self.backend.dispatch("chat.export", {**self.params, "scope": "current",
            "selected_ids": [self.peer["id"]], "formats": list(formats), "output": str(self.root / "exports")}),
            expected=expected)["result"]

    def test_catalog_and_preview_never_load_optional_media_databases(self):
        original = self.backend._service.open
        with mock.patch.object(self.backend._service, "open", wraps=original) as opened:
            self.prepare()
            ready = self.backend.dispatch("chat.prepare_conversation", {**self.params, "conversation_id": self.peer["id"]})
            self.finish(ready["job"])
            self.backend.dispatch("chat.messages", {**self.params, "conversation_id": self.peer["id"]})
        self.assertNotIn(self.voice, [Path(call.args[0]) for call in opened.call_args_list])
        self.assertFalse(list((self.root / "cache").rglob("media_0.sqlite")))

    def test_export_restores_wav_and_original_voice_after_date_preview(self):
        self.prepare()
        prepared = self.backend.dispatch("chat.prepare_conversation", {**self.params, "conversation_id": self.peer["id"]})
        self.finish(prepared["job"])
        self.backend.dispatch("chat.messages", {**self.params, "conversation_id": self.peer["id"], "date": "2024-02-29"})
        before = list(self.backend._chat_revision.cache.iter_messages(self.peer["id"]))
        result = self.save()
        payload = json.loads(Path(result["json_path"]).read_text("utf-8"))
        self.assertEqual(len(payload["messages"]), 3)
        self.assertEqual([entry["content"] for entry in payload["messages"]], [entry["record"]["content"] for entry in before])
        voice = payload["messages"][2]["media_assets"][0]
        self.assertEqual((voice["kind"], voice["status"], voice["mime_type"]), ("voice", "available", "audio/wav"))
        product = Path(result["output"])
        with wave.open(io.BytesIO((product / voice["path"]).read_bytes()), "rb") as wav:
            self.assertEqual(wav.getnframes(), 24000)
        self.assertEqual((product / voice["original_path"]).read_bytes(), self.silk)
        self.assertNotIn("media_assets", payload["messages"][0])
        self.assertTrue(result["partial"])
        self.assertTrue(any(item["code"] == "chat_media_incomplete" for item in result["warnings"]))
        self.assertTrue(list((self.root / "cache").rglob("media_0.sqlite")))
        other = next(row for row in self.rows if row["username"] == "other")
        self.assertFalse(self.backend._chat_revision.cache.conversation(other["id"])["records_ready"])

    def test_default_export_saves_only_reading_html_and_restored_resources(self):
        self.prepare()
        prepared = self.backend.dispatch("chat.prepare_conversation", {**self.params, "conversation_id": self.peer["id"]})
        self.finish(prepared["job"])
        before = list(self.backend._chat_revision.cache.iter_messages(self.peer["id"]))
        job = self.finish(self.backend.dispatch("chat.export", {**self.params, "scope": "current",
            "selected_ids": [self.peer["id"]], "output": str(self.root / "reading-only")}),
            expected=("succeeded", "partial"))
        result = job["result"]
        product = Path(result["output"])
        self.assertEqual(job["plan"]["formats"], ["html"])
        self.assertEqual(result["counts"]["files"], 1)
        self.assertEqual(result["counts"]["messages"], 3)
        self.assertEqual(result["json_path"], "")
        self.assertEqual([item["format"] for item in result["files"]], ["html"])
        self.assertFalse(list(product.rglob("messages.json")))
        page = (product / "index.html").read_text(encoding="utf-8")
        self.assertIn("完整文本", page)
        self.assertIn("<audio", page)
        self.assertTrue(list((product / "resources/voice").glob("*.wav")))
        self.assertTrue(list((product / "resources/avatars").glob("*.png")))
        self.assertFalse(list(product.rglob(".messages-*.jsonl")))
        for resource in result["resources"]:
            raw = Path(resource["path"]).read_bytes()
            self.assertEqual(hashlib.sha256(raw).hexdigest(), resource["sha256"])
        self.assertEqual(list(self.backend._chat_revision.cache.iter_messages(self.peer["id"])), before)

    def test_text_only_export_does_not_open_media_sources(self):
        self.prepare()
        other = next(row for row in self.rows if row["username"] == "other")
        self.peer = other
        original = self.backend._service.open
        with mock.patch.object(self.backend._service, "open", wraps=original) as opened:
            result = self.save(formats=("json",), expected=("succeeded",))
        self.assertFalse(opened.call_args_list)
        payload = json.loads(Path(result["json_path"]).read_text("utf-8"))
        self.assertEqual(payload["messages"][0]["content"], "另一会话")

    def test_repeated_export_reuses_cached_media_database_and_independent_files(self):
        self.prepare()
        first = self.save(formats=("json",))
        sources = tuple((self.root / "cache").rglob("media_0.sqlite"))
        self.assertEqual(len(sources), 1)
        digest = hashlib.sha256(sources[0].read_bytes()).hexdigest()
        second = self.save(formats=("json",))
        self.assertNotEqual(first["output"], second["output"])
        self.assertEqual(hashlib.sha256(sources[0].read_bytes()).hexdigest(), digest)
        for result in (first, second):
            payload = json.loads(Path(result["json_path"]).read_text("utf-8"))
            voice = payload["messages"][2]["media_assets"][0]
            self.assertTrue((Path(result["output"]) / voice["path"]).is_file())
        public = json.dumps(self.events, ensure_ascii=False)
        self.assertNotIn(str(self.voice), public)
        self.assertNotIn(self.silk.hex(), public)

    def test_v2_export_uses_bound_provider_and_clears_key_after_publication(self):
        payload = png_bytes()
        storage_id = hashlib.md5(b"synthetic-desktop-image-storage").hexdigest()
        shard = self.account / "db_storage" / "message" / "message_0.db"
        table = "Msg_" + hashlib.md5(b"peer").hexdigest()
        with closing(sqlite3.connect(shard)) as connection:
            connection.execute(f'UPDATE "{table}" SET message_content=?,packed_info_data=? WHERE server_id=12',
                               ('<msg><img/></msg>', packed(storage_id)))
            connection.commit()
        image_file = (self.account / "msg" / "attach" / hashlib.md5(b"peer").hexdigest()
                      / "2026-12" / "Img" / (storage_id + ".dat"))
        image_file.parent.mkdir(parents=True)
        image_file.write_bytes(v2_container(payload))
        providers = []
        actual_provider = chat_image_key.ValidatedImageKeyProvider
        def provider(pid, **kwargs):
            value = actual_provider(pid, **kwargs)
            providers.append(value)
            return value
        self.prepare()
        with mock.patch.object(chat_image_key, "ValidatedImageKeyProvider", side_effect=provider), \
                mock.patch.object(chat_image_key, "find_image_key", return_value=SYNTHETIC_IMAGE_KEY) as finder, \
                mock.patch.object(chat_image_key, "windows_api", side_effect=AssertionError("no live process API")):
            result = self.save(expected=("succeeded",))
        data = json.loads(Path(result["json_path"]).read_text("utf-8"))
        image = data["messages"][1]["media_assets"][0]
        self.assertEqual((image["kind"], image["status"]), ("image", "available"))
        self.assertEqual((Path(result["output"]) / image["path"]).read_bytes(), payload)
        self.assertEqual(len(providers), 1)
        self.assertEqual(providers[0].pid, 7613)
        self.assertEqual(providers[0]._keys, [])
        self.assertTrue(callable(providers[0].binding_check))
        finder.assert_called_once()
        self.assertEqual(finder.call_args.args[0], 7613)
        self.assertNotIn(SYNTHETIC_IMAGE_KEY.decode(), json.dumps(data))
        self.assertNotIn(SYNTHETIC_IMAGE_KEY.decode(), json.dumps(self.events))

    def test_failed_and_cancelled_exports_clear_image_provider(self):
        self.prepare()
        actual_provider = chat_image_key.ValidatedImageKeyProvider
        for failure, state in ((RuntimeError("synthetic output failure"), "failed"),
                               (SnapshotCancelled(), "cancelled")):
            with self.subTest(state=state):
                providers = []
                def provider(pid, **kwargs):
                    value = actual_provider(pid, **kwargs)
                    value._keys.append(SYNTHETIC_IMAGE_KEY)
                    providers.append(value)
                    return value
                with mock.patch.object(chat_image_key, "ValidatedImageKeyProvider", side_effect=provider), \
                        mock.patch.object(chat_image_key, "windows_api", side_effect=AssertionError("no live process API")), \
                        mock.patch("chat_archive.export_conversations", side_effect=failure):
                    self.finish(self.backend.dispatch("chat.export", {**self.params, "scope": "current",
                        "selected_ids": [self.peer["id"]], "formats": ["json"],
                        "output": str(self.root / "synthetic-failed-exports")}), expected=(state,))
                self.assertEqual(len(providers), 1)
                self.assertEqual(providers[0]._keys, [])


if __name__ == "__main__":
    unittest.main()
