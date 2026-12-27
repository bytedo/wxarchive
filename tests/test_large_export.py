"""Large-export regression tests using synthetic data; no Weixin or CDN access.

The decoder test runs the bundled Node/WASM against small encrypted PNG fixtures.
All database, network-response and author data in this file are synthetic.
"""
from __future__ import annotations

import concurrent.futures
import contextlib
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import xml.etree.ElementTree as ET
import zlib

APP_DIR = Path(__file__).resolve().parents[1]
TEST_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(APP_DIR))
sys.path.insert(0, str(APP_DIR / "backend"))
import batch_sns_export as batch

SELECTED = "synthetic_selected_author"


def workspace():
    return tempfile.TemporaryDirectory(prefix="Large QA 中文 ", dir=TEST_DIR)


def record_xml(tid, *, username=SELECTED, comment_time=None, extra_size=0):
    root = ET.Element("SnsObject")
    timeline = ET.SubElement(root, "TimelineObject")
    for name, value in [("id", tid), ("username", username), ("createTime", 1720000000 + tid),
                        ("contentDesc", f"synthetic selected record {tid}"), ("private", 0)]:
        ET.SubElement(timeline, name).text = str(value)
    content = ET.SubElement(timeline, "ContentObject")
    ET.SubElement(content, "type").text = "1"
    ET.SubElement(content, "mediaList")
    local = ET.SubElement(root, "LocalExtraInfo")
    ET.SubElement(local, "nickname").text = "合成测试作者"
    if comment_time is not None:
        comments = ET.SubElement(root, "comment_user_list")
        comment = ET.SubElement(comments, "user_comment")
        ET.SubElement(comment, "nickname").text = "合成评论者"
        ET.SubElement(comment, "content").text = "synthetic visible comment"
        ET.SubElement(comment, "create_time").text = comment_time
    if extra_size:
        ET.SubElement(root, "unrelated_extension_metadata").text = "x" * extra_size
    return ET.tostring(root, encoding="utf-8")


def large_database(path, *, valid_records=300, corrupt_records=False):
    with contextlib.closing(sqlite3.connect(path)) as connection:
        connection.executescript("""
          CREATE TABLE SnsTimeLine(tid INTEGER PRIMARY KEY,user_name TEXT,content TEXT,pack_info_buf TEXT);
          CREATE TABLE SnsUserTimeLineBreakFlagV2(tid INTEGER,tid_heigh_bit INTEGER,tid_low_bit INTEGER,break_flag INTEGER,user_name TEXT);
        """)
        connection.executemany("INSERT INTO SnsTimeLine(tid,user_name,content) VALUES(?,?,?)",
                               [(tid, SELECTED, record_xml(tid)) for tid in range(1, valid_records + 1)])
        if corrupt_records:
            corrupted = [b"<SnsObject><TimelineObject>", b"\xff\xfeinvalid utf8",
                         b"\x28\xb5\x2f\xfdtruncated frame", record_xml(904, extra_size=2_100_000)]
            connection.executemany("INSERT INTO SnsTimeLine(tid,user_name,content) VALUES(?,?,?)",
                                   [(901 + index, SELECTED, content) for index, content in enumerate(corrupted)])
        # An unrelated large malformed row must never be loaded for this target.
        connection.execute("INSERT INTO SnsTimeLine(tid,user_name,content) VALUES(?,?,?)",
                           (1000, "synthetic_other_author", b"\xff" * 2_100_000))
        connection.commit()


def media_posts(count, *, media_per_post=1):
    posts = []
    for number in range(1, count + 1):
        posts.append({
            "id": str(number), "datetime": "2026-10-25 12:34:56", "username": SELECTED,
            "author": "合成测试作者", "text": f"synthetic selected record {number}", "media": [],
            "_media": [{"id": str(number * 1000 + index), "index": index, "type": "2",
                        "url": f"https://mmbiz.qpic.cn/synthetic/{number}/{index}",
                        "url_attributes": {"key": "424242"}, "thumb": "", "thumb_attributes": {},
                        "video_seed": None} for index in range(media_per_post)],
        })
    return posts


