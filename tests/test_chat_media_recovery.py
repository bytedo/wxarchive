"""Resolver-to-product regression using public WeChat 4 schema/layout fixtures.

All files/SQLite rows and AES keys are newly synthetic. This suite uses no live
processes, user accounts, FFmpeg on PATH or downloaded user media. See pinned
public schema sources cited in test_chat_media_index.py.
"""
from __future__ import annotations

from contextlib import closing
import copy
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest
import wave

from PIL import Image

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))
sys.path.insert(0, str(APP / "backend"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import chat_archive  # noqa: E402
import chat_media  # noqa: E402
import chat_media_index  # noqa: E402
from sns_snapshot import SnapshotCancelled  # noqa: E402
from test_chat_media_index import packed, resource_db, resource_row  # noqa: E402


STORAGE_A = "a1" * 16
STORAGE_B = "b2" * 16
SYNTHETIC_IMAGE_KEY = b"synthetic-key-16"


def picture(color=(60, 110, 75), format="PNG"):
    stream = io.BytesIO()
    Image.new("RGB", (24, 16), color).save(stream, format=format)
    return stream.getvalue()


def pcm_wave():
    stream = io.BytesIO()
    with wave.open(stream, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(24000)
        audio.writeframes(b"\x20\x00" * 2400)
    return stream.getvalue()


def v2_container(plain, *, key=SYNTHETIC_IMAGE_KEY, xor_tail=0, xor_key=0x5A):
    from wx_crypto import aes_ecb_encrypt_pkcs7
    prefix = plain[:16]
    encrypted = aes_ecb_encrypt_pkcs7(key, prefix)
    middle = plain[16:len(plain) - xor_tail] if xor_tail else plain[16:]
    tail = bytes(byte ^ xor_key for byte in plain[-xor_tail:]) if xor_tail else b""
    return (b"\x07\x08V2\x08\x07" + len(prefix).to_bytes(4, "little")
            + xor_tail.to_bytes(4, "little") + b"\x00" + encrypted + middle + tail)


class PublicMediaRecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="public-media-recovery-synthetic-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.account = self.root / "account"
        self.product = self.root / "product"
        self.product.mkdir()
        self.provider_calls = []
        self.snapshots = self.root / "snapshots"
        self.snapshots.mkdir()
        self.peer = "synthetic-peer"
        self.other = "synthetic-other"

    def provider(self, original, cancel=None):
        self.provider_calls.append(Path(original))
        identity = hashlib.sha256(str(original).encode()).hexdigest()
        snapshot = self.snapshots / (identity + ".sqlite")
        if not snapshot.exists():
            snapshot.write_bytes(Path(original).read_bytes())
        return snapshot

    def resolver(self, **kwargs):
        return chat_media.ChatMediaResolver(self.account, self.provider, **kwargs)

    def record(self, *, storage=STORAGE_A, content="<msg><img/></msg>", **changes):
        result = {"base_type": 3, "local_type": "3", "server_id": "9007199254740993", "sort_seq": "23",
                  "local_id": "23", "create_time": 1794009600, "time": 1794009600,
                  "conversation_username": self.peer, "source_shard": "synthetic-shard-0",
                  "sender_username": self.peer, "sender": self.peer,
                  "content": content, "summary": "[图片]", "parse_status": "ok"}
        if storage is not None:
            result["media_reference"] = chat_media_index.parse_packed_media(packed(storage), "image")
        result.update(changes)
        return result

    def image_file(self, payload, *, storage=STORAGE_A, variant="", peer=None, month="2026-12", name=None):
        chat_hash = hashlib.md5((peer or self.peer).encode()).hexdigest()
        path = self.account / "msg" / "attach" / chat_hash / month / "Img" / (name or storage + variant + ".dat")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        return path

    def hardlink(self, rows, *, version=3, kind="image", extra_versions=()):
        path = self.account / "db_storage" / "hardlink" / "hardlink.db"
        path.parent.mkdir(parents=True, exist_ok=True)
        peer_hash = hashlib.md5(self.peer.encode()).hexdigest()
        other_hash = hashlib.md5(self.other.encode()).hexdigest()
        with closing(sqlite3.connect(path)) as connection:
            connection.execute("CREATE TABLE dir2id(username TEXT)")
            connection.executemany("INSERT INTO dir2id(rowid,username) VALUES(?,?)",
                                   [(7, peer_hash), (11, "2026-12"), (19, other_hash), (23, "2026-11")])
            for table_version in (version, *extra_versions):
                connection.execute(f"CREATE TABLE {kind}_hardlink_info_v{table_version}("
                                   "md5 TEXT,file_name TEXT,file_size INTEGER,modify_time INTEGER,dir1 INTEGER,dir2 INTEGER)")
            connection.executemany(f"INSERT INTO {kind}_hardlink_info_v{version} VALUES(?,?,?,?,?,?)", rows)
            connection.commit()
        return path

    def resource(self, *, storage=STORAGE_A, chat_id=7, local_id=23, stamp=1794009600, local_type=3):
        path = self.account / "db_storage" / "message" / "message_resource.db"
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path)) as connection:
            resource_db(connection)
            resource_row(connection, chat_id=chat_id, local_id=local_id, create_time=stamp,
                         local_type=local_type, blob=packed(storage, source="resource"))
            connection.commit()
        return path

    def recovered_image(self, record, expected, *, resolver=None):
        before = copy.deepcopy(record)
        asset = (resolver or self.resolver()).resolve(record, self.product)[0]
        self.assertEqual(asset["status"], "available", asset)
        self.assertEqual(asset["kind"], "image")
        path = self.product / asset["path"]
        self.assertEqual(path.read_bytes(), expected)
        self.assertEqual(asset["sha256"], hashlib.sha256(expected).hexdigest())
        self.assertTrue(asset["path"].startswith("resources/images/"))
        with Image.open(path) as image:
            self.assertEqual(image.size, (24, 16))
            image.load()
        self.assertEqual(record, before, "Resolver must not rewrite the original record")
        return asset

    def test_message_packed_reference_restores_image_without_xml_local_identifiers(self):
        payload = picture()
        self.image_file(payload)
        self.recovered_image(self.record(), payload)

    def test_packed_reference_takes_priority_over_different_xml_storage_and_filename(self):
        payload, wrong = picture(), picture((190, 20, 30))
        self.image_file(payload)
        self.image_file(wrong, storage=STORAGE_B)
        content = f'<msg><img md5="{hashlib.md5(wrong).hexdigest()}" filename="{STORAGE_B}.dat"/></msg>'
        self.recovered_image(self.record(content=content), payload)

    def test_xml_original_md5_differs_from_storage_id_with_v3_hardlink_content_checksum(self):
        payload = picture()
        checksum = hashlib.md5(payload).hexdigest()
        self.assertNotEqual(checksum, STORAGE_A)
        self.image_file(payload)
        source = self.hardlink([(checksum, STORAGE_A + ".dat", len(payload), 1794009600, 7, 11)])
        source_sha = hashlib.sha256(source.read_bytes()).hexdigest()
        asset = self.recovered_image(self.record(content=f'<msg><img md5="{checksum}"/></msg>'), payload)
        self.assertEqual(asset["quality"], "full_image")
        self.assertEqual(asset["full_image_status"], "available")
        self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(), source_sha)

    def test_v3_and_v4_content_index_maps_md5_only_xml_to_random_filename(self):
        for version in (3, 4):
            with self.subTest(version=version):
                payload = picture()
                checksum = hashlib.md5(payload).hexdigest()
                self.image_file(payload, name="mapped-random.dat")
                db = self.hardlink([(checksum, "mapped-random.dat", len(payload), 1794009600, 7, 11)], version=version)
                self.recovered_image(self.record(storage=None, content=f'<msg><img md5="{checksum}"/></msg>'), payload)
                db.unlink()
                for snapshot in self.snapshots.iterdir():
                    snapshot.unlink()

    def test_hardlink_checksum_without_original_xml_md5_does_not_claim_original_quality(self):
        payload = picture()
        self.image_file(payload)
        self.hardlink([(hashlib.md5(payload).hexdigest(), STORAGE_A + ".dat", len(payload), 1794009600, 7, 11)])
        asset = self.recovered_image(self.record(), payload)
        self.assertEqual(asset["quality"], "local_cache")
        self.assertEqual(asset["full_image_status"], "unknown")

    def test_hardlink_content_checksum_mismatch_is_not_available(self):
        payload = picture()
        self.image_file(payload)
        self.hardlink([(hashlib.md5(picture((255, 0, 0))).hexdigest(), STORAGE_A + ".dat", len(payload), 1794009600, 7, 11)])
        asset = self.resolver().resolve(self.record(), self.product)[0]
        self.assertEqual((asset["status"], asset["error_code"]), ("error", "media_identity_mismatch"))
        self.assertIsNone(asset["path"])

    def test_resource_database_fallback_restores_xml_without_identifiers(self):
        payload = picture()
        self.image_file(payload)
        source = self.resource()
        self.recovered_image(self.record(storage=None), payload)
        self.assertIn(source, self.provider_calls)

    def test_message_packed_reference_does_not_read_separate_resource_database(self):
        payload = picture()
        self.image_file(payload)
        resource_path = self.resource(storage=STORAGE_B)
        self.recovered_image(self.record(), payload)
        self.assertNotIn(resource_path, self.provider_calls)

    def test_resource_reference_rejects_other_chat_time_and_full_type(self):
        payload = picture()
        self.image_file(payload)
        for changes in ({"chat_id": 19}, {"stamp": 1794096000}, {"local_type": (1 << 32) | 3}):
            with self.subTest(changes=changes):
                source = self.resource(**changes)
                asset = self.resolver().resolve(self.record(storage=None), self.product)[0]
                self.assertEqual(asset["status"], "missing")
                self.assertEqual(asset["error_code"], "media_reference_missing")
                self.assertIsNone(asset["path"])
                source.unlink()
                for snapshot in self.snapshots.iterdir():
                    snapshot.unlink()

    def test_resource_reference_conflicting_exact_rows_reports_ambiguous(self):
        path = self.resource()
        with closing(sqlite3.connect(path)) as connection:
            resource_row(connection, blob=packed(STORAGE_B, source="resource"))
            connection.commit()
        asset = self.resolver().resolve(self.record(storage=None), self.product)[0]
        self.assertEqual((asset["status"], asset["error_code"]), ("error", "media_ambiguous"))
        self.assertFalse((self.product / "resources").exists())

    def test_cross_month_storage_path_stays_inside_target_chat(self):
        payload = picture()
        self.image_file(payload, month="2025-08")
        self.image_file(picture((255, 0, 0)), peer=self.other, month="2026-11")
        self.recovered_image(self.record(), payload)

    def test_matching_storage_in_other_chat_never_satisfies_reference(self):
        self.image_file(picture(), peer=self.other)
        asset = self.resolver().resolve(self.record(), self.product)[0]
        self.assertEqual(asset["status"], "missing")
        self.assertEqual(asset["error_code"], "media_file_missing")

    def test_cross_month_hd_cache_is_available_without_full_image_claim(self):
        payload = picture()
        self.image_file(payload, variant="_h", month="2025-09")
        asset = self.recovered_image(self.record(), payload)
        self.assertEqual(asset["quality"], "thumbnail")
        self.assertEqual(asset["full_image_status"], "missing")
        self.assertTrue(asset.get("reason"))

    def test_cross_month_thumbnail_cache_is_available_without_full_image_claim(self):
        payload = picture()
        self.image_file(payload, variant="_t", month="2025-09")
        asset = self.recovered_image(self.record(), payload)
        self.assertEqual(asset["quality"], "thumbnail")
        self.assertEqual(asset["full_image_status"], "missing")

    def test_available_full_storage_precedes_hd_and_thumbnail(self):
        full = picture()
        self.image_file(full)
        self.image_file(picture((20, 30, 40)), variant="_h")
        self.image_file(picture((50, 60, 70)), variant="_t")
        asset = self.recovered_image(self.record(), full)
        self.assertNotEqual(asset["quality"], "thumbnail")

    def test_xml_terminal_msgsource_does_not_hide_image_reference(self):
        payload = picture()
        checksum = hashlib.md5(payload).hexdigest()
        self.image_file(payload, name="xml-image.dat")
        self.hardlink([(checksum, "xml-image.dat", len(payload), 1794009600, 7, 11)])
        xml = f'<msg><img md5="{checksum}"/></msg>\n<msgsource><signature>synthetic-opaque-key</signature></msgsource>'
        self.recovered_image(self.record(storage=None, content=xml), payload)

    def test_group_prefix_and_terminal_msgsource_preserve_reference(self):
        payload = picture()
        checksum = hashlib.md5(payload).hexdigest()
        self.image_file(payload, name="xml-group.dat")
        self.hardlink([(checksum, "xml-group.dat", len(payload), 1794009600, 7, 11)])
        xml = f'synthetic-sender:\r\n<msg><img md5="{checksum}"/></msg>\n<msgsource><signature>synthetic-opaque-key</signature></msgsource>'
        self.recovered_image(self.record(storage=None, content=xml,
            content_fields={"group_sender_protocol_prefix": "synthetic-sender"}), payload)

    def test_public_media_db_without_number_and_svr_id_restores_wav(self):
        payload = pcm_wave()
        path = self.account / "db_storage" / "message" / "media.db"
        path.parent.mkdir(parents=True)
        with closing(sqlite3.connect(path)) as connection:
            connection.execute("CREATE TABLE VoiceInfo(svr_id INTEGER,voice_data BLOB)")
            connection.execute("INSERT INTO VoiceInfo VALUES(?,?)", (42, payload))
            connection.commit()
        record = {"base_type": 34, "server_id": "42", "content": "<msg><voicemsg/></msg>"}
        asset = self.resolver().resolve(record, self.product)[0]
        self.assertEqual((asset["status"], asset["mime_type"]), ("available", "audio/wav"))
        self.assertEqual((self.product / asset["path"]).read_bytes(), payload)
        self.assertIn(path, self.provider_calls)

    def test_media_db_signed_sqlite_svr_id_matches_exact_unsigned_record(self):
        payload = pcm_wave()
        server_id = (1 << 63) + 17
        path = self.account / "db_storage" / "message" / "media.db"
        path.parent.mkdir(parents=True)
        with closing(sqlite3.connect(path)) as connection:
            connection.execute("CREATE TABLE VoiceInfo(svr_id INTEGER,voice_data BLOB)")
            connection.execute("INSERT INTO VoiceInfo VALUES(?,?)", (server_id - (1 << 64), payload))
            connection.commit()
        asset = self.resolver().resolve({"base_type": 34, "server_id": str(server_id)}, self.product)[0]
        self.assertEqual(asset["status"], "available")
        self.assertEqual((self.product / asset["path"]).read_bytes(), payload)

    def test_signed_negative_record_svr_id_restores_wav_without_changing_raw_id(self):
        payload = pcm_wave()
        path = self.account / "db_storage" / "message" / "media.db"
        path.parent.mkdir(parents=True)
        signed_ids = (-(1 << 63), -1)
        with closing(sqlite3.connect(path)) as connection:
            connection.execute("CREATE TABLE VoiceInfo(svr_id INTEGER,voice_data BLOB)")
            connection.executemany("INSERT INTO VoiceInfo VALUES(?,?)", [(value, payload) for value in signed_ids])
            connection.commit()
        for signed in signed_ids:
            for raw_id in (signed, str(signed)):
                with self.subTest(raw_id=raw_id):
                    record = {"base_type": 34, "server_id": raw_id}
                    original_json = json.dumps(record)
                    asset = self.resolver().resolve(record, self.product)[0]
                    self.assertEqual((asset["status"], asset["mime_type"]), ("available", "audio/wav"))
                    self.assertEqual((self.product / asset["path"]).read_bytes(), payload)
                    self.assertEqual(json.dumps(record), original_json)

    def test_v2_zero_xor_tail_png_restores_with_image_key_provider(self):
        payload = picture()
        encoded = v2_container(payload)
        self.image_file(encoded)
        calls = []
        def key_provider(source, cancel=None):
            calls.append(source)
            return SYNTHETIC_IMAGE_KEY
        self.recovered_image(self.record(), payload, resolver=self.resolver(image_key_provider=key_provider))
        self.assertEqual(calls, [encoded])

    def test_v2_jpeg_aes_middle_and_xor_tail_restores(self):
        payload = picture(format="JPEG")
        encoded = v2_container(payload, xor_tail=2)
        self.image_file(encoded)
        self.recovered_image(self.record(), payload,
                             resolver=self.resolver(image_key_provider=lambda payload, cancel=None: SYNTHETIC_IMAGE_KEY))

    def test_v2_missing_key_reports_key_unavailable_without_fake_resource(self):
        encrypted = v2_container(picture())
        self.image_file(encrypted)
        asset = self.resolver(image_key_provider=lambda payload, cancel=None: None).resolve(self.record(), self.product)[0]
        self.assertEqual((asset["status"], asset["error_code"]), ("unsupported", "image_key_unavailable"))
        self.assertIsNone(asset["path"])
        original = self.product / asset["original_path"]
        self.assertEqual(original.read_bytes(), encrypted)
        self.assertEqual(asset["original_sha256"], hashlib.sha256(encrypted).hexdigest())
        self.assertEqual(asset["original_byte_length"], len(encrypted))
        self.assertEqual(list((self.product / "resources" / "images").iterdir()), [original])

    def test_v2_wrong_key_never_publishes_available_image(self):
        encrypted = v2_container(picture())
        self.image_file(encrypted)
        asset = self.resolver(image_key_provider=lambda payload, cancel=None: b"wrong-key-000000").resolve(self.record(), self.product)[0]
        self.assertNotEqual(asset["status"], "available")
        self.assertIsNone(asset["path"])
        original = self.product / asset["original_path"]
        self.assertEqual(original.read_bytes(), encrypted)
        self.assertEqual(asset["original_sha256"], hashlib.sha256(encrypted).hexdigest())
        self.assertEqual(list((self.product / "resources" / "images").iterdir()), [original])

    def test_v2_full_key_missing_thumbnail_retains_original_asset_reference(self):
        encrypted, thumb = v2_container(picture()), picture((35, 70, 100))
        self.image_file(encrypted)
        self.image_file(thumb, variant="_t")
        asset = self.recovered_image(self.record(), thumb,
            resolver=self.resolver(image_key_provider=lambda payload, cancel=None: None))
        self.assertEqual(asset["quality"], "thumbnail")
        self.assertEqual(asset["full_image_error_code"], "image_key_unavailable")
        self.assertEqual((self.product / asset["original_path"]).read_bytes(), encrypted)
        self.assertEqual(asset["original_sha256"], hashlib.sha256(encrypted).hexdigest())

    def test_export_thumbnail_fallback_inventories_preserved_full_original(self):
        encrypted, thumb = v2_container(picture()), picture((35, 70, 100))
        self.image_file(encrypted)
        self.image_file(thumb, variant="_t")
        record = self.record()
        resolver = self.resolver(image_key_provider=lambda payload, cancel=None: None)
        source = {"conversation": {"id": "chat:synthetic", "username": self.peer,
                  "title": "合成缩略图", "display_name": "合成缩略图", "is_group": False,
                  "message_count": 1, "decode_errors": 0}, "participants": [], "assets": {},
                  "resolve_media": resolver.resolve,
                  "iter_messages": lambda cancel=None: iter([{"message_id": "synthetic-id", "record_index": 0, "record": record}])}
        result = chat_archive.export_conversations(self.root / "exports", [source],
            account={"id": "account:synthetic", "synthetic": True},
            cache={"revision": "synthetic-revision", "account_id": "account:synthetic", "synthetic": True},
            exported_at="2026-11-09T13:00:00+08:00")
        exported = json.loads(Path(result["json_path"]).read_text("utf-8"))
        asset = exported["messages"][0]["media_assets"][0]
        product = Path(result["path"])
        self.assertEqual((product / asset["path"]).read_bytes(), thumb)
        self.assertEqual((product / asset["original_path"]).read_bytes(), encrypted)
        resources = {item["relative_path"] for item in result["resources"]}
        self.assertEqual(resources, {asset["path"], asset["original_path"]})

    def test_full_and_hd_key_missing_thumbnail_retains_both_original_sources(self):
        full = v2_container(picture())
        hd = v2_container(picture((20, 30, 40)))
        thumb = picture((35, 70, 100))
        self.image_file(full)
        self.image_file(hd, variant="_h")
        self.image_file(thumb, variant="_t")
        asset = self.recovered_image(self.record(), thumb,
            resolver=self.resolver(image_key_provider=lambda payload, cancel=None: None))
        originals = [asset["original_path"]] + [item["path"] for item in asset.get("recovery_sources", [])]
        self.assertEqual({(self.product / name).read_bytes() for name in originals}, {full, hd})
        referenced = set(originals) | {asset["path"]}
        written = {path.relative_to(self.product).as_posix() for path in (self.product / "resources").rglob("*") if path.is_file()}
        self.assertEqual(written, referenced)

    def test_archive_full_and_hd_failures_thumbnail_fallback_inventories_all_sources(self):
        full = v2_container(picture())
        hd = v2_container(picture((20, 30, 40)))
        thumb = picture((35, 70, 100))
        self.image_file(full)
        self.image_file(hd, variant="_h")
        self.image_file(thumb, variant="_t")
        record = self.record()
        resolver = self.resolver(image_key_provider=lambda payload, cancel=None: None)
        source = {"conversation": {"id": "chat:synthetic", "username": self.peer,
                  "title": "合成多原件", "display_name": "合成多原件", "is_group": False,
                  "message_count": 1, "decode_errors": 0}, "participants": [], "assets": {},
                  "resolve_media": resolver.resolve,
                  "iter_messages": lambda cancel=None: iter([{"message_id": "synthetic-id", "record_index": 0, "record": record}])}
        result = chat_archive.export_conversations(self.root / "exports", [source],
            account={"id": "account:synthetic", "synthetic": True},
            cache={"revision": "synthetic-revision", "account_id": "account:synthetic", "synthetic": True},
            exported_at="2026-11-09T13:00:00+08:00")
        exported = json.loads(Path(result["json_path"]).read_text("utf-8"))
        asset = exported["messages"][0]["media_assets"][0]
        originals = [asset["original_path"]] + [item["path"] for item in asset.get("recovery_sources", [])]
        product = Path(result["path"])
        self.assertEqual({(product / name).read_bytes() for name in originals}, {full, hd})
        self.assertEqual({item["relative_path"] for item in result["resources"]}, set(originals) | {asset["path"]})

    def test_wxgf_converted_image_preserves_source_checksum_and_original_bytes(self):
        from test_chat_image_conversion import encode_hevc, wxgf
        source = wxgf(encode_hevc())
        checksum = hashlib.md5(source).hexdigest()
        self.image_file(source)
        self.hardlink([(checksum, STORAGE_A + ".dat", len(source), 1794009600, 7, 11)])
        asset = self.resolver().resolve(self.record(content=f'<msg><img md5="{checksum}"/></msg>'), self.product)[0]
        self.assertEqual((asset["status"], asset["mime_type"]), ("available", "image/png"))
        self.assertEqual((self.product / asset["original_path"]).read_bytes(), source)
        self.assertEqual(asset["original_sha256"], hashlib.sha256(source).hexdigest())
        converted = (self.product / asset["path"]).read_bytes()
        self.assertNotEqual(hashlib.md5(converted).hexdigest(), checksum)
        with Image.open(io.BytesIO(converted)) as image:
            self.assertEqual(image.size, (32, 24))

    def test_wxgf_thumbnail_original_and_encrypted_full_both_enter_export_inventory(self):
        from test_chat_image_conversion import encode_hevc, wxgf
        full, thumb_wxgf = v2_container(picture()), wxgf(encode_hevc())
        self.image_file(full)
        self.image_file(thumb_wxgf, variant="_t")
        record = self.record()
        resolver = self.resolver(image_key_provider=lambda payload, cancel=None: None)
        source = {"conversation": {"id": "chat:synthetic", "username": self.peer,
                  "title": "合成双格式原件", "display_name": "合成双格式原件", "is_group": False,
                  "message_count": 1, "decode_errors": 0}, "participants": [], "assets": {},
                  "resolve_media": resolver.resolve,
                  "iter_messages": lambda cancel=None: iter([{"message_id": "synthetic-id", "record_index": 0, "record": record}])}
        result = chat_archive.export_conversations(self.root / "exports", [source],
            account={"id": "account:synthetic", "synthetic": True},
            cache={"revision": "synthetic-revision", "account_id": "account:synthetic", "synthetic": True},
            exported_at="2026-11-09T13:00:00+08:00")
        exported = json.loads(Path(result["json_path"]).read_text("utf-8"))
        asset = exported["messages"][0]["media_assets"][0]
        product = Path(result["path"])
        self.assertEqual(asset["quality"], "thumbnail")
        originals = [asset["original_path"]] + [item["path"] for item in asset.get("recovery_sources", [])]
        self.assertEqual({(product / name).read_bytes() for name in originals}, {full, thumb_wxgf})
        self.assertEqual({item["relative_path"] for item in result["resources"]}, set(originals) | {asset["path"]})
        page = Path(result["html_path"]).read_text("utf-8")
        self.assertIn(asset["path"], page)
        for path in originals:
            self.assertNotIn(path, page)

    def test_key_provider_cancellation_keeps_source_and_rolls_back_product(self):
        source = self.image_file(v2_container(picture()))
        original = source.read_bytes()
        cancel = threading.Event()
        def key_provider(payload, cancel=None):
            cancel.set()
            raise SnapshotCancelled()
        with self.assertRaises(SnapshotCancelled):
            self.resolver(image_key_provider=key_provider).resolve(self.record(), self.product, cancel=cancel)
        self.assertEqual(source.read_bytes(), original)
        self.assertFalse((self.product / "resources").exists())

    def test_malformed_trusted_reference_has_explicit_code_without_guessing_xml(self):
        asset = self.resolver().resolve(self.record(media_reference={"kind": "image", "md5": "bad", "source": "message_packed_info"}), self.product)[0]
        self.assertEqual((asset["status"], asset["error_code"]), ("error", "media_reference_invalid"))

    def test_actual_export_html_json_and_resource_inventory_share_recovered_image(self):
        payload = picture()
        source_file = self.image_file(payload)
        record = self.record()
        original = copy.deepcopy(record)
        resolver = self.resolver()
        source = {"conversation": {"id": "chat:synthetic", "username": self.peer,
                  "title": "合成公开媒体", "display_name": "合成公开媒体", "is_group": False,
                  "message_count": 1, "decode_errors": 0}, "participants": [], "assets": {},
                  "resolve_media": resolver.resolve,
                  "iter_messages": lambda cancel=None: iter([{"message_id": "synthetic-id", "record_index": 0, "record": record}])}
        result = chat_archive.export_conversations(self.root / "exports", [source],
            account={"id": "account:synthetic", "synthetic": True},
            cache={"revision": "synthetic-revision", "account_id": "account:synthetic", "synthetic": True},
            exported_at="2026-11-09T13:00:00+08:00")
        self.assertFalse(result["partial"])
        exported = json.loads(Path(result["json_path"]).read_text("utf-8"))
        media = exported["messages"][0]["media_assets"][0]
        path = Path(result["path"]) / media["path"]
        self.assertEqual(path.read_bytes(), payload)
        self.assertIn(media["path"], Path(result["html_path"]).read_text("utf-8"))
        self.assertTrue(any(item["relative_path"] == media["path"] and item["sha256"] == media["sha256"] for item in result["resources"]))
        self.assertEqual(exported["messages"][0]["media_reference"], original["media_reference"])
        self.assertEqual(record, original)
        self.assertEqual(source_file.read_bytes(), payload)


if __name__ == "__main__":
    unittest.main()
