"""Synthetic QA for lazy chat media recovery and durable output naming."""
from __future__ import annotations

from contextlib import closing
import hashlib
import io
import threading
import json
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1]
TEST_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(APP_DIR))
sys.path.insert(0, str(APP_DIR / "backend"))
sys.path.insert(0, str(TEST_DIR))

import chat_media  # noqa: E402
import chat_voice  # noqa: E402


def jpeg_bytes(color: int = 0xAB) -> bytes:
    return b"\xff\xd8\xff\xe0" + bytes([color]) * 40 + b"\xff\xd9"


def valid_png_bytes(color: tuple = (1, 2, 3)) -> bytes:
    from PIL import Image
    stream = io.BytesIO()
    Image.new("RGB", (2, 2), color).save(stream, format="PNG")
    return stream.getvalue()


def valid_jpeg_bytes() -> bytes:
    from PIL import Image
    stream = io.BytesIO()
    Image.new("RGB", (2, 2), (4, 5, 6)).save(stream, format="JPEG")
    return stream.getvalue()


def v1_container(plain: bytes):
    from wx_crypto import aes_ecb_encrypt_pkcs7
    cut = 16 if len(plain) >= 18 else max(16, len(plain) - 2)
    aes_prefix = plain[:cut]
    middle = plain[cut:-2]
    tail = plain[-2:]
    encrypted = aes_ecb_encrypt_pkcs7(chat_media.V1_KEY, aes_prefix)
    key = 0x5A
    encoded_tail = bytes(byte ^ key for byte in tail)
    header = (b"\x07\x08V1\x08\x07" + len(aes_prefix).to_bytes(4, "little")
              + len(tail).to_bytes(4, "little") + b"\x00")
    return header + encrypted + middle + encoded_tail


def v1_container_invalid(plain: bytes):
    from wx_crypto import aes_ecb_encrypt, pkcs7_pad
    prefix = plain[:16]
    padded = bytearray(pkcs7_pad(prefix))
    padded[-1] ^= 1
    encrypted = aes_ecb_encrypt(chat_media.V1_KEY, bytes(padded))
    header = (b"\x07\x08V1\x08\x07" + len(prefix).to_bytes(4, "little")
              + (2).to_bytes(4, "little") + b"\x00")
    return header + encrypted + plain[16:-2] + bytes(byte ^ 0x5A for byte in plain[-2:])


def v1_container_bad_tail(plain: bytes):
    container = bytearray(v1_container(plain))
    container[-1] ^= 1
    return bytes(container)


def v2_bytes(payload: bytes) -> bytes:
    header = b"\x07\x08V2\x08\x07\x00\x04\x00\x00"
    header += len(payload).to_bytes(4, "little")
    header += b"\x01\x00\x01\xe2" + bytes(16)
    return header + payload


def make_hardlink_db(path: Path, images=()):
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    try:
        connection.execute("CREATE TABLE dir2id (username TEXT)")
        connection.executemany("INSERT INTO dir2id(username) VALUES (?)", [("d1",), ("d2",)])
        connection.execute(
            "CREATE TABLE image_hardlink_info_v4 (md5 TEXT, file_name TEXT,"
            " file_size INTEGER, modify_time INTEGER, dir1 INTEGER, dir2 INTEGER)")
        connection.executemany(
            "INSERT INTO image_hardlink_info_v4 (md5,file_name,file_size,modify_time,dir1,dir2)"
            " VALUES (?, ?, ?, ?, ?, ?)", images)
        connection.commit()
    finally:
        connection.close()


def make_provider(provider_root: Path):
    def provider(original, cancel=None):
        target = provider_root / (hashlib.sha256(str(original).encode("utf-8")).hexdigest() + ".sqlite")
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            target.write_bytes(original.read_bytes())
        return target
    return provider


class ChatMediaResolverTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self._temporary = tempfile.TemporaryDirectory()
        self.root = Path(self._temporary.name)
        self.account = self.root / "account"
        self.product = self.root / "product"
        self.product.mkdir(parents=True)
        self.provider_root = self.root / "snapshots"

    def tearDown(self):
        self._temporary.cleanup()

    def _resolver(self, **kwargs):
        return chat_media.ChatMediaResolver(self.account, make_provider(self.provider_root), **kwargs)

    def test_pure_text_returns_no_assets_and_does_not_create_resources(self):
        result = self._resolver().resolve({"base_type": 1, "content": "hello"}, self.product)
        self.assertEqual(result, [])
        self.assertFalse((self.product / "resources").exists())

    def test_plain_image_from_local_cache_is_content_addressed(self):
        image = jpeg_bytes()
        media = self.account / "msg/attach/hash/2024-09/Img"
        media.mkdir(parents=True)
        (media / "plain.dat").write_bytes(image)
        resolver = self._resolver()
        assets = resolver.resolve({
            "base_type": 3, "server_id": "123", "content": '<img md5="abc" />',
        }, self.product)
        self.assertEqual(assets[0]["status"], "missing", "no record filename cannot fake recovery")

    def test_voice_database_row_becomes_wav_and_original_silk(self):
        silk = chat_voice.synthetic_silk_fixture()
        message = self.account / "db_storage/message/media_0.db"
        message.parent.mkdir(parents=True)
        connection = sqlite3.connect(message)
        connection.execute("CREATE TABLE VoiceInfo (message_svr_id INTEGER, voice_data BLOB)")
        connection.execute("INSERT INTO VoiceInfo VALUES (42, ?)", (silk,))
        connection.commit()
        connection.close()
        resolver = self._resolver()
        assets = resolver.resolve({"base_type": 34, "server_id": "42"}, self.product)
        self.assertEqual(assets[0]["kind"], "voice")
        self.assertEqual(assets[0]["status"], "available")
        self.assertEqual(assets[0]["available_format"], "wav")
        original = self.product / assets[0]["original_path"]
        playable = self.product / assets[0]["path"]
        self.assertEqual(hashlib.sha256(silk).hexdigest(), assets[0]["original_sha256"])
        self.assertTrue(playable.read_bytes().startswith(b"RIFF"))
        self.assertEqual(original.read_bytes(), silk)

    def test_missing_voice_does_not_create_resource_directory(self):
        assets = self._resolver().resolve({"base_type": 34, "server_id": "999"}, self.product)
        self.assertEqual(assets[0]["status"], "missing")
        self.assertIsNone(assets[0]["path"])
        self.assertFalse((self.product / "resources").exists())

    def test_exact_md5_hardlink_mapping_and_xor_plain_image(self):
        plain = valid_png_bytes()
        key = 0x5A
        encoded = bytes(byte ^ key for byte in plain)
        media = self.account / "msg/attach/hash/2024-09/Img"
        media.mkdir(parents=True)
        (media / "mapped.dat").write_bytes(encoded)
        make_hardlink_db(self.account / "db_storage/hardlink/hardlink.db", [
            (hashlib.md5(plain).hexdigest(), "mapped.dat", len(plain), 1727000000, 1, 2)])
        assets = self._resolver().resolve({
            "base_type": 3, "content": '<img md5="' + hashlib.md5(plain).hexdigest()
            + '" filename="mapped.dat" />',
        }, self.product)
        self.assertEqual(assets[0]["status"], "available")
        self.assertEqual(assets[0]["mime_type"], "image/png")
        self.assertEqual((self.product / assets[0]["path"]).read_bytes(), plain)

    def test_v2_image_remains_explicitly_unsupported_without_full_image_claim(self):
        media = self.account / "msg/attach/hash/2024-09/Img"
        media.mkdir(parents=True)
        (media / "locked.dat").write_bytes(v2_bytes(b"encrypted-body" * 4))
        assets = self._resolver().resolve({
            "base_type": 3, "content": '<img md5="abc" filename="locked.dat" />',
        }, self.product)
        self.assertEqual(assets[0]["status"], "unsupported")
        self.assertIsNone(assets[0]["path"])
        self.assertIn("解密密钥", assets[0]["reason"])

    def test_voice_supports_camel_case_and_non_zero_media_database(self):
        silk = chat_voice.synthetic_silk_fixture()
        message = self.account / "db_storage/message/media_17.db"
        message.parent.mkdir(parents=True)
        connection = sqlite3.connect(message)
        connection.execute("CREATE TABLE VoiceInfo (messageSvrId INTEGER, voiceData BLOB)")
        connection.execute("INSERT INTO VoiceInfo VALUES (?, ?)", (9103, silk))
        connection.commit()
        connection.close()
        assets = self._resolver().resolve({"base_type": 34, "server_id": "9103"}, self.product)
        self.assertEqual(assets[0]["status"], "available")
        self.assertEqual(assets[0]["mime_type"], "audio/wav")

    def test_cancel_after_original_write_rolls_back_new_files(self):
        silk = chat_voice.synthetic_silk_fixture()
        message = self.account / "db_storage/message/media_0.db"
        message.parent.mkdir(parents=True)
        connection = sqlite3.connect(message)
        connection.execute("CREATE TABLE VoiceInfo (message_svr_id INTEGER, voice_data BLOB)")
        connection.execute("INSERT INTO VoiceInfo VALUES (?, ?)", (7, silk))
        connection.commit()
        connection.close()
        cancel = threading.Event()
        original_write = chat_media.ChatMediaResolver._write
        calls = []
        def write_after_original(resolver, product, category, payload, suffix, cancel):
            calls.append((category, suffix))
            result = original_write(resolver, product, category, payload, suffix, cancel)
            if len(calls) == 1:
                cancel.set()
                raise chat_media.SnapshotCancelled("cancelled")
            return result
        with mock.patch.object(chat_media.ChatMediaResolver, "_write", write_after_original):
            with self.assertRaises(chat_media.SnapshotCancelled):
                self._resolver().resolve({"base_type": 34, "server_id": "7"}, self.product, cancel=cancel)
        self.assertEqual(calls, [("voice", "silk")])
        self.assertFalse((self.product / "resources").exists())

    def test_valid_png_md5_only_double_mapping(self):
        plain = valid_png_bytes()
        media = self.account / "msg/attach/d1/d2/Img"
        media.mkdir(parents=True)
        (media / "mapped.dat").write_bytes(plain)
        make_hardlink_db(self.account / "db_storage/hardlink/hardlink.db", [
            (hashlib.md5(plain).hexdigest(), "mapped.dat", len(plain), 1727000000, 1, 2)])
        assets = self._resolver().resolve({
            "base_type": 3, "content": '<msg><img md5="' + hashlib.md5(plain).hexdigest()
            + '" /></msg>'}, self.product)
        self.assertEqual(assets[0]["status"], "available")
        self.assertEqual(assets[0]["mime_type"], "image/png")
        self.assertEqual((self.product / assets[0]["path"]).read_bytes(), plain)

    def test_v1_container_with_middle_raw_and_tail_xor(self):
        plain = valid_jpeg_bytes()
        container = v1_container(plain)
        media = self.account / "msg/attach/hash/2024-09/Img"
        media.mkdir(parents=True)
        (media / "locked.dat").write_bytes(container)
        assets = self._resolver().resolve({
            "base_type": 3, "content": '<msg><img md5="abc" filename="locked.dat" /></msg>'},
            self.product)
        self.assertEqual(assets[0]["status"], "available")
        self.assertEqual(assets[0]["mime_type"], "image/jpeg")
        self.assertEqual((self.product / assets[0]["path"]).read_bytes(), plain)

    def test_invalid_image_is_not_marked_available(self):
        media = self.account / "msg/attach/d1/d2/Img"
        media.mkdir(parents=True)
        payload = b"\x89PNG\r\n\x1a\n" + b"pixel" * 8
        (media / "broken.dat").write_bytes(payload)
        make_hardlink_db(self.account / "db_storage/hardlink/hardlink.db", [
            (hashlib.md5(payload).hexdigest(), "broken.dat", len(payload), 1727000000, 1, 2)])
        assets = self._resolver().resolve({
            "base_type": 3, "content": '<msg><img md5="' + hashlib.md5(payload).hexdigest()
            + '" /></msg>'}, self.product)
        self.assertEqual(assets[0]["status"], "unsupported")
        self.assertIsNone(assets[0]["path"])
        self.assertFalse((self.product / "resources").exists())

    def test_wrong_md5_content_is_error_not_available(self):
        plain = valid_png_bytes()
        wrong = valid_png_bytes((4, 5, 6))
        media = self.account / "msg/attach/d1/d2/Img"
        media.mkdir(parents=True)
        (media / "wrong.dat").write_bytes(wrong)
        make_hardlink_db(self.account / "db_storage/hardlink/hardlink.db", [
            (hashlib.md5(plain).hexdigest(), "wrong.dat", len(wrong), 1727000000, 1, 2)])
        assets = self._resolver().resolve({
            "base_type": 3, "content": '<msg><img md5="' + hashlib.md5(plain).hexdigest()
            + '" /></msg>'}, self.product)
        self.assertEqual(assets[0]["status"], "error")
        self.assertIsNone(assets[0]["path"])
        self.assertFalse((self.product / "resources").exists())

    def test_full_hash_disambiguates_same_filename(self):
        plain = valid_png_bytes()
        other = valid_png_bytes((7, 8, 9))
        for directory, payload in (("first", other), ("second", plain)):
            media = self.account / "msg/attach" / directory / "2026-11/Img"
            media.mkdir(parents=True)
            (media / "same.dat").write_bytes(payload)
        assets = self._resolver().resolve({
            "base_type": 3, "content": '<img md5="' + hashlib.md5(plain).hexdigest() + '" filename="same.dat" />'},
            self.product)
        self.assertEqual(assets[0]["status"], "available")
        self.assertEqual((self.product / assets[0]["path"]).read_bytes(), plain)

    def test_same_filename_in_different_directories_is_error(self):
        plain = valid_png_bytes()
        other = valid_png_bytes((10, 11, 12))
        (self.account / "msg/attach/d1/d2/Img").mkdir(parents=True)
        (self.account / "msg/attach/d3/d4/Img").mkdir(parents=True)
        (self.account / "msg/attach/d1/d2/Img" / "same.dat").write_bytes(plain)
        (self.account / "msg/attach/d3/d4/Img" / "same.dat").write_bytes(other)
        make_hardlink_db(self.account / "db_storage/hardlink/hardlink.db", [
            (hashlib.md5(plain).hexdigest(), "same.dat", len(plain), 1727000000, 1, 2),
            (hashlib.md5(other).hexdigest(), "same.dat", len(other), 1727000001, 3, 4)])
        assets = self._resolver().resolve({
            "base_type": 3, "content": '<msg><img filename="same.dat" /></msg>'},
            self.product)
        self.assertEqual(assets[0]["status"], "error")

    def test_v1_rejects_bad_padding_and_inconsistent_tail(self):
        plain = valid_jpeg_bytes()
        self.assertIsNone(chat_media.decode_v1(v1_container_invalid(plain)))
        self.assertIsNone(chat_media.decode_v1(v1_container_bad_tail(plain)))

    def test_group_prefix_image_is_available(self):
        plain = valid_png_bytes()
        media = self.account / "msg/attach/d1/d2/Img"
        media.mkdir(parents=True)
        (media / "mapped.dat").write_bytes(plain)
        make_hardlink_db(self.account / "db_storage/hardlink/hardlink.db", [
            (hashlib.md5(plain).hexdigest(), "mapped.dat", len(plain), 1727000000, 1, 2)])
        content = '<msg><img md5="' + hashlib.md5(plain).hexdigest() + '" filename="mapped.dat" /></msg>'
        assets = self._resolver().resolve({
            "base_type": 3, "content": "peer:\n" + content,
            "content_fields": {"group_sender_protocol_prefix": "peer"},
        }, self.product)
        self.assertEqual(assets[0]["status"], "available")
        self.assertEqual(assets[0]["mime_type"], "image/png")

    def test_source_database_error_is_error_and_does_not_create_resources(self):
        plain = valid_png_bytes()
        media = self.account / "msg/attach/d1/d2/Img"
        media.mkdir(parents=True)
        (media / "mapped.dat").write_bytes(plain)
        make_hardlink_db(self.account / "db_storage/hardlink/hardlink.db", [
            (hashlib.md5(plain).hexdigest(), "mapped.dat", len(plain), 1727000000, 1, 2)])
        def failing_provider(original, cancel=None):
            raise RuntimeError("synthetic snapshot failure")
        resolver = chat_media.ChatMediaResolver(self.account, failing_provider)
        assets = resolver.resolve({
            "base_type": 3, "content": '<msg><img md5="' + hashlib.md5(plain).hexdigest()
            + '" /></msg>'}, self.product)
        self.assertEqual(assets[0]["status"], "error")
        self.assertTrue(assets[0]["reason"])
        self.assertFalse((self.product / "resources").exists())

    def test_large_file_stream_cancel_before_publish(self):
        payload = b"a" * (3 * 1024 * 1024)
        media = self.account / "msg/file/user"
        media.mkdir(parents=True)
        source = media / "name.bin"
        source.write_bytes(payload)
        cancel = threading.Event()
        resolver = self._resolver()
        original_open, original_read_bytes = Path.open, Path.read_bytes
        original_copy = chat_media.ChatMediaResolver._copy
        copying, reads, written_sizes = False, [], []

        class ObservedReader:
            def __init__(self, stream):
                self.stream = stream

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return self.stream.__exit__(*args)

            def read(self, size):
                self_test.assertLessEqual(size, 1024 * 1024)
                block = self.stream.read(size)
                reads.append(len(block))
                if len(reads) == 2:
                    temporary = list(self_test.product.rglob(".chat-media-*.tmp"))
                    self_test.assertEqual(len(temporary), 1)
                    written_sizes.append(temporary[0].stat().st_size)
                    cancel.set()
                return block

        self_test = self

        def opening(path, *args, **kwargs):
            stream = original_open(path, *args, **kwargs)
            return ObservedReader(stream) if path == source and copying else stream

        def read_bytes(path):
            if path == source:
                raise AssertionError("Large source must be read in bounded chunks")
            return original_read_bytes(path)

        def copy(resolver_self, product, category, path, suffix, expected_md5, cancel):
            nonlocal copying
            copying = True
            try:
                return original_copy(resolver_self, product, category, path, suffix, expected_md5, cancel)
            finally:
                copying = False

        with mock.patch.object(Path, "open", opening), mock.patch.object(Path, "read_bytes", read_bytes), \
                mock.patch.object(chat_media.ChatMediaResolver, "_copy", copy):
            with self.assertRaises(chat_media.SnapshotCancelled):
                resolver.resolve({
                    "base_type": 49, "content_fields": {"kind": "file", "file_name": "name.bin"},
                    "content": '<msg><appmsg><type>6</type><appattach><filename>name.bin</filename></appattach></appmsg></msg>'},
                    self.product, cancel=cancel)
        self.assertGreaterEqual(len(reads), 2)
        self.assertGreaterEqual(written_sizes[0], 1024 * 1024)
        self.assertFalse((self.product / "resources").exists())

    def test_cancel_second_voice_write_retains_existing_files(self):
        silk = chat_voice.synthetic_silk_fixture()
        message = self.account / "db_storage/message/media_0.db"
        message.parent.mkdir(parents=True)
        with closing(sqlite3.connect(message)) as connection:
            connection.execute("CREATE TABLE VoiceInfo (svr_id INTEGER, voice_data BLOB)")
            connection.execute("INSERT INTO VoiceInfo VALUES (?, ?)", (7, silk))
            connection.commit()
        first = self._resolver().resolve({"base_type": 34, "server_id": "7"}, self.product)
        self.assertEqual(first[0]["status"], "available")
        original = self.product / first[0]["original_path"]
        playable = self.product / first[0]["path"]
        original_bytes = original.read_bytes()
        playable_bytes = playable.read_bytes()
        cancel = threading.Event()
        original_write = chat_media.ChatMediaResolver._write
        calls = []
        def write_second(resolver, product, category, payload, suffix, write_cancel):
            calls.append((category, suffix))
            result = original_write(resolver, product, category, payload, suffix, write_cancel)
            if len(calls) == 1:
                cancel.set()
                raise chat_media.SnapshotCancelled("cancelled")
            return result
        with mock.patch.object(chat_media.ChatMediaResolver, "_write", write_second):
            with self.assertRaises(chat_media.SnapshotCancelled):
                self._resolver().resolve({"base_type": 34, "server_id": "7"}, self.product, cancel=cancel)
        self.assertEqual(original.read_bytes(), original_bytes)
        self.assertEqual(playable.read_bytes(), playable_bytes)
