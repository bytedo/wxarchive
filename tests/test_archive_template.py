"""Offline WeChat-style timeline template checks."""
from __future__ import annotations

import json
from pathlib import Path
import re
import sys
import tempfile
import unittest

APP_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP_DIR))
sys.path.insert(0, str(APP_DIR / "backend"))
import build_moments_archive as archive
from brand_assets import favicon_link


class ArchiveTemplateTests(unittest.TestCase):
    def fixture(self, directory: Path) -> dict:
        media_dir = directory / "media"
        media_dir.mkdir()
        for index in range(9):
            (media_dir / f"{index}.png").write_bytes(b"synthetic local media")
        return {
            "title": "测试作者的朋友圈",
            "captured_at": "2026-10-25T12:34:56+08:00",
            "source": "本机缓存",
            "completeness_note": "仅测试本机已保存内容",
            "posts": [{
                "id": "1", "username": "wxid_test", "author": "测试作者",
                "datetime": "2026-10-25 12:00:00",
                "text": "\n".join(["很长的正文"] * 12), "raw": "",
                "is_private": True, "comments": [{
                    "nickname": "评论者", "content": "评论内容 <安全>",
                    "create_time_str": "2026-10-25 12:01:00",
                }], "likes": [{"nickname": "点赞者"}],
                "link_title": "分享标题",
                "shared_link": "https://example.com/article?id=1",
                "media": [{"path": f"media/{index}.png", "type": "image", "status": "saved"}
                          for index in range(9)],
            }],
        }

    def test_timeline_components_render_without_remote_assets(self):
        with tempfile.TemporaryDirectory(prefix="template QA ", dir=APP_DIR / "tests") as temporary:
            directory = Path(temporary)
            page = archive.render_html(self.fixture(directory), directory)
        for token in (
            "profile-header", "profile-avatar", "post-author", "post-time",
            "post-more", "post-expand", "media-count-9", "share-card", "interactions",
            "interaction-icon", "comments", "post-1", "gallery-view", "theme-toggle",
        ):
            self.assertIn(token, page)
        self.assertNotIn("WeUI v2.6.26", page)
        self.assertNotRegex(page.replace(favicon_link(), ""), r'<(?:link|script)\b[^>]*(?:src|href)=')

    def test_timeline_navigation_and_comment_time_render_for_dated_posts(self):
        with tempfile.TemporaryDirectory(prefix="template timeline ", dir=APP_DIR / "tests") as temporary:
            directory = Path(temporary)
            page = archive.render_html(self.fixture(directory), directory)
        self.assertIn('<nav id="archive-timeline" class="timeline" aria-label="按月份跳转的时间轴">', page)
        self.assertIn('data-month="2026-10"', page)
        self.assertIn('<time class="comment-time" datetime="2026-10-25T12:01:00">2026-10-25 12:01:00</time>', page)

    def test_timeline_navigation_is_omitted_without_dated_posts(self):
        with tempfile.TemporaryDirectory(prefix="template undated ", dir=APP_DIR / "tests") as temporary:
            directory = Path(temporary)
            manifest = self.fixture(directory)
            del manifest["posts"][0]["datetime"]
            del manifest["posts"][0]["comments"][0]["create_time_str"]
            page = archive.render_html(manifest, directory)
        self.assertNotIn('id="archive-timeline"', page)
        self.assertNotIn('<time class="comment-time">', page)

    def test_untrusted_text_is_escaped_and_remote_media_is_never_injected(self):
        with tempfile.TemporaryDirectory(prefix="template safety ", dir=APP_DIR / "tests") as temporary:
            directory = Path(temporary)
            manifest = self.fixture(directory)
            manifest["posts"][0]["author"] = '<img src=x onerror="alert(1)">'
            manifest["posts"][0]["shared_link"] = "javascript:alert(2)"
            manifest["posts"][0]["media"].append({
                "path": "https://cdn.example.invalid/secret.png", "type": "image", "status": "saved"
            })
            page = archive.render_html(manifest, directory)
        self.assertIn("&lt;img src=x onerror=&quot;alert(1)&quot;&gt;", page)
        self.assertNotIn('<img src=x onerror="alert(1)">', page)
        self.assertNotIn("javascript:alert(2)", page)
        self.assertNotIn("cdn.example.invalid", page)

    def test_styles_and_tokens_are_embedded_without_external_dependencies(self):
        with tempfile.TemporaryDirectory(prefix="template styles ", dir=APP_DIR / "tests") as temporary:
            page = archive.render_html(self.fixture(Path(temporary)), Path(temporary))
        self.assertRegex(page, r"--color-paper\s*:\s*#F7F7F8")
        self.assertIn('data-theme="dark"', page)
        self.assertIn("@media print", page)
        self.assertEqual(page.count(favicon_link()), 1)
        self.assertIn(archive.TOKENS_STYLE, page)
        self.assertIn(archive.MOMENTS_STYLE, page)
        self.assertLess(page.index(archive.TOKENS_STYLE), page.index(archive.MOMENTS_STYLE))
        self.assertNotIn("@import", page)
        for source in re.findall(r"url\(([^)]*)\)", archive.TOKENS_STYLE + archive.MOMENTS_STYLE):
            value = source.strip().strip("\"'")
            self.assertTrue(value.startswith(("data:", "#", "%23")), value)

    def test_image_viewer_keeps_native_keyboard_and_local_download_fallbacks(self):
        with tempfile.TemporaryDirectory(prefix="template viewer ", dir=APP_DIR / "tests") as temporary:
            page = archive.render_html(self.fixture(Path(temporary)), Path(temporary))
        self.assertIn('<dialog id="photo-viewer"', page)
        self.assertIn('id="photo-viewport"', page)
        self.assertNotIn('photo-zoom', page)
        self.assertIn('id="photo-close" type="button" aria-label="关闭预览" autofocus', page)
        self.assertIn('id="photo-message" class="photo-message" role="status" hidden', page)
        self.assertIn('id="archive-feedback" class="visually-hidden" role="status" aria-live="polite"', page)
        self.assertEqual(page.count('class="media-link" href="media/'), 9)
        self.assertEqual(page.count('download>保存文件</a>'), 9)
        self.assertIn('<img id="photo-image" alt="" hidden>', page)

    def test_browse_controls_group_by_month_and_support_ordering(self):
        with tempfile.TemporaryDirectory(prefix="template browse ", dir=APP_DIR / "tests") as temporary:
            directory = Path(temporary)
            media_dir = directory / "media"
            media_dir.mkdir()
            (media_dir / "0.png").write_bytes(b"synthetic local media")
            manifest = {
                "title": "月份排序测试", "posts": [
                    {"id": "1", "username": "u", "author": "三月", "datetime": "2026-03-05 10:00:00", "text": "三月",
                     "media": [{"path": "media/0.png", "type": "image", "status": "saved"}]},
                    {"id": "2", "username": "u", "author": "十二月", "datetime": "2025-12-31 23:59:59", "text": "十二月"},
                    {"id": "3", "username": "u", "author": "无日期", "text": "日期未记录"},
                ],
            }
            page = archive.render_html(manifest, directory)
        self.assertIn('id="archive-month" aria-controls="feed-list"', page)
        self.assertIn('id="archive-order" aria-controls="feed-list"', page)
        self.assertIn('<option value="2026-03">2026年3月</option>', page)
        self.assertIn('<option value="2025-12">2025年12月</option>', page)
        self.assertIn('<option value="undated">日期未记录</option>', page)
        self.assertIn('<option value="newest">最新在前</option>', page)
        self.assertIn('id="reset-filters" type="button" class="reset-filters"', page)
        self.assertIn('<section id="feed-list" class="feed-list"', page)
        self.assertRegex(page, r'data-month="2026-03" data-timestamp="\d+(?:\.\d+)?"')
        self.assertIn('data-month="undated" data-timestamp=""', page)

    def test_long_posts_and_many_comments_collapse_with_offline_details(self):
        with tempfile.TemporaryDirectory(prefix="template fold ", dir=APP_DIR / "tests") as temporary:
            manifest = self.fixture(Path(temporary))
            manifest["posts"][0]["comments"] = [
                {"nickname": f"评论者{index}", "content": f"第 {index} 条评论"} for index in range(1, 7)
            ]
            page = archive.render_html(manifest, Path(temporary))
        self.assertIn('class="post-body"', page)
        self.assertIn('when-closed">显示全文</span>', page)
        self.assertIn('when-open">收起全文</span>', page)
        self.assertIn('class="comments-expand"', page)
        self.assertIn('更多评论（3）', page)
        self.assertIn('收起评论', page)
        self.assertIn('评论者4', page)

    def test_markdown_keeps_long_text_interactions_and_extra_link(self):
        with tempfile.TemporaryDirectory(prefix="template md ", dir=APP_DIR / "tests") as temporary:
            directory = Path(temporary)
            manifest = self.fixture(directory)
            extra = directory / "其他记录"
            extra.mkdir()
            (extra / "index.html").write_text("<html>", encoding="utf-8")
            manifest["extra_archive_path"] = "其他记录/index.html"
            markdown = archive.render_markdown(manifest, directory)
        self.assertIn("测试作者", markdown)
        self.assertIn("可见评论", markdown)
        self.assertIn("可见点赞", markdown)
        self.assertIn("补充缓存记录", markdown)
        self.assertIn("显示全文", archive.render_html(manifest, directory))


if __name__ == "__main__":
    unittest.main(verbosity=2)
