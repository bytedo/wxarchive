"""Local key hint tests use generated images and owned metadata directories."""
from __future__ import annotations

import hashlib
import io
import os
from pathlib import Path
import struct
import sys
import tempfile
import threading
import unittest
from unittest import mock

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
import chat_media_keys as hints_module
from chat_media_keys import LocalMediaKeyHints
from sns_snapshot import SnapshotCancelled
from wx_crypto import aes_cbc_encrypt_pkcs7, aes_ecb_encrypt_pkcs7


CODE = 1732517766
USERNAME = "wxid_synthetic_account"


def material(code=CODE, username=USERNAME):
    source = f"{code}{username}".encode()
    return (hashlib.md5(source).hexdigest()[:16].encode(), code & 255,
            hashlib.md5(source + b"EMOTICON").digest())


def image_bytes(format="PNG"):
    stream = io.BytesIO()
    Image.new("RGB", (24, 18), (37, 84, 69)).save(stream, format=format)
    return stream.getvalue()


def encrypted_image(raw=None, *, values=None, xor_size=0):
    raw = raw or image_bytes()
    aes, xor, _ = values or material()
    aes_size = min(32, len(raw) - xor_size)
    body = aes_ecb_encrypt_pkcs7(aes, raw[:aes_size])
    tail = bytes(value ^ xor for value in raw[-xor_size:]) if xor_size else b""
    return (b"\x07\x08V2\x08\x07" + struct.pack("<II", aes_size, xor_size) + b"\0"
            + body + raw[aes_size:len(raw) - xor_size] + tail)


def encrypted_sticker(raw=None, *, key=None):
    raw = raw or image_bytes("GIF")
    key = key or material()[2]
    return aes_cbc_encrypt_pkcs7(key, key, raw), hashlib.md5(raw).hexdigest()


class LocalHintTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="synthetic-media-hints-")
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.account = self.base / f"{USERNAME}_a4b8"
        self.account.mkdir()
        self.statistics = self.base / "statistics"
        self.statistics.mkdir()

    def file(self, code=CODE, suffix="synthetic"):
        path = self.statistics / f"key_{code}_{suffix}.statistic"
        path.write_bytes(b"This synthetic file must never be opened.")
        return path

    def hints(self, **options):
        options.setdefault("statistics_roots", (self.statistics,))
        return LocalMediaKeyHints(self.account, **options)

    def test_default_windows_location_uses_mocked_appdata(self):
        metadata = self.base / "Roaming/Tencent/xwechat/net/kvcomm"
        metadata.mkdir(parents=True)
        (metadata / f"key_{CODE}_synthetic.statistic").touch()
        with mock.patch.dict(os.environ, {"APPDATA": str(self.base / "Roaming")}, clear=True):
            hints = LocalMediaKeyHints(self.account)
            self.assertEqual(hints.image_material(encrypted_image()), material())

    def test_profile_fallback_is_bounded_and_does_not_require_home_discovery(self):
        metadata = self.base / "AppData/Roaming/Tencent/xwechat/net/kvcomm"
        metadata.mkdir(parents=True)
        (metadata / f"key_{CODE}_synthetic.statistic").touch()
        with mock.patch.dict(os.environ, {"USERPROFILE": str(self.base)}, clear=True):
            self.assertEqual(LocalMediaKeyHints(self.account).image_material(encrypted_image()), material())
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(Path, "home", side_effect=AssertionError):
            self.assertIsNone(LocalMediaKeyHints(self.account).image_material(encrypted_image()))

    def test_statistic_contents_are_never_read_and_image_is_fully_authenticated(self):
        self.file()
        with mock.patch("builtins.open", side_effect=AssertionError("No file-content reads")):
            self.assertEqual(self.hints().image_material(encrypted_image()), material())

    def test_explicit_account_username_is_candidate_only(self):
        self.file()
        hints = self.hints(account_username="wxid_different_account")
        self.assertEqual(hints.image_material(encrypted_image()), material())
        self.assertIsNone(hints.image_material(encrypted_image(values=material(username="wxid_other"))))

    def test_only_four_character_folder_suffix_is_removed_and_raw_name_remains_candidate(self):
        self.file()
        raw_username = self.account.name
        self.assertEqual(self.hints().image_material(encrypted_image(values=material(username=raw_username))),
                         material(username=raw_username))
        unusual = self.base / f"{USERNAME}_longsuffix"
        unusual.mkdir()
        hints = LocalMediaKeyHints(unusual, statistics_roots=(self.statistics,))
        self.assertIsNone(hints.image_material(encrypted_image()))
        self.assertEqual(hints.image_material(encrypted_image(values=material(username=unusual.name))),
                         material(username=unusual.name))

    def test_filename_metadata_for_other_account_does_not_authenticate_selected_account(self):
        self.file(CODE + 1)
        self.assertIsNone(self.hints().image_material(encrypted_image()))

    def test_unknown_placeholder_is_not_an_identity_candidate(self):
        self.file()
        unknown = self.base / "unknown"
        unknown.mkdir()
        hints = LocalMediaKeyHints(unknown, statistics_roots=(self.statistics,), account_username="unknown")
        self.assertIsNone(hints.image_material(encrypted_image(values=material(username="unknown"))))

    def test_full_png_and_webp_xor_tails_use_verified_numeric_code(self):
        self.file()
        for format in ("PNG", "WEBP", "JPEG", "GIF"):
            with self.subTest(format=format):
                payload = encrypted_image(image_bytes(format), xor_size=8)
                self.assertEqual(self.hints().image_material(payload), material())

    def test_wrong_xor_corrupt_padding_and_broken_image_are_rejected(self):
        self.file()
        wrong_xor = encrypted_image(image_bytes("PNG"), values=(material()[0], 12, material()[2]), xor_size=8)
        self.assertIsNone(self.hints().image_material(wrong_xor))
        payload = bytearray(encrypted_image())
        payload[62] ^= 1
        self.assertIsNone(self.hints().image_material(bytes(payload)))
        self.assertIsNone(self.hints().image_material(encrypted_image(image_bytes()[:-10])))

    def test_sticker_without_prior_image_requires_full_padding_and_xml_hash(self):
        self.file()
        payload, digest = encrypted_sticker()
        hints = self.hints()
        self.assertIsNone(hints.sticker_key(payload, ("0" * 32,)))
        self.assertEqual(hints.sticker_key(payload, ("0" * 32, digest.upper())), material()[2])
        self.assertIsNone(hints.sticker_key(payload[:-1], (digest,)))
        damaged = payload[:-1] + bytes([payload[-1] ^ 1])
        self.assertIsNone(hints.sticker_key(damaged, (digest,)))

    def test_sticker_and_image_keys_are_distinct_and_cached_keys_are_reverified(self):
        self.file()
        hints = self.hints()
        self.assertEqual(hints.image_material(encrypted_image()), material())
        self.file().unlink()
        payload, digest = encrypted_sticker()
        self.assertEqual(hints.sticker_key(payload, (digest,)), material()[2])
        self.assertNotEqual(material()[0], material()[2])
        self.assertIsNone(hints.sticker_key(payload, ("0" * 32,)))
        hints.clear()
        self.assertEqual(hints._materials, [])
        self.assertEqual(hints._sticker_keys, [])
        self.assertIsNone(hints.image_material(encrypted_image()))
        self.assertIsNone(hints.sticker_key(payload, (digest,)))

    def test_missing_or_malformed_hashes_cannot_authenticate_stickers(self):
        self.file()
        payload, digest = encrypted_sticker()
        for hashes in (None, (), ("invalid",), (digest + "\n",), {"aeskey": digest}):
            with self.subTest(hashes=hashes):
                self.assertIsNone(self.hints().sticker_key(payload, hashes))

    def test_statistic_filenames_are_dword_only_and_directories_are_excluded(self):
        for name in ("key_0_synthetic.statistic", "key_4294967296_synthetic.statistic",
                     "key_9999999999999_synthetic.statistic", "key_-1_synthetic.statistic",
                     f"key_{CODE}_synthetic.statistic.backup", f"prefix_key_{CODE}_synthetic.statistic"):
            (self.statistics / name).touch()
        (self.statistics / f"key_{CODE}_directory.statistic").mkdir()
        self.assertIsNone(self.hints().image_material(encrypted_image()))
        self.file()
        self.assertEqual(self.hints().image_material(encrypted_image()), material())

    def test_root_file_code_identity_and_payload_bounds(self):
        self.file()
        roots = [self.base / f"root{index}" for index in range(20)]
        hints = LocalMediaKeyHints(self.account, statistics_roots=roots)
        self.assertEqual(len(hints._roots), hints_module.MAX_ROOTS)
        self.assertLessEqual(len(hints._identities()), hints_module.MAX_IDENTITIES)
        with mock.patch.object(hints_module, "MAX_FILES", 0):
            self.assertIsNone(self.hints().image_material(encrypted_image()))
        with mock.patch.object(hints_module, "MAX_PAYLOAD_BYTES", 30):
            self.assertIsNone(self.hints().image_material(encrypted_image()))
        self.file(CODE + 1)
        with mock.patch.object(hints_module, "MAX_CODES", 1):
            self.assertEqual(len(self.hints()._codes(None)), 1)

    def test_unsafe_metadata_root_is_skipped_without_scanning(self):
        self.file()
        with mock.patch.object(hints_module, "_safe_directory", return_value=False), mock.patch.object(
                hints_module.os, "scandir", side_effect=AssertionError("Unsafe root must not be scanned")):
            self.assertIsNone(self.hints().image_material(encrypted_image()))

    def test_latest_codes_are_prioritized_and_negative_lookup_is_export_scoped(self):
        old = self.file(CODE + 1, "old")
        current = self.file(CODE, "current")
        os.utime(old, ns=(1000000000, 1000000000))
        os.utime(current, ns=(2000000000, 2000000000))
        with mock.patch.object(hints_module, "MAX_CODES", 1):
            hints = self.hints()
            self.assertEqual(hints.image_material(encrypted_image()), material())
        no_codes = self.base / "empty-statistics"
        no_codes.mkdir()
        hints = LocalMediaKeyHints(self.account, statistics_roots=(no_codes,))
        self.assertIsNone(hints.image_material(encrypted_image()))
        with mock.patch.object(hints_module.os, "scandir", side_effect=AssertionError("Repeat must use export-scoped metadata cache")):
            self.assertIsNone(hints.image_material(encrypted_image()))
        hints.clear()
        self.assertIsNone(hints._codes_cache)

    def test_sticker_format_prefix_rejects_large_padding_valid_nonimages(self):
        self.file()
        body = b"synthetic nonimage body" * 30000
        payload, digest = encrypted_sticker(body)
        self.assertIsNone(self.hints().sticker_key(payload, (digest,)))

    def test_cancel_is_checked_before_any_directory_or_crypto_work(self):
        cancel = threading.Event()
        cancel.set()
        with mock.patch.object(hints_module.os, "scandir", side_effect=AssertionError):
            with self.assertRaises(SnapshotCancelled):
                self.hints().image_material(encrypted_image(), cancel=cancel)
            payload, digest = encrypted_sticker()
            with self.assertRaises(SnapshotCancelled):
                self.hints().sticker_key(payload, (digest,), cancel=cancel)


if __name__ == "__main__":
    unittest.main()
