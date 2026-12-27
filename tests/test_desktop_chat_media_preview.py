"""Bounded native image previews use synthetic accounts and local fixtures."""
from __future__ import annotations

from contextlib import closing
import base64
import hashlib
import io
import json
from pathlib import Path
import random
import sqlite3
import sys
import threading
import time
import unittest
from unittest import mock

from PIL import Image

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))
sys.path.insert(0, str(APP / "backend"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import chat_image_key
from chat_media import ChatMediaResolver
import desktop_backend as desktop
from sns_snapshot import SnapshotCancelled
import test_desktop_chat_media as media_fixture
from test_chat_media_index import packed
from test_chat_media_recovery import SYNTHETIC_IMAGE_KEY, v2_container
from test_contact_export import png_bytes


class DesktopChatMediaPreviewTests(unittest.TestCase):
    setUp = media_fixture.DesktopChatMediaTests.setUp
    finish = media_fixture.DesktopChatMediaTests.finish
    prepare = media_fixture.DesktopChatMediaTests.prepare

    def install_image(self, payload=None, *, encrypted=False, username="peer", server_id=12):
        payload = png_bytes() if payload is None else payload
        storage_id = hashlib.md5(("preview-synthetic-" + str(server_id)).encode()).hexdigest()
        shard = self.account / "db_storage/message/message_0.db"
        table = "Msg_" + hashlib.md5(username.encode()).hexdigest()
        with closing(sqlite3.connect(shard)) as connection:
            connection.execute(f'UPDATE "{table}" SET local_type=3,message_content=?,packed_info_data=? WHERE server_id=?',
                               ('<msg><img/></msg>', packed(storage_id), server_id))
            connection.commit()
        image_path = self.account / "msg/attach" / hashlib.md5(username.encode()).hexdigest() / "2026-11/Img" / (storage_id + ".dat")
        image_path.parent.mkdir(parents=True, exist_ok=True)
        image_path.write_bytes(v2_container(payload) if encrypted else payload)
        return image_path

    def read_peer(self):
        self.prepare()
        request = {**self.params, "conversation_id": self.peer["id"]}
        prepared = self.backend.dispatch("chat.prepare_conversation", request)
        if prepared["job"]:
            self.finish(prepared["job"])
        messages = self.backend.dispatch("chat.messages", request)["items"]
        return request, messages

    def await_media(self, request, **extra):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            result = self.backend.dispatch("chat.media", {**request, **extra})
            if result["status"] != "loading":
                return result
            time.sleep(.01)
        self.fail("synthetic preview timed out")

    def test_image_preview_is_async_and_does_not_block_messages_or_global_jobs(self):
        image_path = self.install_image()
        request, messages = self.read_peer()
        request["message_id"] = messages[1]["message_id"]
        entered, release = threading.Event(), threading.Event()
        actual = ChatMediaResolver.resolve

        def paused(resolver, record, product, cancel=None):
            entered.set()
            while not release.wait(.01):
                if cancel.is_set():
                    raise SnapshotCancelled()
            return actual(resolver, record, product, cancel)

        with mock.patch.object(ChatMediaResolver, "resolve", paused):
            started = time.monotonic()
            first = self.backend.dispatch("chat.media", request)
            self.assertLess(time.monotonic() - started, .25)
            self.assertEqual((first["status"], first["kind"]), ("loading", "image"))
            self.assertTrue(entered.wait(2))
            self.assertEqual(self.backend.dispatch("chat.messages", request)["items"], messages)
            self.backend._require_idle()
            release.set()
            result = self.await_media(request)
        self.assertEqual(result["status"], "available")
        for key in ("account_id", "source_generation", "cache_revision", "conversation_id", "message_id"):
            self.assertEqual(result[key], request[key])
        raw = base64.b64decode(result["text"].partition(",")[2], validate=True)
        self.assertEqual(hashlib.sha256(raw).hexdigest(), result["asset"]["sha256"])
        self.assertEqual(len(raw), result["asset"]["byte_length"])
        self.assertEqual(result["asset"]["quality"], "preview")
        self.assertEqual(result["asset"]["mime_type"], "image/png")
        self.assertEqual(image_path.read_bytes(), png_bytes())
        self.assertNotIn(str(self.account), json.dumps(result))
        self.assertNotIn("resources/", json.dumps(result))

    def test_chunked_preview_has_stable_identity_and_dimension_byte_limits(self):
        image = Image.frombytes("RGB", (1600, 1000), random.Random(301).randbytes(1600 * 1000 * 3))
        stream = io.BytesIO()
        image.save(stream, format="PNG")
        original = stream.getvalue()
        image_path = self.install_image(original)
        request, messages = self.read_peer()
        request["message_id"] = messages[1]["message_id"]
        first = self.await_media(request, limit=8192)
        self.assertEqual(first["status"], "available")
        self.assertLessEqual(max(first["asset"]["width"], first["asset"]["height"]), 1280)
        self.assertLessEqual(first["asset"]["byte_length"], 2 * 1024 * 1024)
        self.assertIsNotNone(first["next_offset"])
        chunks, offset = [first["text"]], first["next_offset"]
        while offset is not None:
            part = self.backend.dispatch("chat.media", {**request, "offset": offset, "limit": 8192})
            self.assertEqual((part["asset_id"], part["asset"], part["total_chars"]),
                             (first["asset_id"], first["asset"], first["total_chars"]))
            self.assertLessEqual(len(part["text"]), 8192)
            chunks.append(part["text"])
            offset = part["next_offset"]
        uri = "".join(chunks)
        self.assertEqual(len(uri), first["total_chars"])
        raw = base64.b64decode(uri.partition(",")[2], validate=True)
        self.assertEqual(hashlib.sha256(raw).hexdigest(), first["asset"]["sha256"])
        self.assertEqual(image_path.read_bytes(), original)

    def test_binding_and_message_membership_rejected_before_any_media_lookup(self):
        self.install_image()
        request, messages = self.read_peer()
        request["message_id"] = messages[1]["message_id"]
        other = next(row for row in self.rows if row["username"] == "other")
        prepared = self.backend.dispatch("chat.prepare_conversation", {**self.params, "conversation_id": other["id"]})
        self.finish(prepared["job"])
        other_message = self.backend.dispatch("chat.messages", {**self.params, "conversation_id": other["id"]})["items"][0]
        cases = [({"account_id": "wrong-account"}, "stale_account"),
                 ({"source_generation": request["source_generation"] - 1}, "stale_source"),
                 ({"cache_revision": "wrong-revision"}, "stale_cache"),
                 ({"message_id": other_message["message_id"]}, "message_not_found")]
        with mock.patch.object(ChatMediaResolver, "resolve", side_effect=AssertionError("no invalid lookup")):
            for changes, code in cases:
                with self.subTest(changes=changes), self.assertRaises(Exception) as captured:
                    self.backend.dispatch("chat.media", {**request, **changes})
                self.assertEqual(getattr(captured.exception, "code", None), code)

    def test_missing_image_can_be_retried_after_normal_local_cache_arrives(self):
        image_path = self.install_image()
        image_path.unlink()
        request, messages = self.read_peer()
        request["message_id"] = messages[1]["message_id"]
        missing = self.await_media(request)
        self.assertEqual((missing["status"], missing["error_code"]), ("missing", "media_file_missing"))
        self.assertFalse(missing["text"])
        image_path.write_bytes(png_bytes())
        self.assertEqual(self.await_media(request, retry=True)["status"], "available")

    def test_text_and_voice_do_not_initiate_image_or_optional_database_lookup(self):
        request, messages = self.read_peer()
        with mock.patch.object(ChatMediaResolver, "resolve", side_effect=AssertionError("no image lookup")):
            for item in (messages[0], messages[2]):
                result = self.backend.dispatch("chat.media", {**request, "message_id": item["message_id"]})
                self.assertEqual(result["status"], "unsupported")
                self.assertFalse(result["text"])

    def test_cancel_and_disconnect_stop_preview_and_remove_connection_temporary_files(self):
        self.install_image()
        request, messages = self.read_peer()
        request["message_id"] = messages[1]["message_id"]
        entered, exited = threading.Event(), threading.Event()

        def waiting(_resolver, _record, _product, cancel=None):
            entered.set()
            try:
                while not cancel.wait(.01):
                    pass
                raise SnapshotCancelled()
            finally:
                exited.set()

        with mock.patch.object(ChatMediaResolver, "resolve", waiting):
            self.backend.dispatch("chat.media", request)
            self.assertTrue(entered.wait(2))
            cancelled = self.backend.dispatch("chat.media.cancel", request)
            self.assertEqual(cancelled["cancelled"], 1)
            self.assertTrue(exited.wait(2))
        session = self.backend._chat_session
        self.backend.disconnect()
        self.assertFalse(session.exists())
        self.assertIsNone(self.backend._chat_media_state)

    def test_v2_preview_uses_selected_pid_and_forgets_image_keys_on_disconnect(self):
        self.install_image(encrypted=True)
        request, messages = self.read_peer()
        request["message_id"] = messages[1]["message_id"]
        providers = []
        actual = chat_image_key.ValidatedImageKeyProvider

        def provider(pid, **kwargs):
            value = actual(pid, **kwargs)
            providers.append(value)
            return value

        with mock.patch.object(chat_image_key, "ValidatedImageKeyProvider", side_effect=provider), \
                mock.patch.object(chat_image_key, "find_image_key", return_value=SYNTHETIC_IMAGE_KEY) as finder, \
                mock.patch.object(chat_image_key, "windows_api", side_effect=AssertionError("no live scan")):
            result = self.await_media(request)
        self.assertEqual(result["status"], "available")
        self.assertEqual(len(providers), 1)
        self.assertEqual(providers[0].pid, 7613)
        finder.assert_called_once()
        self.assertEqual(finder.call_args.args[0], 7613)
        self.assertNotIn(SYNTHETIC_IMAGE_KEY.decode(), json.dumps(result))
        self.backend.disconnect()
        self.assertEqual(providers[0]._keys, [])

    def test_preview_limits_and_retry_flag_are_validated(self):
        request, messages = self.read_peer()
        request["message_id"] = messages[1]["message_id"]
        for changes in ({"limit": 0}, {"limit": 65537}, {"offset": -1}, {"offset": True}, {"retry": "yes"}):
            with self.subTest(changes=changes), self.assertRaises(Exception) as captured:
                self.backend.dispatch("chat.media", {**request, **changes})
            self.assertEqual(getattr(captured.exception, "code", None), "invalid_params")

    def test_sticker_cache_is_verified_and_transparency_survives_preview(self):
        image = Image.new("RGBA", (16, 16), (13, 160, 72, 0))
        image.putpixel((8, 8), (13, 160, 72, 255))
        stream = io.BytesIO()
        image.save(stream, format="PNG")
        payload = stream.getvalue()
        digest = hashlib.md5(payload).hexdigest()
        cache = self.account / "business/emoticon/Persist" / digest[:2] / digest
        cache.parent.mkdir(parents=True)
        cache.write_bytes(payload)
        shard = self.account / "db_storage/message/message_0.db"
        table = "Msg_" + hashlib.md5(b"peer").hexdigest()
        with closing(sqlite3.connect(shard)) as connection:
            connection.execute(f'UPDATE "{table}" SET local_type=47,message_content=?,packed_info_data=NULL WHERE server_id=12',
                               ('<msg><emoji md5="' + digest + '"/></msg>',))
            connection.commit()
        request, messages = self.read_peer()
        result = self.await_media({**request, "message_id": messages[1]["message_id"]})
        self.assertEqual((result["kind"], result["status"]), ("sticker", "available"))
        with Image.open(io.BytesIO(base64.b64decode(result["text"].partition(",")[2]))) as preview:
            self.assertEqual(preview.getpixel((0, 0))[3], 0)
            self.assertEqual(preview.getpixel((8, 8))[3], 255)
        self.assertEqual(cache.read_bytes(), payload)

    def test_preview_queue_is_bounded_and_restoration_is_serial(self):
        shard = self.account / "db_storage/message/message_0.db"
        table = "Msg_" + hashlib.md5(b"peer").hexdigest()
        with closing(sqlite3.connect(shard)) as connection:
            connection.executemany(f'INSERT INTO "{table}"(server_id,local_type,sort_seq,real_sender_id,create_time,message_content) VALUES(?,3,?,1,1794009900,?)',
                                   [(100 + index, 100 + index, '<msg><img/></msg>') for index in range(18)])
            connection.commit()
        request, messages = self.read_peer()
        images = [row for row in messages if row["record"]["base_type"] == 3]
        entered, release = threading.Event(), threading.Event()
        counter_lock = threading.Lock()
        running, maximum, calls = 0, 0, 0

        def paused(_resolver, _record, _product, cancel=None):
            nonlocal running, maximum, calls
            with counter_lock:
                running += 1
                maximum = max(maximum, running)
                calls += 1
            entered.set()
            try:
                while not release.wait(.01):
                    if cancel.is_set():
                        raise SnapshotCancelled()
                return [{"kind": "image", "status": "missing", "error_code": "media_file_missing", "reason": "合成缺图"}]
            finally:
                with counter_lock:
                    running -= 1

        with mock.patch.object(ChatMediaResolver, "resolve", paused):
            first = self.backend.dispatch("chat.media", {**request, "message_id": images[0]["message_id"]})
            self.assertTrue(entered.wait(2))
            results = [first] + [self.backend.dispatch("chat.media", {**request, "message_id": row["message_id"]}) for row in images[1:]]
            self.assertEqual(sum(result.get("queued", False) for result in results), 16)
            self.assertEqual(sum(item["status"] == "loading" for item in self.backend._chat_media_state.items.values()), 16)
            release.set()
            for row in images:
                self.assertEqual(self.await_media({**request, "message_id": row["message_id"]})["status"], "missing")
        self.assertEqual(maximum, 1)
        self.assertEqual(calls, len(images))

    def test_cache_refresh_cancels_old_preview_before_removing_old_revision(self):
        self.install_image()
        request, messages = self.read_peer()
        request["message_id"] = messages[1]["message_id"]
        entered, exited = threading.Event(), threading.Event()

        def waiting(_resolver, _record, _product, cancel=None):
            entered.set()
            try:
                while not cancel.wait(.01):
                    pass
                raise SnapshotCancelled()
            finally:
                exited.set()

        with mock.patch.object(ChatMediaResolver, "resolve", waiting):
            self.backend.dispatch("chat.media", request)
            self.assertTrue(entered.wait(2))
            old_state, old_root = self.backend._chat_media_state, self.backend._chat_revision.root
            refreshed = self.finish(self.backend.dispatch("chat.prepare_cache", {**self.binding, "load_mode": "on_demand"}))
            self.assertTrue(exited.wait(2))
        self.assertNotEqual(refreshed["result"]["cache_revision"], request["cache_revision"])
        self.assertFalse(old_root.exists())
        self.assertFalse(old_state.thread.is_alive())
        self.assertIsNone(self.backend._chat_media_state)
        with self.assertRaises(Exception) as captured:
            self.backend.dispatch("chat.media", request)
        self.assertEqual(getattr(captured.exception, "code", None), "stale_cache")

    def test_media_database_reuses_existing_persistent_bytes_without_global_service_progress(self):
        image_path = self.install_image()
        hardlink = self.account / "db_storage/hardlink/hardlink.db"
        hardlink.parent.mkdir(parents=True)
        with closing(sqlite3.connect(hardlink)) as connection:
            connection.execute("CREATE TABLE dir2id(username TEXT)")
            connection.executemany("INSERT INTO dir2id(username) VALUES(?)", [(hashlib.md5(b"peer").hexdigest(),), ("2026-11",)])
            connection.execute("CREATE TABLE image_hardlink_info_v4(md5 TEXT,file_name TEXT,dir1 INTEGER,dir2 INTEGER)")
            connection.execute("INSERT INTO image_hardlink_info_v4 VALUES(?,?,1,2)", (hashlib.md5(image_path.read_bytes()).hexdigest(), image_path.name))
            connection.commit()
        self.backend._service.open(hardlink)
        request, messages = self.read_peer()
        previous_events = list(self.events)
        with mock.patch.object(self.backend._service, "open", side_effect=AssertionError("preview cannot mutate global decoder")), \
                mock.patch("decrypt_service.DecryptService.open", side_effect=AssertionError("existing persistent bytes need no decryption")):
            result = self.await_media({**request, "message_id": messages[1]["message_id"]})
        self.assertEqual(result["status"], "available")
        self.assertEqual(self.events, previous_events)


if __name__ == "__main__":
    unittest.main()