def media_filename(post, md, extension="png"):
    return "20261025123456_" + post["id"] + "_" + str(md["index"] + 1) + "." + extension


def tiny_png():
    """Build an actual deterministic RGB PNG using standard PNG chunks and CRCs."""
    def chunk(kind, payload):
        return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF)
    pixels = b"".join(b"\x00" + bytes((x * 19 + y * 7 + channel * 71) % 256
                                      for x in range(16) for channel in range(3)) for y in range(16))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">2I5B", 16, 16, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(pixels)) + chunk(b"IEND", b""))


class MemoryResponse(io.BytesIO):
    url = "https://mmbiz.qpic.cn/synthetic/fixture"


class LargeRecordParsingTests(unittest.TestCase):
    def test_three_hundred_good_records_survive_four_damaged_records_with_counts(self):
        with workspace() as temporary:
            directory = Path(temporary)
            database = directory / "sns.sqlite"
            large_database(database, corrupt_records=True)
            with mock.patch.object(batch, "urlopen", side_effect=AssertionError("Unexpected network access")):
                report = batch.export(database, SELECTED, directory / "archive",
                                      APP_DIR / "resources" / "wechat_wasm", bundled_only=True)
            ids = {post["id"] for post in report["posts"]}
            self.assertTrue({str(number) for number in range(1, 301)} <= ids)
            self.assertTrue(all(post["username"] == SELECTED for post in report["posts"]))
            diagnostics = report["record_diagnostics"]
            self.assertEqual(diagnostics["records_total"], 304)
            self.assertEqual(diagnostics["records_loaded"] + diagnostics["records_skipped"], 304)
            self.assertGreaterEqual(diagnostics["records_skipped"], 3)
            self.assertLessEqual(diagnostics["records_skipped"], 4)
            diagnostics_text = json.dumps(diagnostics, ensure_ascii=False)
            self.assertNotIn("synthetic selected record", diagnostics_text)
            self.assertNotIn("<SnsObject>", diagnostics_text)
            self.assertTrue((directory / "archive" / "manifest.json").is_file())

    def test_invalid_numeric_xml_control_references_are_removed_without_losing_post(self):
        content = record_xml(1).replace(b"synthetic selected record 1",
                                        b"start &#3; middle &#x03; end &#10; &#x1F600; &amp;")
        post = batch.parse_post(1, content)
        self.assertEqual(post["text"], "start  middle  end \n \U0001f600 &")
        self.assertTrue(post.get("parse_warnings"), "Cleaning invalid XML characters needs a diagnostic")

    def test_bad_optional_comment_timestamps_keep_post_and_visible_comment(self):
        for value in ["not-a-timestamp", str(2**100), "-9999999999999999999", ""]:
            with self.subTest(kind="bad optional timestamp", length=len(value)):
                post = batch.parse_post(1, record_xml(1, comment_time=value))
                self.assertEqual(post["text"], "synthetic selected record 1")
                self.assertEqual(post["comments"][0]["content"], "synthetic visible comment")
                self.assertIsInstance(post["comments"][0]["create_time_str"], str)
                self.assertTrue(post.get("parse_warnings"), "Malformed optional metadata needs a visible diagnostic")

    def test_large_unrelated_metadata_never_aborts_remaining_profile(self):
        with workspace() as temporary:
            directory = Path(temporary)
            database = directory / "sns.sqlite"
            large_database(database, valid_records=301)
            with contextlib.closing(sqlite3.connect(database)) as connection:
                connection.execute("UPDATE SnsTimeLine SET content=? WHERE tid=151",
                                   (record_xml(151, extra_size=2_100_000),))
                connection.commit()
            ordinary, extra, _flags = batch.load_posts(database, SELECTED)
            self.assertFalse(extra)
            self.assertGreaterEqual(len(ordinary), 300)
            self.assertIn("301", {post["id"] for post in ordinary})


