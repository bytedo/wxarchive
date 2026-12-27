"""Nov 10 media regressions use owned synthetic files and keys exclusively.

Pinned layout/CBC evidence: WeChatAgent 7429aaa and weflow-cli 3d56da9.
No real account folders, statistics, processes, downloads or settings are read.
"""
from __future__ import annotations

import copy
from contextlib import closing
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest import mock

from PIL import Image

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))
sys.path.insert(0, str(APP / "backend"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import chat_archive
import chat_media
from sns_snapshot import SnapshotCancelled
from test_chat_media_recovery import v2_container, SYNTHETIC_IMAGE_KEY


KEY = bytes(range(16))
OTHER_KEY = bytes(range(16, 32))
STORAGE = "a7" * 16


def image_bytes(format="PNG", color=(55, 110, 75)):
    stream = io.BytesIO()
    Image.new("RGB", (24, 16), color).save(stream, format=format)
    return stream.getvalue()


def cbc(payload, key=KEY, iv=None):
    from wx_crypto import aes_cbc_encrypt_pkcs7
    return aes_cbc_encrypt_pkcs7(key, key[:16] if iv is None else iv, payload)


class MediaFollowupTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="chat-media-followup-synthetic-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.account = self.root / "account"
        self.account.mkdir()
        self.product = self.root / "product"
        self.product.mkdir()
        self.peer = "synthetic-peer"
        self.resolver = chat_media.ChatMediaResolver(self.account,
            lambda path, cancel=None: self.fail("No database expected in this fixture"))

    def save(self, relative, payload):
        path = self.account / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        return path

    def sticker_record(self, payload, **attrs):
        attributes = {"md5": hashlib.md5(payload).hexdigest(), **attrs}
        content = "<msg><emoji " + " ".join(f'{name}="{value}"' for name, value in attributes.items()) + "/></msg>"
        return {"base_type": 47, "local_type": "47", "server_id": "9007199254740995", "sort_seq": "27",
                "local_id": "27", "create_time": 1794276000, "time": 1794276000,
                "conversation_username": self.peer, "sender_username": self.peer,
                "content": content, "summary": "[表情]"}

    def restore_sticker(self, record, payload, resolver=None):
        before = copy.deepcopy(record)
        asset = (resolver or self.resolver).resolve(record, self.product)[0]
        self.assertEqual((asset["status"], asset["kind"]), ("available", "sticker"), asset)
        self.assertEqual((self.product / asset["path"]).read_bytes(), payload)
        self.assertEqual(asset["sha256"], hashlib.sha256(payload).hexdigest())
        self.assertTrue(asset["path"].startswith("resources/stickers/"))
        self.assertEqual(record, before)
        with Image.open(self.product / asset["path"]) as image:
            image.load()
        return asset

    def test_dedicated_sticker_roots_shards_and_suffixes_restore_exact_content(self):
        payload = image_bytes(format="GIF")
        digest = hashlib.md5(payload).hexdigest()
        roots = ("business/emoticon/Persist", "business/emoticon/Temp", "business/emoticon/Thumb", "cache/2026-10/Emoticon")
        for root in roots:
            for sharded in (False, True):
                for suffix in ("", ".gif", ".png", ".webp", ".dat"):
                    with self.subTest(root=root, sharded=sharded, suffix=suffix):
                        relative = Path(root) / (digest[:2] if sharded else "") / (digest + suffix)
                        source = self.save(relative, payload)
                        asset = self.restore_sticker(self.sticker_record(payload), payload,
                            chat_media.ChatMediaResolver(self.account, self.resolver.database_provider))
                        self.assertEqual(asset["quality"], "thumbnail" if root.endswith("Thumb") else "full_image")
                        source.unlink()

    def test_message_cbc_keys_support_both_documented_ivs_and_key_sizes(self):
        payload = image_bytes(format="GIF")
        digest = hashlib.md5(payload).hexdigest()
        for key in (KEY, bytes(range(32))):
            for iv in (key[:16], bytes(16)):
                with self.subTest(key_size=len(key), zero_iv=iv == bytes(16)):
                    source = self.save(f"business/emoticon/Persist/{digest[:2]}/{digest}", cbc(payload, key, iv))
                    self.restore_sticker(self.sticker_record(payload, aeskey=key.hex()), payload)
                    self.assertEqual(source.read_bytes(), cbc(payload, key, iv))

    def test_account_sticker_key_is_verified_against_message_content(self):
        payload = image_bytes(format="GIF")
        digest = hashlib.md5(payload).hexdigest()
        source = self.save(f"cache/2026-11/Emoticon/{digest[:2]}/{digest}", cbc(payload))
        provider = mock.Mock()
        provider.sticker_key.return_value = KEY
        self.resolver.image_key_provider = provider
        self.restore_sticker(self.sticker_record(payload, aeskey=OTHER_KEY.hex()), payload)
        provider.sticker_key.assert_called_once_with(source.read_bytes(), [digest], cancel=None)

    def test_wrong_account_sticker_key_does_not_publish_corrupt_media(self):
        payload = image_bytes(format="GIF")
        digest = hashlib.md5(payload).hexdigest()
        encrypted = cbc(payload)
        self.save(f"business/emoticon/Persist/{digest[:2]}/{digest}", encrypted)
        provider = mock.Mock()
        provider.sticker_key.return_value = OTHER_KEY
        self.resolver.image_key_provider = provider
        asset = self.resolver.resolve(self.sticker_record(payload), self.product)[0]
        self.assertEqual((asset["status"], asset["error_code"]), ("unsupported", "sticker_key_unavailable"))
        self.assertIsNone(asset["path"])
        self.assertEqual((self.product / asset["original_path"]).read_bytes(), encrypted)

    def test_sticker_without_a_local_reference_does_not_scan_media(self):
        record = {"base_type": 47, "conversation_username": self.peer, "content": "<msg><emoji/></msg>"}
        with mock.patch.object(self.resolver, "_image", side_effect=AssertionError("No bound media reference")), \
                mock.patch.object(self.resolver, "_sticker_candidates", side_effect=AssertionError("No bound media reference")):
            asset = self.resolver.resolve(record, self.product)[0]
        self.assertEqual((asset["status"], asset["error_code"]), ("missing", "media_reference_missing"))
        self.assertIsNone(asset["path"])
        self.assertFalse((self.product / "resources").exists())

    def test_unreadable_sticker_cache_is_a_message_error_without_aborting_export(self):
        payload = image_bytes(format="GIF")
        self.save("cache/2026-11/Emoticon/owned-fixture", payload)
        with mock.patch.object(chat_media.os, "scandir", side_effect=PermissionError("Synthetic access denied")):
            asset = self.resolver.resolve(self.sticker_record(payload), self.product)[0]
        self.assertEqual((asset["status"], asset["error_code"]), ("error", "media_read_failed"))
        self.assertIn("表情缓存目录无法读取", asset["reason"])
        self.assertIsNone(asset["path"])
        self.assertFalse((self.product / "resources").exists())

    def test_plain_sticker_uses_no_account_metadata_or_key_lookup(self):
        payload = image_bytes()
        payload += bytes((-len(payload)) % 16)
        digest = hashlib.md5(payload).hexdigest()
        self.save(f"business/emoticon/Persist/{digest}", payload)
        provider = mock.Mock()
        provider.sticker_key.side_effect = AssertionError("Plain copy must not trigger account lookup")
        self.resolver.image_key_provider = provider
        self.restore_sticker(self.sticker_record(payload), payload)
        provider.sticker_key.assert_not_called()

    def test_explicit_platform_hashes_restore_their_distinct_versions(self):
        primary = image_bytes(color=(15, 30, 45))
        for attribute in ("externmd5", "androidmd5"):
            payload = image_bytes(format="GIF", color=(80, 110, 140))
            digest = hashlib.md5(payload).hexdigest()
            with self.subTest(attribute=attribute):
                self.save(f"business/emoticon/Persist/{digest[:2]}/{digest}", payload)
                record = self.sticker_record(primary, **{attribute: digest})
                asset = self.restore_sticker(record, payload)
                self.assertEqual((asset["quality"], asset["full_image_status"]), ("local_cache", "unknown"))

    def test_bound_filename_can_contain_an_explicit_platform_version(self):
        primary = image_bytes()
        platform = image_bytes(format="GIF")
        digest = hashlib.md5(primary).hexdigest()
        self.save(f"business/emoticon/Persist/{digest[:2]}/{digest}", cbc(platform))
        self.restore_sticker(self.sticker_record(primary, externmd5=hashlib.md5(platform).hexdigest(), aeskey=KEY.hex()), platform)

    def test_unlisted_platform_version_is_not_selected(self):
        payload, wrong = image_bytes(), image_bytes(color=(200, 40, 60))
        digest = hashlib.md5(payload).hexdigest()
        self.save(f"business/emoticon/Persist/{digest[:2]}/{digest}", wrong)
        asset = self.resolver.resolve(self.sticker_record(payload), self.product)[0]
        self.assertEqual((asset["status"], asset["error_code"]), ("error", "media_identity_mismatch"))
        self.assertFalse((self.product / "resources").exists())

    def test_wrong_message_key_and_corrupt_padding_keep_precise_found_cache_reason(self):
        payload = image_bytes(format="GIF")
        digest = hashlib.md5(payload).hexdigest()
        encrypted = cbc(payload)
        for body, key in ((encrypted, OTHER_KEY), (encrypted[:-1] + bytes([encrypted[-1] ^ 1]), KEY)):
            with self.subTest(damaged=body != encrypted):
                source = self.save(f"business/emoticon/Persist/{digest}", body)
                asset = self.resolver.resolve(self.sticker_record(payload, aeskey=key.hex()), self.product)[0]
                self.assertEqual(asset["error_code"], "sticker_key_unavailable")
                self.assertIsNone(asset["path"])
                self.assertEqual((self.product / asset["original_path"]).read_bytes(), source.read_bytes())

    def test_group_sender_prefix_retains_sticker_reference(self):
        payload = image_bytes(format="GIF")
        digest = hashlib.md5(payload).hexdigest()
        self.save(f"cache/2026-11/Emoticon/{digest}", payload)
        record = self.sticker_record(payload)
        record["content"] = "synthetic-member:\r\n" + record["content"]
        record["content_fields"] = {"group_sender_protocol_prefix": "synthetic-member"}
        self.restore_sticker(record, payload)

    def test_unrelated_cache_month_and_account_are_not_read(self):
        payload = image_bytes(format="GIF")
        digest = hashlib.md5(payload).hexdigest()
        self.save(f"cache/not-a-month/Emoticon/{digest}", payload)
        other = self.root / "other-account/business/emoticon/Persist" / digest
        other.parent.mkdir(parents=True)
        other.write_bytes(payload)
        asset = self.resolver.resolve(self.sticker_record(payload), self.product)[0]
        self.assertEqual(asset["error_code"], "media_file_missing")
        self.assertFalse((self.product / "resources").exists())

    def test_external_sticker_cache_directory_is_rejected(self):
        payload = image_bytes(format="GIF")
        digest = hashlib.md5(payload).hexdigest()
        outside = self.root / "outside"
        outside.mkdir()
        (outside / digest).write_bytes(payload)
        link = self.account / "business/emoticon/Persist"
        link.parent.mkdir(parents=True)
        try:
            link.symlink_to(outside, target_is_directory=True)
        except OSError:
            self.skipTest("Windows symlink privilege unavailable")
        asset = self.resolver.resolve(self.sticker_record(payload), self.product)[0]
        self.assertEqual(asset["error_code"], "unsafe_media_source")
        self.assertFalse((self.product / "resources").exists())

    def test_sticker_size_and_lookup_limits_fail_without_publishing(self):
        payload = image_bytes(format="GIF")
        digest = hashlib.md5(payload).hexdigest()
        self.save(f"business/emoticon/Persist/{digest}", payload)
        with mock.patch.object(chat_media, "MAX_IMAGE_BYTES", len(payload) - 1):
            asset = self.resolver.resolve(self.sticker_record(payload), self.product)[0]
        self.assertEqual(asset["error_code"], "media_size_limit")
        self.assertFalse((self.product / "resources").exists())
        self.save(f"business/emoticon/Persist/{digest}.gif", payload)
        with mock.patch.object(chat_media, "MAX_CANDIDATES", 1):
            asset = chat_media.ChatMediaResolver(self.account, self.resolver.database_provider).resolve(self.sticker_record(payload), self.product)[0]
        self.assertEqual(asset["error_code"], "media_ambiguous")

    def test_sticker_key_cancel_rolls_back_and_keeps_original_cache(self):
        payload = image_bytes(format="GIF")
        digest = hashlib.md5(payload).hexdigest()
        encrypted = cbc(payload)
        source = self.save(f"business/emoticon/Persist/{digest}", encrypted)
        cancel = threading.Event()
        provider = mock.Mock()
        def stop(*args, **kwargs):
            cancel.set()
            raise SnapshotCancelled()
        provider.sticker_key.side_effect = stop
        self.resolver.image_key_provider = provider
        with self.assertRaises(SnapshotCancelled):
            self.resolver.resolve(self.sticker_record(payload), self.product, cancel=cancel)
        self.assertEqual(source.read_bytes(), encrypted)
        self.assertFalse((self.product / "resources").exists())

    def image_record(self, payload, filename="image.dat"):
        return {"base_type": 3, "conversation_username": self.peer,
                "content": f'<msg><img md5="{hashlib.md5(payload).hexdigest()}" filename="{filename}"/></msg>'}

    def image_path(self, filename="image.dat"):
        return Path("msg/attach") / hashlib.md5(self.peer.encode()).hexdigest() / "2026-11/Img" / filename

    def test_jpeg_png_footer_xor_recovery_requires_exact_full_or_image_checksum(self):
        for format in ("JPEG", "PNG"):
            payload = image_bytes(format=format)
            footer = bytes(range(24))
            encoded = v2_container(payload + footer, xor_tail=26, xor_key=0x6C)
            self.save(self.image_path(), encoded)
            for expected in (payload, payload + footer):
                with self.subTest(format=format, keeps_footer=expected != payload):
                    resolver = chat_media.ChatMediaResolver(self.account, self.resolver.database_provider,
                        image_key_provider=lambda data, cancel=None: SYNTHETIC_IMAGE_KEY)
                    asset = resolver.resolve(self.image_record(expected), self.product)[0]
                    self.assertEqual(asset["status"], "available", asset)
                    self.assertEqual((self.product / asset["path"]).read_bytes(), expected)
                    self.assertEqual(asset["quality"], "full_image")

    def test_packed_storage_can_use_xml_checksum_as_positive_footer_recovery_hint(self):
        payload = image_bytes(format="JPEG") + bytes(range(24))
        self.save(self.image_path(STORAGE + ".dat"), v2_container(payload, xor_tail=26, xor_key=0x6C))
        record = {"base_type": 3, "conversation_username": self.peer,
                  "media_reference": {"kind": "image", "md5": STORAGE, "source": "message_packed_info"},
                  "content": f'<msg><img md5="{hashlib.md5(payload).hexdigest()}"/></msg>'}
        resolver = chat_media.ChatMediaResolver(self.account, self.resolver.database_provider,
            image_key_provider=lambda data, cancel=None: SYNTHETIC_IMAGE_KEY)
        asset = resolver.resolve(record, self.product)[0]
        self.assertEqual(asset["status"], "available", asset)
        self.assertEqual((self.product / asset["path"]).read_bytes(), payload)

    def test_unknown_footer_xor_does_not_use_a_guess_when_checksum_missing(self):
        payload = image_bytes(format="JPEG")
        encoded = v2_container(payload + bytes(range(24)), xor_tail=26, xor_key=0x6C)
        self.save(self.image_path(), encoded)
        resolver = chat_media.ChatMediaResolver(self.account, self.resolver.database_provider,
            image_key_provider=lambda data, cancel=None: SYNTHETIC_IMAGE_KEY)
        asset = resolver.resolve({"base_type": 3, "conversation_username": self.peer,
                                  "content": '<msg><img filename="image.dat"/></msg>'}, self.product)[0]
        self.assertEqual(asset["error_code"], "image_xor_key_unavailable")
        self.assertEqual((self.product / asset["original_path"]).read_bytes(), encoded)
        self.assertIsNone(asset["path"])

    def test_coincidental_footer_terminator_cannot_publish_without_checksum(self):
        payload = image_bytes(format="JPEG")
        footer = bytes(range(22)) + b"\0\x26"
        encoded = v2_container(payload + footer, xor_tail=26, xor_key=0x6C)
        self.save(self.image_path(), encoded)
        resolver = chat_media.ChatMediaResolver(self.account, self.resolver.database_provider,
            image_key_provider=lambda data, cancel=None: SYNTHETIC_IMAGE_KEY)
        asset = resolver.resolve({"base_type": 3, "conversation_username": self.peer,
                                  "content": '<msg><img filename="image.dat"/></msg>'}, self.product)[0]
        self.assertEqual(asset["error_code"], "image_xor_key_unavailable")
        self.assertIsNone(asset["path"])
        self.assertEqual((self.product / asset["original_path"]).read_bytes(), encoded)

    def test_checksum_footer_recovery_caches_only_xor_that_reproduces_accepted_bytes(self):
        payload = image_bytes(format="JPEG")
        footer = bytes(range(22)) + b"\0\x26"
        encoded = v2_container(payload + footer, xor_tail=26, xor_key=0x6C)
        self.save(self.image_path(), encoded)
        second = image_bytes(format="JPEG", color=(160, 50, 80))
        self.save(self.image_path("second.dat"), v2_container(second, xor_tail=2, xor_key=0x6C))
        resolver = chat_media.ChatMediaResolver(self.account, self.resolver.database_provider,
            image_key_provider=lambda data, cancel=None: SYNTHETIC_IMAGE_KEY)
        first = resolver.resolve(self.image_record(payload + footer), self.product)[0]
        self.assertEqual(first["status"], "available", first)
        self.assertEqual((self.product / first["path"]).read_bytes(), payload + footer)
        asset = resolver.resolve(self.image_record(second, "second.dat"), self.product)[0]
        self.assertEqual(asset["status"], "available", asset)
        self.assertEqual((self.product / asset["path"]).read_bytes(), second)

    def test_complete_gif_with_two_byte_footer_never_publishes_or_poison_next_image(self):
        payload = image_bytes(format="GIF")
        second = image_bytes(format="JPEG", color=(120, 50, 85))
        self.save(self.image_path("second.dat"), v2_container(second, xor_tail=2, xor_key=0x6C))
        for middle_footer in (b"", b"extra-footer"):
            with self.subTest(middle_footer=bool(middle_footer)):
                encoded = v2_container(payload + middle_footer + b"\x01\x3a", xor_tail=2, xor_key=0x6C)
                self.save(self.image_path(), encoded)
                resolver = chat_media.ChatMediaResolver(self.account, self.resolver.database_provider,
                    image_key_provider=lambda data, cancel=None: SYNTHETIC_IMAGE_KEY)
                asset = resolver.resolve({"base_type": 3, "conversation_username": self.peer,
                    "content": '<msg><img filename="image.dat"/></msg>'}, self.product)[0]
                self.assertEqual(asset["error_code"], "image_xor_key_unavailable")
                self.assertIsNone(asset["path"])
                self.assertEqual((self.product / asset["original_path"]).read_bytes(), encoded)
                self.assertFalse(resolver._image_xor_keys)
                following = resolver.resolve(self.image_record(second, "second.dat"), self.product)[0]
                self.assertEqual(following["status"], "available", following)
                self.assertEqual((self.product / following["path"]).read_bytes(), second)

    def test_unbound_gif_two_byte_tail_with_exact_structure_still_recovers(self):
        payload = image_bytes(format="GIF")
        for comment in (b"", b"opaque\x00;bytes"):
            with self.subTest(comment=bool(comment)):
                exact = payload[:-1] + (b"\x21\xfe" + bytes([len(comment)]) + comment + b"\0" if comment else b"") + b";"
                self.assertEqual(chat_media._gif_trailer_offset(exact), len(exact))
                encoded = v2_container(exact, xor_tail=2, xor_key=0x6C)
                self.save(self.image_path(), encoded)
                resolver = chat_media.ChatMediaResolver(self.account, self.resolver.database_provider,
                    image_key_provider=lambda data, cancel=None: SYNTHETIC_IMAGE_KEY)
                asset = resolver.resolve({"base_type": 3, "conversation_username": self.peer,
                    "content": '<msg><img filename="image.dat"/></msg>'}, self.product)[0]
                self.assertEqual(asset["status"], "available", asset)
                self.assertEqual((self.product / asset["path"]).read_bytes(), exact)

    def test_jpeg_metadata_end_marker_is_not_mistaken_for_actual_eoi(self):
        payload = image_bytes(format="JPEG")
        metadata = b"synthetic\xff\xd9comment"
        for marker in (b"\xff\xfe", b"\xff\xe1"):
            with self.subTest(marker=marker.hex()):
                segment = marker + (len(metadata) + 2).to_bytes(2, "big") + metadata
                exact = payload[:-2] + segment + payload[-2:]
                self.assertEqual(chat_media._jpeg_eoi_offset(exact), len(exact))
                self.assertIsNone(chat_media._jpeg_eoi_offset(exact[:-2]))
                self.assertIsNotNone(chat_media._parse_asset_image(exact))
                encoded = v2_container(exact, xor_tail=2, xor_key=0x6C)
                self.save(self.image_path(), encoded)
                resolver = chat_media.ChatMediaResolver(self.account, self.resolver.database_provider,
                    image_key_provider=lambda data, cancel=None: SYNTHETIC_IMAGE_KEY)
                asset = resolver.resolve({"base_type": 3, "conversation_username": self.peer,
                    "content": '<msg><img filename="image.dat"/></msg>'}, self.product)[0]
                self.assertEqual(asset["status"], "available", asset)
                self.assertEqual((self.product / asset["path"]).read_bytes(), exact)

    def test_jpeg_actual_eoi_before_two_byte_footer_never_poison_next_image(self):
        payload = image_bytes(format="JPEG")
        # These two footer bytes mimic a different XOR key's JPEG EOI.
        encoded = v2_container(payload + b"\xff\xd9", xor_tail=2, xor_key=0x6C)
        self.save(self.image_path(), encoded)
        second = image_bytes(format="JPEG", color=(30, 100, 160))
        self.save(self.image_path("second.dat"), v2_container(second, xor_tail=2, xor_key=0x6C))
        resolver = chat_media.ChatMediaResolver(self.account, self.resolver.database_provider,
            image_key_provider=lambda data, cancel=None: SYNTHETIC_IMAGE_KEY)
        asset = resolver.resolve({"base_type": 3, "conversation_username": self.peer,
            "content": '<msg><img filename="image.dat"/></msg>'}, self.product)[0]
        self.assertEqual(asset["error_code"], "image_xor_key_unavailable")
        self.assertIsNone(asset["path"])
        self.assertEqual((self.product / asset["original_path"]).read_bytes(), encoded)
        self.assertFalse(resolver._image_xor_keys)
        following = resolver.resolve(self.image_record(second, "second.dat"), self.product)[0]
        self.assertEqual(following["status"], "available", following)
        self.assertEqual((self.product / following["path"]).read_bytes(), second)

    def test_webp_uses_verified_hint_xor_and_keeps_unknown_xor_distinct_from_aes(self):
        payload = image_bytes(format="WEBP")
        encoded = v2_container(payload, xor_tail=2, xor_key=0x6C)
        self.save(self.image_path(), encoded)
        class Provider:
            last_xor_key = None
            def __call__(self, data, cancel=None):
                return SYNTHETIC_IMAGE_KEY
        provider = Provider()
        resolver = chat_media.ChatMediaResolver(self.account, self.resolver.database_provider, image_key_provider=provider)
        asset = resolver.resolve(self.image_record(payload), self.product)[0]
        self.assertEqual(asset["error_code"], "image_xor_key_unavailable")
        provider.last_xor_key = 0x6C
        asset = resolver.resolve(self.image_record(payload), self.product)[0]
        self.assertEqual(asset["status"], "available", asset)
        self.assertEqual((self.product / asset["path"]).read_bytes(), payload)

    def test_image_key_diagnostic_is_preserved_alongside_ciphertext(self):
        payload = image_bytes()
        encoded = v2_container(payload)
        self.save(self.image_path(), encoded)
        class Provider:
            last_error_code = "image_key_not_resident"
            last_error_reason = "合成进程没有驻留图片密钥。"
            def __call__(self, data, cancel=None):
                return None
        resolver = chat_media.ChatMediaResolver(self.account, self.resolver.database_provider, image_key_provider=Provider())
        asset = resolver.resolve(self.image_record(payload), self.product)[0]
        self.assertEqual((asset["error_code"], asset["reason"]), ("image_key_not_resident", Provider.last_error_reason))
        self.assertEqual((self.product / asset["original_path"]).read_bytes(), encoded)

    def test_md5_named_extensionless_image_is_matched_by_content(self):
        payload = image_bytes()
        digest = hashlib.md5(payload).hexdigest()
        self.save(self.image_path(digest), payload)
        record = {"base_type": 3, "conversation_username": self.peer, "content": f'<msg><img md5="{digest}"/></msg>'}
        asset = self.resolver.resolve(record, self.product)[0]
        self.assertEqual(asset["status"], "available", asset)
        self.assertEqual((self.product / asset["path"]).read_bytes(), payload)

    def test_video_missing_storage_id_falls_back_to_exact_xml_checksum(self):
        payload = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"synthetic-video"
        digest = hashlib.md5(payload).hexdigest()
        self.save(f"msg/video/2026-11/{digest}.mp4", payload)
        record = {"base_type": 43, "conversation_username": self.peer,
                  "media_reference": {"kind": "video", "md5": STORAGE, "source": "message_packed_info"},
                  "content": f'<msg><videomsg md5="{digest}"/></msg>'}
        asset = self.resolver.resolve(record, self.product)[0]
        self.assertEqual((asset["status"], asset["mime_type"]), ("available", "video/mp4"), asset)
        self.assertEqual((self.product / asset["path"]).read_bytes(), payload)

    def test_video_xml_fallback_rejects_wrong_full_content(self):
        payload = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"synthetic-video"
        digest = hashlib.md5(payload).hexdigest()
        self.save(f"msg/video/2026-11/{digest}.mp4", payload + b"changed")
        record = {"base_type": 43, "conversation_username": self.peer,
                  "media_reference": {"kind": "video", "md5": STORAGE, "source": "message_packed_info"},
                  "content": f'<msg><videomsg md5="{digest}"/></msg>'}
        asset = self.resolver.resolve(record, self.product)[0]
        self.assertNotEqual(asset["status"], "available")
        self.assertIsNone(asset["path"])
        self.assertFalse((self.product / "resources").exists())

    def test_video_index_checksum_failure_still_allows_fully_verified_xml_fallback(self):
        payload = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"synthetic-video"
        digest = hashlib.md5(payload).hexdigest()
        self.save(f"msg/video/2026-11/{digest}.mp4", payload)
        self.save(f"msg/video/2026-11/{STORAGE}.mp4", payload + b"changed")
        database = self.account / "db_storage/hardlink/hardlink.db"
        database.parent.mkdir(parents=True)
        with closing(sqlite3.connect(database)) as connection:
            connection.execute("CREATE TABLE dir2id(username TEXT)")
            connection.execute("INSERT INTO dir2id(rowid,username) VALUES(7,'2026-11')")
            connection.execute("CREATE TABLE video_hardlink_info_v3(md5 TEXT,file_name TEXT,dir1 INTEGER)")
            connection.execute("INSERT INTO video_hardlink_info_v3 VALUES(?,?,7)", ("b0" * 16, STORAGE + ".mp4"))
            connection.commit()
        resolver = chat_media.ChatMediaResolver(self.account, lambda path, cancel=None: path)
        record = {"base_type": 43, "conversation_username": self.peer,
                  "media_reference": {"kind": "video", "md5": STORAGE, "source": "message_packed_info"},
                  "content": f'<msg><videomsg md5="{digest}"/></msg>'}
        asset = resolver.resolve(record, self.product)[0]
        self.assertEqual(asset["status"], "available", asset)
        self.assertEqual((self.product / asset["path"]).read_bytes(), payload)

    def test_exported_missing_sticker_keeps_original_cache_in_inventory(self):
        payload = image_bytes(format="GIF")
        digest = hashlib.md5(payload).hexdigest()
        encrypted = cbc(payload)
        self.save(f"business/emoticon/Persist/{digest}", encrypted)
        record = self.sticker_record(payload)
        source = {"conversation": {"id": "chat:synthetic", "username": self.peer,
                  "title": "合成表情恢复", "display_name": "合成表情恢复", "is_group": False,
                  "message_count": 1, "decode_errors": 0}, "participants": [], "assets": {},
                  "resolve_media": self.resolver.resolve,
                  "iter_messages": lambda cancel=None: iter([{"message_id": "synthetic-id", "record_index": 0, "record": record}])}
        result = chat_archive.export_conversations(self.root / "exports", [source],
            account={"id": "account:synthetic", "synthetic": True},
            cache={"revision": "synthetic", "account_id": "account:synthetic", "synthetic": True},
            exported_at="2026-11-10T10:00:00+08:00")
        exported = json.loads(Path(result["json_path"]).read_text("utf-8"))
        asset = exported["messages"][0]["media_assets"][0]
        self.assertEqual(asset["error_code"], "sticker_key_unavailable")
        self.assertEqual(result["media_issues"][0]["error_code"], "sticker_key_unavailable")
        self.assertEqual({resource["relative_path"] for resource in result["resources"]}, {asset["original_path"]})
        self.assertEqual((Path(result["path"]) / asset["original_path"]).read_bytes(), encrypted)


if __name__ == "__main__":
    unittest.main()
