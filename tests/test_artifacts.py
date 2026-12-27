"""Offline artifact and archive-output regression tests.

These tests use synthetic manifests and local files only. They never access a
live Weixin process, CDN, UI, or remote URL.
"""
from __future__ import annotations

import contextlib
import json
import re
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock

APP_DIR = Path(__file__).resolve().parents[1]
TEST_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(APP_DIR))
sys.path.insert(0, str(APP_DIR / "backend"))
import batch_sns_export as batch
import build_moments_archive as archive


def workspace():
    return tempfile.TemporaryDirectory(prefix="Artifact QA 中文 ", dir=TEST_DIR)


def local_manifest():
    return {
        "title": "Synthetic archive",
        "captured_at": "2026-10-25T12:00:00+08:00",
        "source": "synthetic local source",
        "completeness_note": "Synthetic local snapshot; may be compressed.",
        "statistics": {
            "posts": 3, "media_total": 3, "media_saved": 2,
            "media_failed": 1, "images": 1, "videos": 1,
        },
        "parse_warnings": ["跳过 1 条损坏记录 <script>alert(1)</script>"],
        "posts": [
            {
                "id": "p1", "author": "Synthetic author", "username": "synthetic",
                "datetime": "2026-10-25 10:00:00", "text": "local image",
                "raw": "", "kind": 1, "comments": [], "likes": [],
                "media": [{"path": "media/image-one.png", "type": "image", "status": "saved", "note": ""}],
            },
            {
                "id": "p2", "author": "Synthetic author", "username": "synthetic",
                "datetime": "2026-10-24 10:00:00", "text": "local video",
                "raw": "", "kind": 1, "comments": [], "likes": [],
                "media": [{"path": "media/video-one.mp4", "type": "video", "status": "saved", "note": ""}],
            },
            {
                "id": "p3", "author": "Synthetic author", "username": "synthetic",
                "datetime": "2026-10-23 10:00:00", "text": "missing and unsafe paths",
                "raw": "", "kind": 1, "comments": [], "likes": [],
                "media": [
                    {"path": "missing.png", "type": "image", "status": "failed", "note": "CDN unavailable"},
                    {"path": "https://evil.example/secret.png", "type": "image", "status": "saved", "note": ""},
                    {"path": "../../outside.png", "type": "image", "status": "saved", "note": ""},
                    {"path": r"C:\outside.png", "type": "image", "status": "saved", "note": ""},
                ],
            },
        ],
    }


