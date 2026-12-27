"""Preview state reuses proven message membership within one bound revision."""
from __future__ import annotations

from pathlib import Path
import sys
import threading
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from chat_media import ChatMediaResolver
from sns_snapshot import SnapshotCancelled
import test_desktop_chat_media_preview as fixture


class DesktopMediaCacheTests(unittest.TestCase):
    setUp = fixture.DesktopChatMediaPreviewTests.setUp
    finish = fixture.DesktopChatMediaPreviewTests.finish
    prepare = fixture.DesktopChatMediaPreviewTests.prepare
    install_image = fixture.DesktopChatMediaPreviewTests.install_image
    read_peer = fixture.DesktopChatMediaPreviewTests.read_peer
    await_media = fixture.DesktopChatMediaPreviewTests.await_media

    def test_loading_polls_and_available_chunks_do_not_reopen_message_database(self):
        self.install_image()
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
            self.assertEqual(self.backend.dispatch("chat.media", request)["status"], "loading")
            self.assertTrue(entered.wait(2))
            cache = self.backend._chat_revision.cache
            try:
                with mock.patch.object(cache, "_connect", side_effect=AssertionError("preview polls must reuse state")):
                    for _ in range(20):
                        self.assertEqual(self.backend.dispatch("chat.media", request)["status"], "loading")
            finally:
                release.set()
            result = self.await_media(request, limit=32)
        self.assertEqual(result["status"], "available")
        self.assertIsNotNone(result["next_offset"])
        chunks = [result["text"]]
        with mock.patch.object(cache, "_connect", side_effect=AssertionError("preview chunks must reuse state")):
            offset = result["next_offset"]
            while offset is not None:
                chunk = self.backend.dispatch("chat.media", {**request, "offset": offset, "limit": 32})
                chunks.append(chunk["text"])
                offset = chunk["next_offset"]
        self.assertEqual(len("".join(chunks)), result["total_chars"])

    def test_cached_media_still_rejects_different_messages_and_stale_bindings(self):
        self.install_image()
        request, messages = self.read_peer()
        request["message_id"] = messages[1]["message_id"]
        self.assertEqual(self.await_media(request)["status"], "available")
        for changes, code in (({"message_id": "missing-synthetic-id"}, "message_not_found"),
                              ({"conversation_id": "chat:missing-synthetic"}, "conversation_not_found"),
                              ({"cache_revision": "stale-synthetic"}, "stale_cache"),
                              ({"source_generation": request["source_generation"] - 1}, "stale_source")):
            with self.subTest(changes=changes), self.assertRaises(Exception) as captured:
                self.backend.dispatch("chat.media", {**request, **changes})
            self.assertEqual(getattr(captured.exception, "code", None), code)

    def test_disconnect_removes_media_catalog_owned_by_the_preview_worker(self):
        self.install_image()
        request, messages = self.read_peer()
        self.assertEqual(self.await_media({**request, "message_id": messages[1]["message_id"]})["status"], "available")
        state = self.backend._chat_media_state
        catalogs = list(state.root.glob(".chat-media-index-*"))
        self.assertEqual(len(catalogs), 1)
        self.backend.disconnect()
        self.assertFalse(state.thread.is_alive())
        self.assertFalse(state.root.exists())
        self.assertTrue(all(not path.exists() for path in catalogs))


if __name__ == "__main__":
    unittest.main()
