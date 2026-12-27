"""Synthetic merged-forward associations, local recovery and transaction QA."""
from __future__ import annotations

import copy
from contextlib import closing
import hashlib
import html
import io
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest import mock
import wave

APP_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP_DIR))
sys.path.insert(0, str(APP_DIR / "backend"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import chat_content
import chat_forward_media
import chat_media
import chat_voice
from sns_snapshot import SnapshotCancelled
from test_chat_media import make_provider, valid_png_bytes


def item(datatype, body="", **attributes):
    attrs = " ".join(f'{key}="{html.escape(value, quote=True)}"' for key, value in attributes.items())
    return f'<dataitem datatype="{datatype}" {attrs}>{body}</dataitem>'


def forward_xml(items):
    return '<msg><appmsg><type>19</type><title>测试合集</title><recorditem>' + html.escape(
        '<recordinfo><datalist>' + items + '</datalist></recordinfo>') + '</recorditem></appmsg></msg>'


def record(items, **extra):
    raw = forward_xml(items)
    return {"base_type": 49, "content": raw, **chat_content.parse_message_content(raw, 49), **extra}


def wav_bytes():
    output = io.BytesIO()
    with wave.open(output, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(8000)
        audio.writeframes(b"\0\0" * 80)
    return output.getvalue()


class ForwardMediaTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.account = self.root / "account"
        self.product = self.root / "product"
        self.product.mkdir()
        self.resolver = chat_media.ChatMediaResolver(self.account, make_provider(self.root / "snapshots"))

    def tearDown(self):
        self.resolver.close()
        self.temporary.cleanup()

    def cache(self, relative, data):
        path = self.account / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def voice(self, identifier, payload):
        db = self.account / "db_storage/message/media_0.db"
        db.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(db)) as connection:
            connection.execute("CREATE TABLE VoiceInfo (message_svr_id INTEGER, voice_data BLOB)")
            connection.execute("INSERT INTO VoiceInfo VALUES (?,?)", (identifier, payload))
            connection.commit()

    def test_image_full_checksum_recovers_original_conversation_cache(self):
        png = valid_png_bytes()
        md5 = hashlib.md5(png).hexdigest()
        self.cache(f"msg/attach/original/2026-11/Img/{md5}.dat", png)
        source = record(item(2, f'<fullmd5>{md5}</fullmd5><cdn_datakey>synthetic-key</cdn_datakey>'),
                        conversation_username="different_forward_recipient", server_id="999")
        before = copy.deepcopy(source)
        asset, = self.resolver.resolve(source, self.product)
        self.assertEqual((asset["kind"], asset["status"], asset["forward_item_path"]), ("image", "available", [0]))
        self.assertEqual((self.product / asset["path"]).read_bytes(), png)
        self.assertEqual(asset["quality"], "full_image")
        self.assertEqual(source, before)
        self.assertNotIn(md5, str(source["content_fields"]))
        self.assertNotIn("synthetic-key", str(source["content_fields"]))
        self.assertNotIn("synthetic-key", str(asset))

    def test_nested_forward_paths_follow_display_indices(self):
        png = valid_png_bytes()
        md5 = hashlib.md5(png).hexdigest()
        self.cache(f"msg/attach/old/month/Img/{md5}.png", png)
        nested = '<recordinfo><datalist>' + item(1, '<datadesc>文字</datadesc>') + item(2, f'<fullmd5>{md5}</fullmd5>') + '</datalist></recordinfo>'
        source = record(item(1, '<datadesc>外层文字</datadesc>') + item(17, '<recordxml>' + html.escape(html.escape(nested)) + '</recordxml>'))
        asset, = self.resolver.resolve(source, self.product)
        self.assertEqual(asset["status"], "available")
        self.assertEqual(asset["forward_item_path"], [1, 1])

    def test_forward_inside_embedded_appmsg_recovers(self):
        png = valid_png_bytes()
        md5 = hashlib.md5(png).hexdigest()
        self.cache(f"msg/attach/old/month/Img/{md5}.png", png)
        source = record(item(17, '<datadesc>' + html.escape(forward_xml(item(2, f'<fullmd5>{md5}</fullmd5>'))) + '</datadesc>'))
        asset, = self.resolver.resolve(source, self.product)
        self.assertEqual((asset["status"], asset["forward_item_path"]), ("available", [0, 0]))

    def test_explicit_voice_original_id_recovers_wav(self):
        payload = wav_bytes()
        self.voice(42, payload)
        source = record(item(3, '<fromnewmsgid>42</fromnewmsgid>'), server_id="99")
        asset, = self.resolver.resolve(source, self.product)
        self.assertEqual((asset["kind"], asset["status"], asset["forward_item_path"]), ("voice", "available", [0]))
        self.assertEqual((self.product / asset["path"]).read_bytes(), payload)

    def test_forward_voice_preserves_silk_and_playable_wav(self):
        payload = chat_voice.synthetic_silk_fixture()
        self.voice(42, payload)
        asset, = self.resolver.resolve(record(item(3, '<fromnewmsgid>42</fromnewmsgid>')), self.product)
        self.assertEqual(asset["status"], "available")
        self.assertEqual((self.product / asset["original_path"]).read_bytes(), payload)
        self.assertTrue((self.product / asset["path"]).read_bytes().startswith(b"RIFF"))

    def test_forward_video_requires_matching_full_content(self):
        video = b"\0\0\0\x18ftypmp42" + b"synthetic-video" * 4
        md5 = hashlib.md5(video).hexdigest()
        self.cache(f"msg/video/old/{md5}.mp4", video)
        asset, = self.resolver.resolve(record(item(4, f'<fullmd5>{md5}</fullmd5>')), self.product)
        self.assertEqual((asset["kind"], asset["status"], asset["mime_type"]), ("video", "available", "video/mp4"))
        self.assertEqual((self.product / asset["path"]).read_bytes(), video)
        self.cache("msg/video/old/wrong.mp4", video)
        self.resolver.refresh_sources()
        asset, = self.resolver.resolve(record(item(4, '<filename>wrong.mp4</filename><fullmd5>' + "a" * 32 + '</fullmd5>')), self.product)
        self.assertEqual((asset["status"], asset["error_code"]), ("error", "media_identity_mismatch"))

    def test_forward_sticker_uses_existing_checksum_cache(self):
        png = valid_png_bytes()
        md5 = hashlib.md5(png).hexdigest()
        self.cache(f"msg/attach/old/month/Img/{md5}.png", png)
        asset, = self.resolver.resolve(record(item(37, f'<fullmd5>{md5}</fullmd5>')), self.product)
        self.assertEqual((asset["kind"], asset["status"], asset["forward_item_path"]), ("sticker", "available", [0]))
        self.assertEqual((self.product / asset["path"]).read_bytes(), png)

    def test_voice_never_inherits_outer_id_or_record_dataid(self):
        self.voice(42, wav_bytes())
        source = record(item(3, '<datatitle>语音</datatitle>', dataid="42"), server_id="42")
        asset, = self.resolver.resolve(source, self.product)
        self.assertEqual((asset["status"], asset["error_code"]), ("missing", "voice_reference_missing"))
        self.assertFalse((self.product / "resources").exists())

    def test_attachment_checksum_and_title_recover_file(self):
        payload = b"%PDF-1.7\nsynthetic attachment\n%%EOF"
        md5 = hashlib.md5(payload).hexdigest()
        self.cache(f"msg/file/old/{md5}.dat", payload)
        asset, = self.resolver.resolve(record(item(8, f'<datatitle>资料.pdf</datatitle><fullmd5>{md5}</fullmd5>')), self.product)
        self.assertEqual((asset["kind"], asset["status"]), ("file", "available"))
        self.assertEqual((self.product / asset["path"]).read_bytes(), payload)

    def test_type_and_title_alone_never_select_local_file(self):
        self.cache("msg/file/current/资料.pdf", b"%PDF synthetic unrelated")
        source = record(item(8, '<datatitle>资料.pdf</datatitle>'))
        asset, = self.resolver.resolve(source, self.product)
        self.assertEqual((asset["status"], asset["error_code"]), ("missing", "media_reference_missing"))

    def test_invalid_checksum_cannot_turn_title_into_association(self):
        self.cache("msg/file/current/资料.pdf", b"%PDF synthetic unrelated")
        asset, = self.resolver.resolve(record(item(8, '<datatitle>资料.pdf</datatitle><fullmd5>invalid</fullmd5>')), self.product)
        self.assertEqual(asset["error_code"], "media_reference_missing")

    def test_explicit_filename_ambiguity_is_reported(self):
        self.cache("msg/file/a/资料.pdf", b"%PDF first")
        self.cache("msg/file/b/资料.pdf", b"%PDF second")
        asset, = self.resolver.resolve(record(item(8, '<filename>资料.pdf</filename>')), self.product)
        self.assertEqual((asset["status"], asset["error_code"]), ("error", "media_ambiguous"))
        self.assertFalse((self.product / "resources").exists())

    def test_thumbnail_checksum_is_marked_as_thumbnail(self):
        png = valid_png_bytes()
        thumb = hashlib.md5(png).hexdigest()
        self.cache(f"msg/attach/old/month/Img/{thumb}.png", png)
        source = record(item(2, f'<fullmd5>{"a" * 32}</fullmd5><thumbfullmd5>{thumb}</thumbfullmd5>'))
        asset, = self.resolver.resolve(source, self.product)
        self.assertEqual((asset["status"], asset["quality"]), ("available", "thumbnail"))
        self.assertEqual(asset["full_image_status"], "missing")

    def test_storage_dataid_recovers_without_claiming_plaintext_checksum(self):
        png = valid_png_bytes()
        storage = "b" * 32
        self.cache(f"msg/attach/old/month/Img/{storage}.dat", png)
        asset, = self.resolver.resolve(record(item(2, dataid=storage)), self.product)
        self.assertEqual((asset["status"], asset["quality"]), ("available", "local_cache"))
        self.assertEqual(asset["full_image_status"], "unknown")

    def test_embedded_image_xml_reuses_existing_references(self):
        png = valid_png_bytes()
        md5 = hashlib.md5(png).hexdigest()
        self.cache(f"msg/attach/old/month/Img/{md5}.png", png)
        raw = f'<msg><img md5="{md5}"/></msg>'
        asset, = self.resolver.resolve(record(item(2, '<datadesc>' + html.escape(raw) + '</datadesc>')), self.product)
        self.assertEqual(asset["status"], "available")

    def test_mismatched_derived_item_cannot_associate_protocol(self):
        png = valid_png_bytes()
        md5 = hashlib.md5(png).hexdigest()
        self.cache(f"msg/attach/old/month/Img/{md5}.png", png)
        source = record(item(2, f'<fullmd5>{md5}</fullmd5>'))
        source["content_fields"]["items"][0]["type"] = 49
        asset, = self.resolver.resolve(source, self.product)
        self.assertEqual(asset["error_code"], "media_reference_missing")

    def test_declarations_and_unsafe_paths_do_not_read_sources(self):
        source = record(item(2))
        source["content"] = '<!DOCTYPE msg [<!ENTITY x SYSTEM "file:///synthetic">]><msg><appmsg>&x;</appmsg></msg>'
        asset, = self.resolver.resolve(source, self.product)
        self.assertEqual(asset["error_code"], "media_reference_missing")
        asset, = self.resolver.resolve(record(item(8, '<filename>../../outside.pdf</filename>')), self.product)
        self.assertEqual(asset["error_code"], "media_reference_missing")

    def test_only_bounded_included_items_are_visited(self):
        source = record(item(2) * (chat_content.MAX_FORWARD_ITEMS + 3))
        associations = list(chat_forward_media.iter_forward_media(source))
        self.assertEqual(len(associations), chat_content.MAX_FORWARD_ITEMS)
        self.assertEqual(associations[-1][0], [chat_content.MAX_FORWARD_ITEMS - 1])
        source["content_fields"]["items"] = source["content_fields"]["items"][:1]
        self.assertEqual(len(list(chat_forward_media.iter_forward_media(source))), 1)

    def test_cancel_rolls_back_all_files_created_for_outer_message(self):
        png = valid_png_bytes()
        md5 = hashlib.md5(png).hexdigest()
        self.cache(f"msg/attach/old/month/Img/{md5}.png", png)
        source = record(item(2, f'<fullmd5>{md5}</fullmd5>') + item(2))
        cancel = threading.Event()
        original = self.resolver._local
        calls = []
        def local(*args):
            result = original(*args)
            calls.append(result)
            cancel.set()
            return result
        with mock.patch.object(self.resolver, "_local", side_effect=local):
            with self.assertRaises(SnapshotCancelled):
                self.resolver.resolve(source, self.product, cancel)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["status"], "available")
        self.assertFalse((self.product / "resources").exists())

    def test_failed_item_rolls_back_its_orphan_and_keeps_prior_asset(self):
        source = record(item(2) + item(8) + item(2))
        count = [0]
        def local(kind, association, product, cancel):
            count[0] += 1
            if count[0] == 2:
                self.resolver._write(product, "files", b"orphan", "bin", cancel)
                raise chat_media.SourceUnavailable("synthetic read failure", "media_read_failed")
            saved = self.resolver._write(product, "images", b"first" if count[0] == 1 else b"third", "bin", cancel)
            return chat_media._asset(kind, "available", path=saved["relative"], byte_length=saved["length"], sha256=saved["sha256"])
        with mock.patch.object(self.resolver, "_local", side_effect=local):
            assets = self.resolver.resolve(source, self.product)
        self.assertEqual([asset["status"] for asset in assets], ["available", "error", "available"])
        self.assertEqual([asset["forward_item_path"] for asset in assets], [[0], [1], [2]])
        self.assertEqual((self.product / assets[0]["path"]).read_bytes(), b"first")
        self.assertEqual((self.product / assets[2]["path"]).read_bytes(), b"third")
        self.assertFalse((self.product / "resources/files").exists())


if __name__ == "__main__":
    unittest.main()