class OfflineArchiveTests(unittest.TestCase):
    def test_zero_timestamp_is_not_rendered_as_1970(self):
        warnings = []
        self.assertEqual(batch._date("0", warnings, "评论时间"), (0, ""))
        self.assertEqual(batch._date("", warnings, "评论时间"), (0, ""))

    def test_malformed_paths_render_as_missing_without_interrupting_the_archive(self):
        manifest = local_manifest()
        manifest["posts"][0]["media"] = [
            {"path": "https://[invalid/image.png", "type": "image", "status": "saved"},
            {"path": "media/invalid\u0000image.png", "type": "image", "status": "saved"},
        ]
        with workspace() as temporary:
            directory = Path(temporary)
            html = archive.render_html(manifest, directory)
            markdown = archive.render_markdown(manifest, directory)
        self.assertIn("媒体路径格式不受支持", html)
        self.assertIn("图片 1未能保存", html)
        self.assertIn("图片 2未能保存", html)
        self.assertNotIn("[invalid", html)
        self.assertNotIn("\u0000", html)
        self.assertIn("图片 1未能保存", markdown)

    def test_html_has_no_remote_media_dependency_or_path_traversal(self):
        with workspace() as temporary:
            directory = Path(temporary)
            (directory / "media").mkdir()
            (directory / "media" / "image-one.png").write_bytes(b"synthetic image")
            (directory / "media" / "video-one.mp4").write_bytes(b"synthetic video")
            html = archive.render_html(local_manifest(), directory)
            markdown = archive.render_markdown(local_manifest(), directory)

        media_sources = re.findall(r'<(?:img|video)\b[^>]*\bsrc="([^"]+)"', html, flags=re.I)
        self.assertEqual(media_sources, ["media/image-one.png", "media/video-one.mp4"])
        self.assertTrue(all(not value.startswith(("http:", "https:", "//", "file:", "data:")) for value in media_sources))
        self.assertTrue(all(".." not in value and "\\" not in value for value in media_sources))
        self.assertNotIn("evil.example", html)
        self.assertNotIn("outside.png", html)
        self.assertNotIn("evil.example", markdown)
        self.assertNotIn("outside.png", markdown)
        self.assertNotRegex(html.replace(archive.favicon_link(), ""), r'<(?:script|link)\b[^>]*(?:src|href)=', "The offline page must not load a remote script or stylesheet")
        self.assertNotIn("@import", html)

    def test_explicit_share_link_is_not_used_as_a_media_source(self):
        manifest = local_manifest()
        manifest["posts"][0]["shared_link"] = "https://mp.weixin.qq.com/s/synthetic-token"
        manifest["posts"][0]["link_title"] = "Synthetic shared link"
        with workspace() as temporary:
            directory = Path(temporary)
            (directory / "media").mkdir()
            (directory / "media" / "image-one.png").write_bytes(b"synthetic image")
            (directory / "media" / "video-one.mp4").write_bytes(b"synthetic video")
            html = archive.render_html(manifest, directory)
            markdown = archive.render_markdown(manifest, directory)
        self.assertIn("分享链接", html)
        self.assertIn("https://mp.weixin.qq.com/s/synthetic-token", html)
        self.assertIn("https://mp.weixin.qq.com/s/synthetic-token", markdown)
        self.assertNotIn('src="https://mp.weixin.qq.com', html)
        self.assertNotIn('src="https://', html)
        self.assertNotIn('src="http://', html)

    def test_statistics_and_warnings_are_consistent_and_escaped(self):
        with workspace() as temporary:
            directory = Path(temporary)
            (directory / "media").mkdir()
            (directory / "media" / "image-one.png").write_bytes(b"synthetic image")
            (directory / "media" / "video-one.mp4").write_bytes(b"synthetic video")
            html = archive.render_html(local_manifest(), directory)
            markdown = archive.render_markdown(local_manifest(), directory)
        self.assertIn("3 条动态", html)
        self.assertIn("1 张已保存图片", html)
        self.assertIn("1 个已保存视频", html)
        self.assertIn("4 项媒体未保存", html)
        self.assertIn("跳过 1 条损坏记录 &lt;script&gt;alert(1)&lt;/script&gt;", html)
        self.assertNotIn("<script>alert(1)</script>", html)
        self.assertIn("动态数量：3", markdown)
        self.assertIn("跳过 1 条损坏记录 \\<script\\>", markdown)

    def test_valid_extra_archive_link_is_relative_and_invalid_one_is_omitted(self):
        manifest = local_manifest()
        with workspace() as temporary:
            directory = Path(temporary)
            (directory / "media").mkdir()
            (directory / "media" / "image-one.png").write_bytes(b"synthetic image")
            (directory / "media" / "video-one.mp4").write_bytes(b"synthetic video")
            (directory / "其他记录").mkdir()
            (directory / "其他记录" / "index.html").write_text("synthetic", encoding="utf-8")
            manifest["extra_archive_path"] = "其他记录/index.html"
            html = archive.render_html(manifest, directory)
            self.assertIn('href="%E5%85%B6%E4%BB%96%E8%AE%B0%E5%BD%95/index.html"', html)
            self.assertIn("补充缓存记录", html)
            manifest["extra_archive_path"] = "../outside/index.html"
            unsafe = archive.render_html(manifest, directory)
            self.assertNotIn("补充缓存记录", unsafe)
            self.assertNotIn("outside/index.html", unsafe)

    def test_validate_archive_checks_manifest_and_media_files(self):
        with workspace() as temporary:
            directory = Path(temporary)
            (directory / "media").mkdir()
            (directory / "media" / "image-one.png").write_bytes(b"synthetic image")
            (directory / "media" / "video-one.mp4").write_bytes(b"synthetic video")
            manifest = local_manifest()
            manifest["posts"][2]["media"] = []
            (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            report = archive.validate_archive(directory)
            self.assertEqual(report["posts"], 3)
            self.assertEqual(report["media_total"], 2)
            self.assertEqual(report["media_missing"], [])
            self.assertFalse(report["extra_archive"])
            (directory / "media" / "video-one.mp4").unlink()
            broken = archive.validate_archive(directory)
            self.assertEqual(broken["media_missing"], ["media/video-one.mp4"])

    def test_validate_archive_rejects_folders_that_are_not_exports(self):
        with workspace() as temporary:
            directory = Path(temporary)
            with self.assertRaises(ValueError):
                archive.validate_archive(directory)
            (directory / "manifest.json").write_text("{broken", encoding="utf-8")
            with self.assertRaises(ValueError):
                archive.validate_archive(directory)

    def test_refresh_archive_rerenders_pages_and_keeps_manifest_and_media(self):
        with workspace() as temporary:
            directory = Path(temporary)
            (directory / "media").mkdir()
            (directory / "media" / "image-one.png").write_bytes(b"synthetic image")
            (directory / "media" / "video-one.mp4").write_bytes(b"synthetic video")
            manifest = local_manifest()
            manifest["posts"][2]["media"] = []
            (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            (directory / "index.html").write_text("<!doctype html><title>old</title>", encoding="utf-8")
            (directory / "朋友圈.md").write_text("# old", encoding="utf-8")
            manifest_before = (directory / "manifest.json").read_bytes()
            report = archive.refresh_archive(directory)
            self.assertEqual(len(report["updated"]), 2)
            html = (directory / "index.html").read_text(encoding="utf-8")
            markdown = (directory / "朋友圈.md").read_text(encoding="utf-8")
            self.assertIn('id="archive-month"', html)
            self.assertIn('id="photo-viewer"', html)
            self.assertNotIn("<title>old</title>", html)
            self.assertIn("动态数量：3", markdown)
            self.assertEqual((directory / "manifest.json").read_bytes(), manifest_before)
            self.assertEqual((directory / "media" / "image-one.png").read_bytes(), b"synthetic image")

    def test_refresh_archive_rolls_back_when_a_sub_archive_cannot_render(self):
        with workspace() as temporary:
            directory = Path(temporary)
            (directory / "media").mkdir()
            (directory / "media" / "image-one.png").write_bytes(b"synthetic image")
            manifest = local_manifest()
            manifest["posts"][2]["media"] = []
            (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            (directory / "index.html").write_text("<!doctype html><title>old</title>", encoding="utf-8")
            (directory / "其他记录").mkdir()
            (directory / "其他记录" / "manifest.json").write_text("{broken", encoding="utf-8")
            with self.assertRaises(ValueError):
                archive.refresh_archive(directory)
            self.assertIn("<title>old</title>", (directory / "index.html").read_text(encoding="utf-8"))
            self.assertFalse((directory / "朋友圈.md").exists())

    def test_large_archive_render_is_linear_and_stays_offline(self):
        manifest = local_manifest()
        manifest["posts"] = []
        for index in range(750):
            manifest["posts"].append({
                "id": str(index), "author": "Synthetic author", "username": "synthetic",
                "datetime": f"2026-01-{(index % 28) + 1:02d} 10:00:00",
                "text": f"synthetic post {index}", "raw": "", "kind": 1,
                "comments": [{"nickname": "synthetic", "content": f"comment {index}", "create_time_str": ""}],
                "likes": [{"nickname": "synthetic"}], "media": [],
            })
        with workspace() as temporary:
            started = time.perf_counter()
            html = archive.render_html(manifest, Path(temporary))
            markdown = archive.render_markdown(manifest, Path(temporary))
            elapsed = time.perf_counter() - started
        self.assertLess(elapsed, 5.0, f"Large local archive rendering regressed: {elapsed:.2f}s")
        self.assertEqual(html.count("<article id=\"post-"), 750)
        self.assertEqual(len(re.findall(r"^## \d+\. ", markdown, flags=re.M)), 750)
        self.assertNotRegex(html, r'<(?:img|video)\b[^>]*\bsrc="(?:https?:)?//')


class MediaLayoutTests(unittest.TestCase):
    def test_media_filename_is_local_sanitized_and_reusable(self):
        with workspace() as temporary:
            directory = Path(temporary)
            archive_dir = directory / "archive"
            post = {"id": r"tid/..\\secret?42", "datetime": "2026-10-25 12:34:56"}
            media = {
                "index": 0, "type": "2", "url": "https://mmbiz.qpic.cn/synthetic/media",
                "url_attributes": {}, "thumb": "", "thumb_attributes": {}, "video_seed": None,
            }
            expected = archive_dir / "media" / "20261025123456_42_1_7553ad13.png"
            expected.parent.mkdir(parents=True)
            expected.write_bytes(b"\x89PNG\r\n\x1a\nsynthetic")
            result = batch.save_media(post, media, archive_dir, APP_DIR / "resources" / "wechat_wasm")
            self.assertEqual(result["status"], "saved")
            self.assertEqual(result["path"], "media/20261025123456_42_1_7553ad13.png")
            self.assertTrue((archive_dir / result["path"]).is_file())
            self.assertTrue(result["path"].startswith("media/"))
            self.assertNotIn("..", result["path"])
            self.assertNotIn("\\", result["path"])
            self.assertEqual([path for path in archive_dir.rglob("*") if path.is_file()], [expected])


if __name__ == "__main__":
    unittest.main(verbosity=2)
