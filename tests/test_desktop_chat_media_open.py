"""Native opening uses synthetic accounts; Python only returns owned files."""
from __future__ import annotations

import base64
from contextlib import closing
import hashlib
import io
import os
from pathlib import Path
import sqlite3
import sys
import threading
import time
import unittest
from unittest import mock
import wave

from PIL import Image

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))
sys.path.insert(0, str(APP / "backend"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import chat_media
import desktop_chat
from chat_media import ChatMediaResolver
from chat_media_open import BoundedOpenResolver
from sns_snapshot import SnapshotCancelled
from test_contact_export import png_bytes
import test_desktop_chat_media as media_fixture
import test_desktop_chat_media_preview as preview_fixture


class DesktopChatMediaOpenTests(unittest.TestCase):
    setUp = media_fixture.DesktopChatMediaTests.setUp
    finish = media_fixture.DesktopChatMediaTests.finish
    prepare = media_fixture.DesktopChatMediaTests.prepare
    read_peer = preview_fixture.DesktopChatMediaPreviewTests.read_peer
    install_image = preview_fixture.DesktopChatMediaPreviewTests.install_image
    await_media = preview_fixture.DesktopChatMediaPreviewTests.await_media

    def await_open(self, request, **extra):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            result = self.backend.dispatch("chat.media.open", {**request, **extra})
            if result["status"] != "loading":
                return result
            time.sleep(.01)
        self.fail("synthetic native open timed out")

    def change_message(self, identifier, kind, content):
        shard = self.account / "db_storage/message/message_0.db"
        table = "Msg_" + hashlib.md5(b"peer").hexdigest()
        with closing(sqlite3.connect(shard)) as connection:
            connection.execute(f'UPDATE "{table}" SET local_type=?,message_content=?,packed_info_data=NULL WHERE server_id=?',
                               (kind, content, identifier))
            connection.commit()

    def install_file(self, payload, filename="synthetic.pdf", identifier=12):
        path = self.account / "msg/file/2026-11" / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        digest = hashlib.md5(payload).hexdigest()
        self.change_message(identifier, 49, '<msg><appmsg><type>6</type><title>' + filename + '</title>'
            '<appattach><filename>' + filename + '</filename><filemd5>' + digest + '</filemd5>'
            '<fileext>' + path.suffix[1:] + '</fileext></appattach></appmsg></msg>')
        return path

    def item_request(self, request, messages, index=1):
        return {**request, "message_id": messages[index]["message_id"]}

    def test_async_image_binding_owned_bytes_and_zero_database_polling(self):
        original = self.install_image()
        request, messages = self.read_peer()
        request = self.item_request(request, messages)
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
            first = self.backend.dispatch("chat.media.open", request)
            self.assertLess(time.monotonic() - started, .25)
            self.assertEqual((first["status"], first["operation"], first["path"]), ("loading", "open", ""))
            self.assertTrue(first["queued"])
            self.assertTrue(entered.wait(2))
            self.assertEqual(self.backend.dispatch("chat.messages", request)["items"], messages)
            self.backend._require_idle()
            release.set()
            result = self.await_open(request)
        self.assertEqual((result["status"], result["kind"]), ("available", "image"))
        for field in ("account_id", "source_generation", "cache_revision", "conversation_id", "message_id"):
            self.assertEqual(result[field], request[field])
        path = Path(result["path"])
        self.assertTrue(path.is_absolute())
        self.assertTrue(path.is_relative_to(self.backend._chat_media_state.root))
        self.assertEqual(path.read_bytes(), original.read_bytes())
        self.assertEqual(result["asset"], {"mime_type": "image/png", "byte_length": len(png_bytes()),
            "sha256": hashlib.sha256(png_bytes()).hexdigest(), "animated": False})
        cache = self.backend._chat_revision.cache
        with mock.patch.object(cache, "record", side_effect=AssertionError("poll must not read messages")), \
                mock.patch.object(cache, "conversation", side_effect=AssertionError("poll must not read catalog")), \
                mock.patch.object(ChatMediaResolver, "resolve", side_effect=AssertionError("poll must not recover media")):
            for _ in range(3):
                self.assertEqual(self.backend.dispatch("chat.media.open", request), result)
        self.backend.disconnect()
        self.assertFalse(path.exists())
        self.assertTrue(original.exists())

    def test_animated_gif_preserves_frames_and_is_independent_of_png_preview(self):
        stream = io.BytesIO()
        Image.new("RGB", (16, 16), "red").save(stream, format="GIF", save_all=True,
            append_images=[Image.new("RGB", (16, 16), "blue")], duration=120, loop=0)
        payload = stream.getvalue()
        digest = hashlib.md5(payload).hexdigest()
        original = self.account / "business/emoticon/Persist" / digest[:2] / digest
        original.parent.mkdir(parents=True)
        original.write_bytes(payload)
        self.change_message(12, 47, '<msg><emoji md5="' + digest + '"/></msg>')
        request, messages = self.read_peer()
        request = self.item_request(request, messages)
        preview = self.await_media(request)
        result = self.await_open(request)
        self.assertEqual((result["status"], result["kind"], result["asset"]["animated"]), ("available", "sticker", True))
        self.assertEqual(result["asset"]["mime_type"], "image/gif")
        self.assertEqual(Path(result["path"]).read_bytes(), payload)
        with Image.open(result["path"]) as opened:
            self.assertEqual(opened.n_frames, 2)
        with Image.open(io.BytesIO(base64.b64decode(preview["text"].partition(",")[2]))) as opened:
            self.assertEqual((opened.format, getattr(opened, "n_frames", 1)), ("PNG", 1))
        state = self.backend._chat_media_state
        key = request["conversation_id"], request["message_id"]
        self.assertIn(key, state.items)
        self.assertIn(key, state.open_items)
        self.assertEqual(self.backend.dispatch("chat.media", request), preview)
        self.assertEqual(original.read_bytes(), payload)

    def test_voice_restores_playable_wav_and_retains_only_selected_bytes(self):
        request, messages = self.read_peer()
        result = self.await_open(self.item_request(request, messages, 2))
        self.assertEqual((result["status"], result["kind"], result["asset"]["mime_type"]),
                         ("available", "voice", "audio/wav"))
        with wave.open(result["path"], "rb") as opened:
            self.assertEqual(opened.getnframes(), 24000)
        state = self.backend._chat_media_state
        product = Path(next(iter(state.open_items.values()))["product"])
        self.assertEqual([path.suffix for path in (product / "resources/voice").iterdir()], [".wav"])
        with closing(sqlite3.connect(self.voice)) as connection:
            self.assertEqual(connection.execute("SELECT voice_data FROM VoiceInfo").fetchone()[0], self.silk)

    def test_video_and_type6_file_copy_original_playable_content(self):
        video = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isomsynthetic-video"
        digest = hashlib.md5(video).hexdigest()
        video_path = self.account / "msg/video/2026-11" / (digest + ".mp4")
        video_path.parent.mkdir(parents=True)
        video_path.write_bytes(video)
        self.change_message(11, 43, '<msg><videomsg md5="' + digest + '"/></msg>')
        file_bytes = b"%PDF-1.4\nsynthetic native opening\n%%EOF"
        source = self.install_file(file_bytes)
        request, messages = self.read_peer()
        for index, kind, mime, payload in ((0, "video", "video/mp4", video),
                                          (1, "file", "application/pdf", file_bytes)):
            with self.subTest(kind=kind):
                result = self.await_open(self.item_request(request, messages, index))
                self.assertEqual((result["status"], result["kind"]), ("available", kind), result)
                self.assertEqual(result["asset"]["mime_type"], mime)
                self.assertEqual(Path(result["path"]).read_bytes(), payload)
        self.assertEqual(source.read_bytes(), file_bytes)
        self.assertEqual(video_path.read_bytes(), video)

    def test_text_link_and_mini_program_do_not_resolve_media(self):
        self.change_message(12, 49, '<msg><appmsg><type>5</type><title>合成链接</title><url>https://example.invalid</url></appmsg></msg>')
        self.change_message(13, 49, '<msg><appmsg><type>33</type><title>合成小程序</title></appmsg></msg>')
        request, messages = self.read_peer()
        with mock.patch.object(ChatMediaResolver, "resolve", side_effect=AssertionError("unsupported message must not look up media")):
            for message in messages:
                result = self.backend.dispatch("chat.media.open", {**request, "message_id": message["message_id"]})
                self.assertEqual((result["status"], result["path"], result["error_code"]),
                                 ("unsupported", "", "media_open_unsupported"))
        self.assertIsNone(self.backend._chat_media_state)

    def test_account_source_revision_and_cross_conversation_membership_are_checked(self):
        self.install_image()
        request, messages = self.read_peer()
        request = self.item_request(request, messages)
        self.assertEqual(self.await_open(request)["status"], "available")
        other = next(row for row in self.rows if row["username"] == "other")
        prepared = self.backend.dispatch("chat.prepare_conversation", {**self.params, "conversation_id": other["id"]})
        self.finish(prepared["job"])
        other_message = self.backend.dispatch("chat.messages", {**self.params, "conversation_id": other["id"]})["items"][0]
        cases = (({"account_id": "wrong-account"}, "stale_account"),
                 ({"source_generation": request["source_generation"] - 1}, "stale_source"),
                 ({"cache_revision": "wrong-revision"}, "stale_cache"),
                 ({"message_id": other_message["message_id"]}, "message_not_found"),
                 ({"conversation_id": other["id"]}, "message_not_found"))
        with mock.patch.object(ChatMediaResolver, "resolve", side_effect=AssertionError("no stale lookup")):
            for changes, code in cases:
                with self.subTest(changes=changes), self.assertRaises(Exception) as captured:
                    self.backend.dispatch("chat.media.open", {**request, **changes})
                self.assertEqual(getattr(captured.exception, "code", None), code)

    def test_missing_media_retry_refreshes_local_catalog(self):
        source = self.install_image()
        source.unlink()
        request, messages = self.read_peer()
        request = self.item_request(request, messages)
        self.assertEqual(self.await_open(request)["status"], "missing")
        source.write_bytes(png_bytes())
        self.assertEqual(self.await_open(request)["status"], "missing")
        self.assertEqual(self.await_open(request, retry=True)["status"], "available")

    def test_cancel_operation_isolated_and_default_cancels_both(self):
        self.install_image()
        request, messages = self.read_peer()
        request = self.item_request(request, messages)
        entered, release = threading.Event(), threading.Event()

        def paused(_resolver, _record, _product, cancel=None):
            entered.set()
            while not release.wait(.01):
                if cancel.is_set():
                    raise SnapshotCancelled()
            return [{"kind": "image", "status": "missing", "error_code": "media_file_missing"}]

        key = request["conversation_id"], request["message_id"]
        with mock.patch.object(ChatMediaResolver, "resolve", paused):
            self.backend.dispatch("chat.media", request)
            self.assertTrue(entered.wait(2))
            self.backend.dispatch("chat.media.open", request)
            state = self.backend._chat_media_state
            self.assertEqual(self.backend.dispatch("chat.media.cancel", {**request, "operation": "open"})["cancelled"], 1)
            self.assertFalse(state.items[key]["cancel"].is_set())
            self.assertTrue(state.open_items[key]["cancel"].is_set())
            release.set()
            state.thread.join(.1)
            deadline = time.monotonic() + 2
            while state.open_items[key]["status"] == "loading" and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertEqual(state.open_items[key]["status"], "cancelled")
            release.clear()
            entered.clear()
            self.backend.dispatch("chat.media", {**request, "retry": True})
            self.assertTrue(entered.wait(2))
            self.backend.dispatch("chat.media.open", request)
            self.assertEqual(self.backend.dispatch("chat.media.cancel", request)["cancelled"], 2)
            self.assertTrue(state.items[key]["cancel"].is_set())
            self.assertTrue(state.open_items[key]["cancel"].is_set())
            release.set()
        self.backend.disconnect()
        self.assertFalse(state.root.exists())

    def test_cancel_after_file_commit_does_not_publish_or_retain_a_path(self):
        self.install_image()
        request, messages = self.read_peer()
        request = self.item_request(request, messages)
        from chat_media_open import commit_product
        entered, release = threading.Event(), threading.Event()

        def paused(*args, **kwargs):
            result = commit_product(*args, **kwargs)
            entered.set()
            release.wait(2)
            return result

        with mock.patch("chat_media_open.commit_product", paused):
            self.backend.dispatch("chat.media.open", request)
            self.assertTrue(entered.wait(2))
            self.assertEqual(self.backend.dispatch("chat.media.cancel", {**request, "operation": "open"})["cancelled"], 1)
            state = self.backend._chat_media_state
            release.set()
            deadline = time.monotonic() + 2
            key = request["conversation_id"], request["message_id"]
            while state.open_items[key]["status"] == "loading" and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertEqual(state.open_items[key]["status"], "cancelled")
            self.assertFalse(state.open_items[key].get("path"))
            self.assertFalse(list(state.root.glob("request-*")))

    def test_preview_cancel_leaves_queued_open_and_shared_resolver_available(self):
        self.install_image()
        request, messages = self.read_peer()
        request = self.item_request(request, messages)
        entered = threading.Event()
        actual = ChatMediaResolver.resolve
        created = []
        actual_init = BoundedOpenResolver.__init__

        def initialize(resolver, *args, **kwargs):
            created.append(resolver)
            actual_init(resolver, *args, **kwargs)

        def paused(resolver, record, product, cancel=None):
            if not resolver.open_limits:
                entered.set()
                while not cancel.wait(.01):
                    pass
                raise SnapshotCancelled()
            return actual(resolver, record, product, cancel)

        with mock.patch.object(BoundedOpenResolver, "__init__", initialize), \
                mock.patch.object(ChatMediaResolver, "resolve", paused):
            self.backend.dispatch("chat.media", request)
            self.assertTrue(entered.wait(2))
            self.backend.dispatch("chat.media.open", request)
            self.assertEqual(self.backend.dispatch("chat.media.cancel", {**request, "operation": "preview"})["cancelled"], 1)
            result = self.await_open(request)
        self.assertEqual(result["status"], "available")
        self.assertEqual(len(created), 1)
        self.assertEqual(Path(result["path"]).read_bytes(), png_bytes())
        self.assertFalse(list(self.backend._chat_media_state.root.glob("request-*/*/*.tmp")))

    def test_preview_and_open_share_pending_bound_and_serial_restoration(self):
        shard = self.account / "db_storage/message/message_0.db"
        table = "Msg_" + hashlib.md5(b"peer").hexdigest()
        with closing(sqlite3.connect(shard)) as connection:
            connection.executemany(f'INSERT INTO "{table}"(server_id,local_type,sort_seq,real_sender_id,create_time,message_content) VALUES(?,3,?,1,1794009900,?)',
                [(100 + index, 100 + index, '<msg><img/></msg>') for index in range(18)])
            connection.commit()
        request, messages = self.read_peer()
        images = [message for message in messages if message["record"]["base_type"] == 3]
        operations = [("chat.media.open" if index % 2 else "chat.media", {**request, "message_id": message["message_id"]})
                      for index, message in enumerate(images)]
        entered, release = threading.Event(), threading.Event()
        running, maximum, calls = 0, 0, 0

        def paused(_resolver, _record, _product, cancel=None):
            nonlocal running, maximum, calls
            running += 1
            maximum = max(maximum, running)
            calls += 1
            entered.set()
            try:
                while not release.wait(.01):
                    if cancel.is_set():
                        raise SnapshotCancelled()
                return [{"kind": "image", "status": "missing", "error_code": "media_file_missing"}]
            finally:
                running -= 1

        with mock.patch.object(ChatMediaResolver, "resolve", paused):
            method, params = operations[0]
            results = [self.backend.dispatch(method, params)]
            self.assertTrue(entered.wait(2))
            results.extend(self.backend.dispatch(method, params) for method, params in operations[1:])
            self.assertEqual(sum(result.get("queued", False) for result in results), 16)
            self.assertEqual(self.backend._chat_media_pending(self.backend._chat_media_state), 16)
            release.set()
            for method, params in operations:
                result = self.await_open(params) if method == "chat.media.open" else self.await_media(params)
                self.assertEqual(result["status"], "missing")
        self.assertEqual((maximum, calls), (1, len(operations)))

    def test_item_and_byte_lru_eviction_remove_exact_owned_product(self):
        self.install_image(server_id=11)
        self.install_image(server_id=12)
        self.install_image(server_id=13)
        request, messages = self.read_peer()
        with mock.patch.object(desktop_chat, "MAX_MEDIA_OPEN_ITEMS", 2), \
                mock.patch.object(desktop_chat, "MAX_MEDIA_OPEN_CACHE_BYTES", len(png_bytes()) * 2):
            first = self.await_open(self.item_request(request, messages, 0))
            second = self.await_open(self.item_request(request, messages, 1))
            self.assertEqual(self.backend.dispatch("chat.media.open", self.item_request(request, messages, 0)), first)
            third = self.await_open(self.item_request(request, messages, 2))
            self.assertEqual(third["status"], "available")
            self.assertTrue(Path(first["path"]).exists())
            self.assertFalse(Path(second["path"]).exists())
            state = self.backend._chat_media_state
            self.assertEqual(len(state.open_items), 2)
            self.assertEqual(len(list(state.root.glob("request-*"))), 2)
            with mock.patch.object(desktop_chat, "MAX_MEDIA_OPEN_CACHE_BYTES", len(png_bytes())):
                result = self.await_open(self.item_request(request, messages, 1))
                self.assertEqual(result["status"], "available")
                self.assertEqual(len(state.open_items), 1)
                self.assertEqual(len(list(state.root.glob("request-*"))), 1)

    def test_oversize_file_is_explicit_error_without_residual_resources(self):
        source = self.install_file(b"synthetic ordinary attachment" * 20, filename="synthetic.bin")
        request, messages = self.read_peer()
        with mock.patch.object(desktop_chat, "MAX_MEDIA_OPEN_BYTES", 64):
            result = self.await_open(self.item_request(request, messages))
        self.assertEqual((result["status"], result["error_code"], result["path"]), ("error", "media_open_limit", ""))
        self.assertIn("请导出后查看", result["reason"])
        self.assertFalse(list(self.backend._chat_media_state.root.glob("request-*")))
        self.assertTrue(source.exists())
        self.assertEqual(chat_media.MAX_STREAM_BYTES, 2 * 1024 * 1024 * 1024)

    def test_unknown_nested_content_blocks_poll_new_open_and_disconnect_and_is_preserved(self):
        self.install_image()
        request, messages = self.read_peer()
        image_request = self.item_request(request, messages)
        result = self.await_open(image_request)
        state, session = self.backend._chat_media_state, self.backend._chat_session
        unknown = Path(result["path"]).parent / "user-added.txt"
        unknown.write_text("preserve synthetic scene", "utf-8")
        try:
            poll = self.backend.dispatch("chat.media.open", image_request)
            self.assertEqual((poll["status"], poll["path"], poll["error_code"]), ("error", "", "media_open_changed"))
            before = list(state.root.glob("request-*"))
            with mock.patch.object(ChatMediaResolver, "resolve", side_effect=AssertionError("blocked cache must not accumulate")):
                blocked = self.backend.dispatch("chat.media.open", self.item_request(request, messages, 2))
                self.assertEqual(blocked["error_code"], "media_open_cleanup_failed")
            self.assertEqual(list(state.root.glob("request-*")), before)
            with self.assertRaises(Exception):
                self.backend.disconnect()
            self.assertTrue(session.exists())
            self.assertEqual(unknown.read_text("utf-8"), "preserve synthetic scene")
            self.assertTrue(Path(result["path"]).exists())
        finally:
            unknown.unlink()
            self.backend.disconnect()
        self.assertFalse(session.exists())

    def test_modified_file_is_never_returned_or_deleted_on_disconnect(self):
        self.install_image()
        request, messages = self.read_peer()
        request = self.item_request(request, messages)
        result = self.await_open(request)
        path, session = Path(result["path"]), self.backend._chat_session
        original = path.read_bytes()
        path.write_bytes(b"synthetic modified content")
        try:
            poll = self.backend.dispatch("chat.media.open", request)
            self.assertEqual((poll["status"], poll["path"]), ("error", ""))
            with self.assertRaises(Exception):
                self.backend.disconnect()
            self.assertEqual(path.read_bytes(), b"synthetic modified content")
            self.assertTrue(session.exists())
        finally:
            path.write_bytes(original)
            self.backend.disconnect()

    def test_same_size_edit_with_restored_mtime_is_rejected_by_final_file_hash(self):
        self.install_image()
        request, messages = self.read_peer()
        request = self.item_request(request, messages)
        result = self.await_open(request)
        path = Path(result["path"])
        original, before = path.read_bytes(), path.stat()
        modified = original[:-1] + bytes([original[-1] ^ 1])
        path.write_bytes(modified)
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        state = self.backend._chat_media_state
        key = request["conversation_id"], request["message_id"]
        # Simulate the Windows creation-time signature even on hosts whose
        # ctime changes on edit; only the expected SHA256 can catch this edit.
        from chat_media_open import signature
        state.open_items[key]["file_signature"] = signature(path.stat())
        try:
            cache = self.backend._chat_revision.cache
            with mock.patch.object(cache, "_connect", side_effect=AssertionError("final hash must use no DB")):
                poll = self.backend.dispatch("chat.media.open", request)
            self.assertEqual((poll["status"], poll["error_code"], poll["path"]), ("error", "media_open_changed", ""))
            with self.assertRaises(Exception):
                self.backend.disconnect()
            self.assertEqual(path.read_bytes(), modified)
        finally:
            path.write_bytes(original)
            self.backend.disconnect()

    def test_locked_player_file_blocks_eviction_and_cleanup_without_losing_owner(self):
        self.install_image(server_id=11)
        self.install_image(server_id=12)
        request, messages = self.read_peer()
        first = self.await_open(self.item_request(request, messages, 0))
        path = Path(first["path"])
        state, session = self.backend._chat_media_state, self.backend._chat_session
        product = path.parent.parent.parent
        actual_unlink = Path.unlink

        def locked(candidate, *args, **kwargs):
            if candidate == path:
                raise PermissionError("synthetic associated player lock")
            return actual_unlink(candidate, *args, **kwargs)

        with mock.patch.object(Path, "unlink", locked), mock.patch.object(desktop_chat, "MAX_MEDIA_OPEN_ITEMS", 1):
            blocked = self.backend.dispatch("chat.media.open", self.item_request(request, messages))
            self.assertEqual((blocked["status"], blocked["error_code"]), ("error", "media_open_cleanup_failed"))
            self.assertEqual(len(list(state.root.glob("request-*"))), 1)
            with self.assertRaises(PermissionError):
                self.backend.disconnect()
            self.assertTrue(path.exists())
            self.assertTrue((product / "owner.json").exists())
            self.assertTrue((product / ".media-open-product.json").exists())
            self.assertTrue(session.exists())
        self.backend.disconnect()
        self.assertFalse(session.exists())

    def test_modified_owner_marker_is_preserved_and_never_authorizes_a_path(self):
        self.install_image()
        request, messages = self.read_peer()
        request = self.item_request(request, messages)
        result = self.await_open(request)
        owner = Path(result["path"]).parent.parent.parent / "owner.json"
        original = owner.read_bytes()
        owner.write_text('{"kind":"' + desktop_chat.MEDIA_OPEN_KIND + '","unknown":true}', "utf-8")
        try:
            poll = self.backend.dispatch("chat.media.open", request)
            self.assertEqual((poll["status"], poll["path"]), ("error", ""))
            with self.assertRaises(Exception):
                self.backend.disconnect()
            self.assertIn('"unknown":true', owner.read_text("utf-8"))
        finally:
            owner.write_bytes(original)
            self.backend.disconnect()

    def test_cache_refresh_cancels_open_and_removes_only_old_revision_products(self):
        self.install_image()
        request, messages = self.read_peer()
        request = self.item_request(request, messages)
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
            self.backend.dispatch("chat.media.open", request)
            self.assertTrue(entered.wait(2))
            state, revision_root = self.backend._chat_media_state, self.backend._chat_revision.root
            refreshed = self.finish(self.backend.dispatch("chat.prepare_cache", {**self.binding, "load_mode": "on_demand"}))
            self.assertTrue(exited.wait(2))
        self.assertFalse(state.thread.is_alive())
        self.assertFalse(revision_root.exists())
        self.assertIsNone(self.backend._chat_media_state)
        self.assertNotEqual(refreshed["result"]["cache_revision"], request["cache_revision"])
        with self.assertRaises(Exception) as captured:
            self.backend.dispatch("chat.media.open", request)
        self.assertEqual(getattr(captured.exception, "code", None), "stale_cache")

    def test_retry_and_cancel_operation_parameters_are_strict(self):
        request, messages = self.read_peer()
        request = self.item_request(request, messages)
        for method, changes in (("chat.media.open", {"retry": "yes"}),
                                ("chat.media.cancel", {"operation": "invalid"}),
                                ("chat.media.cancel", {"operation": []})):
            with self.subTest(changes=changes), self.assertRaises(Exception) as captured:
                self.backend.dispatch(method, {**request, **changes})
            self.assertEqual(getattr(captured.exception, "code", None), "invalid_params")


class BoundedOpenStreamTests(unittest.TestCase):
    def test_growing_source_is_rejected_before_writing_beyond_file_limit(self):
        import tempfile
        with tempfile.TemporaryDirectory(prefix="native-open-stream-synthetic-") as temporary:
            root = Path(temporary)
            account, product = root / "account", root / "product"
            account.mkdir()
            product.mkdir()
            source = account / "synthetic.bin"
            source.write_bytes(b"s" * 256)
            resolver = BoundedOpenResolver(account, lambda path, **kwargs: path, file_limit=512, stage_limit=512)
            resolver.open_limits = True
            resolver._created_paths, resolver._created_directories = [], []
            actual_open = Path.open
            supplied = io.BytesIO(b"s" * 1024)

            def opening(candidate, *args, **kwargs):
                return supplied if candidate == source and args == ("rb",) else actual_open(candidate, *args, **kwargs)

            with mock.patch.object(Path, "open", opening), self.assertRaises(chat_media.SourceUnavailable) as captured:
                resolver._copy(product, "files", source, "bin", None, None)
            self.assertEqual(captured.exception.code, "media_open_limit")
            self.assertFalse(list(product.rglob("*.tmp")))
            self.assertEqual(resolver._created_paths, [])
            resolver.close()


if __name__ == "__main__":
    unittest.main()
