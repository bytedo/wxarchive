"""Structured offline reading cards and forwarded resource placement, synthetic only."""
from __future__ import annotations

import copy
import hashlib
import html
import io
import json
from pathlib import Path
import re
import sys
import unittest

from PIL import Image

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))
sys.path.insert(0, str(APP / "backend"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import chat_archive as archive
from chat_archive_cards import card_for_record, reading_assets, safe_link
from chat_archive_resources import resource_path
from test_chat_archive import export, source
from test_chat_forward_media import forward_xml, item


def page_models(page):
    return [entry for chunk in re.findall(r'class="message-chunk">(.*?)</script>', page, re.S)
            for entry in json.loads(chunk)]


class ArchiveCardTests(unittest.TestCase):
    def test_link_projection_uses_public_navigation_and_excludes_source_fields(self):
        fields = {"kind": "link", "title": "文章 <示例>", "description": "完整描述",
                  "url": "https://example.invalid/read?q=a&b=c", "aeskey": "private-source-key",
                  "raw_xml": "<secret/>", "thumbnail": "https://example.invalid/pixel"}
        card = card_for_record({"content_fields": fields})
        self.assertEqual(card, {name: fields[name] for name in ("kind", "title", "description", "url")})
        for value in (None, "javascript:alert(1)", "data:text/html,<script/>", "//example.invalid", "file:///c:/x", "https://a.invalid/\nsecret"):
            with self.subTest(value=value):
                self.assertIsNone(safe_link(value))
        self.assertEqual(safe_link(fields["url"]), fields["url"])

    def test_projection_handles_missing_malformed_fields_and_assets(self):
        for value in (None, [], {"content_fields": None}, {"content_fields": {"kind": []}}, {"content_fields": {"kind": "other"}}):
            with self.subTest(value=value):
                self.assertIsNone(card_for_record(value))
        card = card_for_record({"content_fields": {"kind": "forward", "items": []}, "media_assets": None})
        self.assertEqual(card["items"], [])
        self.assertEqual(reading_assets([None, {"kind": []}, {"kind": "image", "status": "available", "path": "../external.png"}]),
                         [{"kind": "image", "status": "missing", "label": "图片暂不可用"}])

    def test_link_mini_program_and_quote_render_semantic_cards_without_raw_protocol(self):
        link = ('<msg><appmsg><type>5</type><title>阅读文章</title><des>文字 A &lt; B &amp; C</des>'
                '<url>https://example.invalid/read?a=1&amp;b=2</url><aeskey>raw-link-key</aeskey></appmsg></msg>')
        mini = ('<msg><appmsg><type>33</type><title>集合地点</title><des>到店路线</des><sourcedisplayname>路线助手</sourcedisplayname>'
                '<weappinfo><username>private-mini-user</username><pagepath>private/mini/path</pagepath>'
                '<appid>private-mini-id</appid></weappinfo></appmsg></msg>')
        quote = ('<msg><appmsg><type>57</type><title>收到，十点见。</title><refermsg><type>1</type><displayname>小林</displayname>'
                 '<content>&lt;script&gt;literal user text&lt;/script&gt;</content><svrid>private-reference-id</svrid></refermsg></appmsg></msg>')
        rows = [(str(index + 1), 49, index, "peer_a", 1700000000 + index, raw, 0)
                for index, raw in enumerate((link, mini, quote))]
        with archive.workspace() as temporary:
            result = export(temporary, [source(records=rows)])
            page = Path(result["html_path"]).read_text("utf-8")
            noscript = re.search(r"<noscript>(.*?)</noscript>", page, re.S).group(1)
            models = page_models(page)
            self.assertEqual([entry["record"]["card"]["kind"] for entry in models], ["link", "mini_program", "quote"])
            self.assertIn('class="message-card link-card" href="https://example.invalid/read?a=1&amp;b=2"', noscript)
            self.assertIn('class="message-card mini_program-card"', noscript)
            self.assertIn('class="message-card quote-card"', noscript)
            self.assertIn('<div class="bubble">收到，十点见。</div>', noscript)
            self.assertIn('&lt;script&gt;literal user text&lt;/script&gt;', noscript)
            self.assertIn('<p class="card-sender">小林</p>', noscript)
            self.assertNotIn('<script>literal user text</script>', page)
            self.assertNotIn("暂不可用", noscript)
            for secret in ("raw-link-key", "private-mini-user", "private/mini/path", "private-mini-id", "private-reference-id"):
                self.assertNotIn(secret, page)
            payload = json.loads(Path(result["json_path"]).read_text("utf-8"))
            self.assertEqual([record["content"] for record in payload["messages"]], [link, mini, quote])
            self.assertEqual(payload["messages"][1]["content_fields"]["username"], "private-mini-user")

    def test_forwarded_media_belongs_to_its_child_and_materializes_once_for_all_formats(self):
        nested = ('<recordinfo><datalist>' + item(37, '<sourcename>我</sourcename>')
                  + item(8, '<sourcename>小林</sourcename><datatitle>集合说明.txt</datatitle>') + '</datalist></recordinfo>')
        raw = forward_xml(item(1, '<sourcename>小林</sourcename><datadesc>&lt;b&gt;保留文字&lt;/b&gt;</datadesc>')
                          + item(2, '<sourcename>小林</sourcename>')
                          + item(17, '<sourcename>我</sourcename><datatitle>附件</datatitle><recordxml>' + html.escape(nested) + '</recordxml>')
                          + item(3, '<sourcename>小林</sourcename>'))
        png_stream, gif_stream = io.BytesIO(), io.BytesIO()
        Image.new("RGB", (16, 12), "green").save(png_stream, "PNG")
        Image.new("RGB", (16, 12), "red").save(gif_stream, "GIF", save_all=True,
                  append_images=[Image.new("RGB", (16, 12), "blue")], duration=100, loop=0)
        media = [("image", "images", "png", "image/png", png_stream.getvalue(), [1]),
                 ("sticker", "stickers", "gif", "image/gif", gif_stream.getvalue(), [2, 0]),
                 ("file", "files", "txt", "application/octet-stream", b"synthetic forwarded attachment", [2, 1])]
        calls = []

        def resolver(record, product, cancel=None):
            calls.append(record["content"])
            assets = []
            for kind, directory, extension, mime, data, indices in media:
                digest = hashlib.sha256(data).hexdigest()
                relative = f"resources/{directory}/{digest}.{extension}"
                destination = resource_path(product, relative)
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(data)
                assets.append({"kind": kind, "status": "available", "path": relative, "mime_type": mime,
                               "sha256": digest, "byte_length": len(data), "source_type": "synthetic",
                               "forward_item_path": indices, "reason": None})
            return assets

        with archive.workspace() as temporary:
            result = export(temporary, [source(records=[("1", 49, 0, "peer_a", 1700000000, raw, 0)], resolve_media=resolver)],
                            formats=("html", "json", "jsonl", "txt", "csv", "markdown"))
            self.assertEqual(calls, [raw])
            self.assertEqual(result["counts"]["messages"], 1)
            self.assertEqual(result["counts"]["files"], 6)
            payload = json.loads(Path(result["json_path"]).read_text("utf-8"))
            self.assertEqual(payload["messages"][0]["content"], raw)
            page = Path(result["html_path"]).read_text("utf-8")
            projected = page_models(page)[0]["record"]
            self.assertEqual(projected["media_assets"], [])
            children = projected["card"]["items"]
            self.assertNotIn("media_assets", children[0])
            self.assertEqual(children[1]["media_assets"][0]["kind"], "image")
            self.assertEqual(children[2]["card"]["items"][0]["media_assets"][0]["kind"], "sticker")
            self.assertEqual(children[2]["card"]["items"][1]["media_assets"][0]["kind"], "file")
            noscript = re.search(r"<noscript>(.*?)</noscript>", page, re.S).group(1)
            self.assertEqual(noscript.count('class="media"'), 2)
            self.assertEqual(noscript.count('class="media-file"'), 1)
            self.assertEqual(noscript.count("集合说明.txt"), 1)
            self.assertIn("语音暂不可用", noscript)
            self.assertIn("&lt;b&gt;保留文字&lt;/b&gt;", noscript)
            self.assertNotIn("未单独恢复", noscript)
            for original in payload["messages"][0]["media_assets"]:
                path = Path(result["path"]) / original["path"]
                self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), original["sha256"])

    def test_forward_projection_enforces_a_shared_item_budget_and_rejects_wrong_paths(self):
        fields = {"kind": "forward", "items": [{"content_fields": {"kind": "forward", "items": [
            {"content_text": str(i)} for i in range(128)]}} for _ in range(128)]}
        original = copy.deepcopy(fields)
        record = {"content_fields": fields, "media_assets": [{"kind": "image", "status": "available", "path": "../outside.png",
            "forward_item_path": indices} for indices in ([], [True], [-1], [128], [0] * 7)]}
        card = card_for_record(record)
        self.assertEqual(len(card["items"]), 1)
        self.assertEqual(len(card["items"][0]["card"]["items"]), 127)
        self.assertTrue(card["truncated"])
        self.assertNotIn("media_assets", card["items"][0])
        self.assertEqual(fields, original)

    def test_explicit_export_range_is_visible_in_offline_reader_metadata(self):
        value = source(record_scope="range", date_from="2021-02-19", date_to="2021-02-19")
        value["conversation"]["full_message_count"] = 12
        with archive.workspace() as temporary:
            result = export(temporary, [value])
            page = Path(result["html_path"]).read_text("utf-8")
            reading = json.loads(re.search(r'id="archive-metadata">(.*?)</script>', page, re.S).group(1))
            self.assertEqual((reading["record_scope"], reading["date_from"], reading["date_to"], reading["full_message_count"]),
                             ("range", "2021-02-19", "2021-02-19", 12))
            self.assertIn("归档范围：2021-02-19 至 2021-02-19", page)
            for identifier in ("range-apply", "range-clear", "range-state", "range-error"):
                self.assertIn('id="' + identifier + '"', page)


if __name__ == "__main__":
    unittest.main()