class LargeMediaFailureTests(unittest.TestCase):
    def test_permission_denied_reading_one_existing_media_is_local_to_that_media(self):
        with workspace() as temporary:
            directory = Path(temporary)
            archive = directory / "archive"
            (archive / "media").mkdir(parents=True)
            post = media_posts(1)[0]
            md = post["_media"][0]
            cached = archive / "media" / media_filename(post, md)
            png = tiny_png()
            cached.write_bytes(png)
            original_open = Path.open
            def open_file(path, mode="r", *args, **kwargs):
                if path == cached and "r" in mode and "b" in mode:
                    raise PermissionError("Synthetic locked cached file")
                return original_open(path, mode, *args, **kwargs)
            with (mock.patch.object(Path, "open", open_file),
                  mock.patch.object(batch, "urlopen", side_effect=lambda *_args, **_kwargs: MemoryResponse(png))):
                result = batch.save_media(post, md, archive, APP_DIR / "resources" / "wechat_wasm")
            self.assertIn(result["status"], {"saved", "failed"})
            if result["status"] == "failed":
                self.assertTrue(result.get("note"))

    def test_large_cached_video_resumes_with_bounded_reads_and_no_download(self):
        with workspace() as temporary:
            archive = Path(temporary) / "archive"
            (archive / "media").mkdir(parents=True)
            post = media_posts(1)[0]
            md = post["_media"][0]
            md["type"] = "6"
            cached = archive / "media" / media_filename(post, md, "mp4")
            header = struct.pack(">I", 24) + b"ftypisom" + b"\0" * 12
            payload = bytes(range(256)) * 4096
            expected = hashlib.sha256()
            with cached.open("wb") as stream:
                stream.write(header)
                expected.update(header)
                for _ in range(8):
                    stream.write(payload)
                    expected.update(payload)
            original_open = Path.open
            observed_reads = []
            class LimitedReader:
                def __init__(self, stream):
                    self.stream = stream
                def __enter__(self):
                    self.stream.__enter__()
                    return self
                def __exit__(self, *args):
                    return self.stream.__exit__(*args)
                def __getattr__(self, name):
                    return getattr(self.stream, name)
                def read(self, size=-1):
                    if size < 0 or size > 1024 * 1024:
                        raise AssertionError("A cached large media file was read into memory without a bound")
                    observed_reads.append(size)
                    return self.stream.read(size)
                def readinto(self, buffer):
                    if len(buffer) > 1024 * 1024:
                        raise AssertionError("An oversized hashing buffer was used")
                    observed_reads.append(len(buffer))
                    return self.stream.readinto(buffer)
            def open_file(path, mode="r", *args, **kwargs):
                stream = original_open(path, mode, *args, **kwargs)
                return LimitedReader(stream) if path == cached and "r" in mode and "b" in mode else stream
            with (mock.patch.object(Path, "open", open_file),
                  mock.patch.object(batch, "urlopen", side_effect=AssertionError("Cached video must not redownload")) as network):
                result = batch.save_media(post, md, archive, APP_DIR / "resources" / "wechat_wasm")
            network.assert_not_called()
            self.assertEqual(result["status"], "saved")
            self.assertEqual(result["type"], "video")
            self.assertEqual(result["sha256"], expected.hexdigest())
            self.assertTrue(observed_reads)

    def test_unexpected_single_future_error_does_not_abort_other_media(self):
        with workspace() as temporary:
            def save(post, _md, *_args, **_kwargs):
                if post["id"] == "2":
                    raise PermissionError("Synthetic per-file permission denial")
                return {"path": f"media/{post['id']}.png", "type": "image", "status": "saved", "note": ""}
            posts = media_posts(3)
            with mock.patch.object(batch, "save_media", side_effect=save):
                result = batch.download_group(posts, Path(temporary) / "archive", Path(temporary), 2)
            self.assertEqual(len(result), 3)
            self.assertEqual(sum(item["status"] == "saved" for item in result), 2)
            self.assertEqual(posts[1]["media"][0]["status"], "failed")
            self.assertTrue(all("_media" not in post for post in posts))

    def test_worker_cancellation_still_propagates_without_partial_manifest(self):
        with workspace() as temporary:
            directory = Path(temporary)
            old_manifest = directory / "manifest.json"
            old_manifest.write_bytes(b'{"previous_complete":true}')
            with mock.patch.object(batch, "save_media", side_effect=batch.ExportCancelled("Synthetic cancellation")):
                with self.assertRaises(batch.ExportCancelled):
                    batch.download_group(media_posts(20), directory, directory, 4)
            self.assertEqual(old_manifest.read_bytes(), b'{"previous_complete":true}')

    def test_large_queue_limits_inflight_futures_and_workers_and_keeps_media_order(self):
        original_executor = concurrent.futures.ThreadPoolExecutor
        guard = threading.Lock()
        counts = {"active": 0, "active_peak": 0, "pending": 0, "pending_peak": 0, "completed": 0}
        class CountingExecutor(original_executor):
            def submit(self, *args, **kwargs):
                with guard:
                    counts["pending"] += 1
                    counts["pending_peak"] = max(counts["pending_peak"], counts["pending"])
                future = super().submit(*args, **kwargs)
                def finished(_future):
                    with guard:
                        counts["pending"] -= 1
                future.add_done_callback(finished)
                return future
        def save(post, md, *_args, **_kwargs):
            with guard:
                counts["active"] += 1
                counts["active_peak"] = max(counts["active_peak"], counts["active"])
            try:
                time.sleep(0.002 * (1 + md["index"] % 3))
                return {"path": f"media/{post['id']}_{md['index']}.png", "type": "image", "status": "saved", "note": ""}
            finally:
                with guard:
                    counts["active"] -= 1
                    counts["completed"] += 1
        with workspace() as temporary:
            posts = media_posts(4, media_per_post=80)
            with (mock.patch.object(batch.concurrent.futures, "ThreadPoolExecutor", CountingExecutor),
                  mock.patch.object(batch, "save_media", side_effect=save)):
                result = batch.download_group(posts, Path(temporary) / "archive", Path(temporary), 64)
            self.assertEqual(len(result), 320)
            self.assertEqual(counts["completed"], 320)
            self.assertLessEqual(counts["active_peak"], 8)
            self.assertLessEqual(counts["pending_peak"], 8)
            self.assertEqual(counts["pending"], 0)
            for post in posts:
                self.assertEqual([item["path"] for item in post["media"]],
                                 [f"media/{post['id']}_{index}.png" for index in range(80)])


class LargeNativeDecoderResumeTests(unittest.TestCase):
    def test_three_hundred_media_with_real_decoder_then_resume_without_network_or_decode(self):
        import wx_isaac64

        png = tiny_png()
        stream = wx_isaac64.generate_keystream("424242", len(png))
        self.assertEqual(len(stream), len(png))
        encrypted = wx_isaac64.xor_bytes(png, stream)
        self.assertIsNone(batch.file_type(encrypted))
        digest = hashlib.sha256(png).hexdigest()
        with workspace() as temporary:
            directory = Path(temporary)
            archive = directory / "archive"
            (archive / "media").mkdir(parents=True)
            posts = media_posts(300)
            for post in posts[:276]:
                (archive / "media" / media_filename(post, post["_media"][0])).write_bytes(png)
            with (mock.patch.object(batch, "urlopen", side_effect=lambda *_args, **_kwargs: MemoryResponse(encrypted)) as network,
                  mock.patch.object(batch, "decrypt", wraps=batch.decrypt) as decoder):
                results = batch.download_group(posts, archive, None, 4)
            self.assertEqual(network.call_count, 24)
            self.assertEqual(decoder.call_count, 24)
            self.assertEqual(len(results), 300)
            self.assertTrue(all(item["status"] == "saved" and item["sha256"] == digest for item in results))
            self.assertFalse(list(archive.rglob("*.part")))
            with (mock.patch.object(batch, "urlopen", side_effect=AssertionError("Resume repeated a completed download")) as network,
                  mock.patch.object(batch, "decrypt", side_effect=AssertionError("Resume repeated a completed decode")) as decoder):
                resumed = batch.download_group(media_posts(300), archive, None, 4)
            network.assert_not_called()
            decoder.assert_not_called()
            self.assertTrue(all(item["status"] == "saved" and item["sha256"] == digest for item in resumed))


if __name__ == "__main__":
    unittest.main(verbosity=2)
