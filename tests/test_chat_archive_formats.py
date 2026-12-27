"""Six standalone formats share synthetic frozen messages and safe publication."""
from __future__ import annotations

import csv
import hashlib
import io
import json
from pathlib import Path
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

import chat_archive as archive
from chat_archive_formats import FORMAT_FILENAMES
from chat_archive_resources import resource_path
from test_chat_archive import source, export


class StandaloneFormatTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="chat-formats-synthetic-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def media_source(self):
        buffer = io.BytesIO()
        frames = [Image.new("RGB", (8, 8), color) for color in ("red", "green")]
        frames[0].save(buffer, format="GIF", save_all=True, append_images=frames[1:], duration=100, loop=0)
        self.gif = buffer.getvalue()
        digest = hashlib.sha256(self.gif).hexdigest()
        self.relative = "resources/stickers/" + digest + ".gif"
        self.resolved, self.iterations = 0, 0

        def resolver(record, product, cancel=None):
            self.resolved += 1
            target = resource_path(product, self.relative)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(self.gif)
            return [{"kind": "sticker", "status": "available", "path": self.relative,
                     "mime_type": "image/gif", "byte_length": len(self.gif), "sha256": digest,
                     "source_type": "synthetic", "reason": None}]

        item = source(records=[(11, 47, 1, "peer_a", 1613720921, "动图", 0),
                               (12, 1, 2, "me", 1613720950, "多行原文\n中文🙂\n<xml>保留</xml>", 0)],
                      resolve_media=resolver)
        iterator = item["iter_messages"]

        def counted(cancel=None):
            self.iterations += 1
            yield from iterator(cancel=cancel)

        item["iter_messages"] = counted
        return item

    def test_six_formats_share_records_resources_and_verified_signatures(self):
        item = self.media_source()
        result = export(self.root, [item], formats=tuple(FORMAT_FILENAMES))
        product = Path(result["path"])
        self.assertEqual(result["counts"], {"conversations": 1, "messages": 2, "files": 6, "decode_errors": 0})
        self.assertEqual(self.resolved, 1, "formats share the one recovered media stream")
        self.assertEqual(self.iterations, 2, "source is captured once then checked once, independently of format count")
        self.assertEqual({path.name for path in product.iterdir()},
                         {archive.PRODUCT_MARKER, "resources", *FORMAT_FILENAMES.values()})
        payload = json.loads(Path(result["json_path"]).read_text("utf-8"))
        rows = [json.loads(line) for line in Path(result["jsonl_path"]).read_text("utf-8").splitlines()]
        self.assertEqual([row["record"] for row in rows], payload["messages"])
        self.assertEqual([row["display"] for row in rows], payload["display_messages"])
        self.assertEqual([row["message_id"] for row in rows], ["11", "12"])
        self.assertEqual([row["record_index"] for row in rows], [0, 1])
        signatures = {file["entry_sha256"] for file in result["files"]}
        self.assertEqual(signatures, {result["groups"][0]["entry_sha256"]})
        for file in result["files"]:
            path = Path(file["path"])
            self.assertEqual(path.name, FORMAT_FILENAMES[file["format"]])
            self.assertEqual(file["message_count"], 2)
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), file["sha256"])
            self.assertEqual(path.stat().st_size, file["byte_length"])
            self.assertEqual(result[file["format"] + "_path"], str(path))
        self.assertFalse(list(product.parent.glob(archive.STAGE_PREFIX + "*")))

    def test_csv_formula_protection_is_reversible_and_multiline_unicode_ids_survive(self):
        text = '=SUM(1,2)\n下一行🙂,"quoted"'
        item = source(username="@peer", records=[(9223372036854775806, 1, 9223372036854775805,
                                                 "@peer", 1613720921, text, 0)])
        result = export(self.root, [item], formats=("csv", "json", "jsonl", "txt"))
        path = Path(result["csv_path"])
        self.assertTrue(path.read_bytes().startswith(b"\xef\xbb\xbf"))
        with path.open(encoding="utf-8-sig", newline="") as stream:
            row = next(csv.DictReader(stream))
        self.assertEqual(row["server_id"], "9223372036854775806")
        self.assertEqual(row["sort_seq"], "9223372036854775805")
        self.assertEqual(row["content"], "'" + text)
        escaped = json.loads(row["csv_escaped_fields"])
        self.assertIn("content", escaped)
        self.assertIn("sender_username", escaped)
        self.assertEqual(row["sender_username"], "'@peer")
        self.assertEqual({key: value[1:] if key in escaped else value for key, value in row.items()}["content"], text)
        payload = json.loads(Path(result["json_path"]).read_text("utf-8"))
        line = json.loads(Path(result["jsonl_path"]).read_text("utf-8"))
        self.assertEqual(payload["messages"][0]["content"], text)
        self.assertEqual(line["record"], payload["messages"][0])
        self.assertIn(text, Path(result["txt_path"]).read_text("utf-8"))

    def test_markdown_uses_relative_media_and_preserves_animated_gif(self):
        item = self.media_source()
        result = export(self.root, [item], formats=("markdown",))
        markdown = Path(result["markdown_path"]).read_text("utf-8")
        self.assertIn("![表情](" + self.relative + ")", markdown)
        self.assertNotIn(str(self.root), markdown)
        self.assertIn("中文🙂", markdown)
        self.assertIn("&lt;xml&gt;保留&lt;/xml&gt;", markdown)
        target = Path(result["path"]) / self.relative
        self.assertEqual(target.read_bytes(), self.gif)
        with Image.open(target) as image:
            self.assertEqual(image.n_frames, 2)

    def test_csv_dangerous_leading_characters_and_literal_apostrophes_roundtrip(self):
        contents = ["=1+1", "+SUM(1,2)", "-1+2", "@SUM(1,2)", "  =1+1", "\tvalue", "\nvalue", "'=literal"]
        item = source(records=[(index + 1, 1, index, "peer_a", 1613720921, text, 0)
                               for index, text in enumerate(contents)])
        result = export(self.root, [item], formats=("csv",))
        with Path(result["csv_path"]).open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.DictReader(stream))
        for index, (row, original) in enumerate(zip(rows, contents)):
            with self.subTest(content=original):
                escaped = json.loads(row["csv_escaped_fields"])
                value = row["content"]
                if index < len(contents) - 1:
                    self.assertTrue(value.startswith("'"))
                    self.assertIn("content", escaped)
                    value = value[1:]
                else:
                    self.assertNotIn("content", escaped)
                self.assertEqual(value, original)

    def test_filtered_source_metadata_and_original_ordinals_remain_explicit(self):
        item = source(records=[(11, 1, 1, "peer_a", 1613720921, "排除", 0),
                               (12, 1, 2, "peer_a", 1613720950, "保留1", 0),
                               (13, 1, 3, "me", 1613720951, "保留2", 0)])
        original = item["iter_messages"]

        def selected(cancel=None):
            for entry in original(cancel=cancel):
                if entry["record_index"]:
                    yield {**entry, "source_record_index": entry["record_index"], "record_index": entry["record_index"] - 1}

        item.update(iter_messages=selected, record_scope="range", date_from="2021-02-19", date_to="2021-02-19")
        item["conversation"]["message_count"] = 2
        result = export(self.root, [item], formats=("json", "jsonl", "csv", "txt", "markdown"))
        payload = json.loads(Path(result["json_path"]).read_text("utf-8"))
        self.assertEqual((payload["record_scope"], payload["date_from"], payload["date_to"]),
                         ("range", "2021-02-19", "2021-02-19"))
        lines = [json.loads(line) for line in Path(result["jsonl_path"]).read_text("utf-8").splitlines()]
        self.assertEqual([line["record_index"] for line in lines], [0, 1])
        self.assertEqual([line["source_record_index"] for line in lines], [1, 2])
        self.assertEqual([line["record"] for line in lines], payload["messages"])
        with Path(result["csv_path"]).open(encoding="utf-8-sig", newline="") as stream:
            self.assertEqual([row["source_record_index"] for row in csv.DictReader(stream)], ["1", "2"])
        self.assertNotIn("排除", Path(result["txt_path"]).read_text("utf-8"))
        self.assertIn("时间范围：2021-02-19 至 2021-02-19", Path(result["txt_path"]).read_text("utf-8"))

    def test_new_format_failure_rolls_back_entire_group(self):
        original = archive.write_format

        def full_disk(path, format_name, *args, **kwargs):
            if format_name == "csv":
                raise OSError(28, "synthetic full disk")
            return original(path, format_name, *args, **kwargs)

        with mock.patch.object(archive, "write_format", side_effect=full_disk):
            with self.assertRaises(archive.ArchiveError) as failure:
                export(self.root, [source()], formats=tuple(FORMAT_FILENAMES))
        self.assertEqual(failure.exception.code, "disk_full")
        self.assertFalse([path for path in (self.root / "导出").iterdir() if path.is_dir()])

    def test_cancellation_keeps_completed_six_format_groups(self):
        event = threading.Event()
        result = export(self.root, [source(), source(username="peer_b", title="未保存")],
                        formats=tuple(FORMAT_FILENAMES), cancel=event, progress=lambda *_: event.set())
        self.assertTrue(result["cancelled"])
        self.assertTrue(result["partial"])
        self.assertEqual(result["counts"]["conversations"], 1)
        self.assertEqual(result["counts"]["files"], 6)
        self.assertTrue(all(Path(file["path"]).is_file() for file in result["files"]))
        self.assertFalse(list(Path(result["output"]).glob(archive.STAGE_PREFIX + "*")))

    def test_cancellation_inside_csv_rolls_back_prior_format_and_partial_file(self):
        event = threading.Event()
        original = archive.write_format

        def interrupted(path, format_name, source_value, metadata, cancel, **kwargs):
            entries = kwargs["entries"]

            def stop_after_row(source_value, cancel):
                for entry in entries(source_value, cancel):
                    yield entry
                    event.set()

            kwargs["entries"] = stop_after_row
            return original(path, format_name, source_value, metadata, cancel, **kwargs)

        with mock.patch.object(archive, "write_format", side_effect=interrupted):
            result = export(self.root, [source()], formats=("json", "csv"), cancel=event)
        self.assertTrue(result["cancelled"])
        self.assertEqual(result["counts"]["files"], 0)
        self.assertFalse([path for path in Path(result["output"]).iterdir() if path.is_dir()])

    def test_source_mutation_rejects_all_formats_before_publication(self):
        item = source()
        original, iterations = item["iter_messages"], [0]

        def changed(cancel=None):
            iterations[0] += 1
            for entry in original(cancel=cancel):
                if iterations[0] > 1:
                    entry["record"]["content"] = "变化"
                yield entry

        item["iter_messages"] = changed
        with self.assertRaises(archive.ArchiveError) as failure:
            export(self.root, [item], formats=tuple(FORMAT_FILENAMES))
        self.assertEqual(failure.exception.code, "cache_changed")
        self.assertFalse([path for path in (self.root / "导出").iterdir() if path.is_dir()])

    def test_recovery_accepts_six_formats_but_rejects_unknown_duplicate_or_mapped_names(self):
        root = self.root / "recovery"
        root.mkdir()
        for index, malformed in enumerate((None, "unknown", "duplicate", "mapped", "traversal")):
            with self.subTest(malformed=malformed):
                token = format(index, "032x")
                stage = root / (archive.STAGE_PREFIX + token)
                stage.mkdir()
                product = stage / "payload"
                product.mkdir()
                files = [{"format": format_name, "stage": name, "name": name}
                         for format_name, name in FORMAT_FILENAMES.items()]
                if malformed == "unknown":
                    files[-1]["format"] = "binary"
                elif malformed == "duplicate":
                    files[-1] = dict(files[0])
                elif malformed == "mapped":
                    files[-1]["name"] = "messages.txt"
                elif malformed == "traversal":
                    files[-1]["stage"] = "../messages.md"
                journal = {"kind": "chat-conversation-export", "token": token, "state": "building",
                           "layout": "directory", "name": "聊天记录_合成", "product": "payload", "files": files}
                marker = stage / archive.MARKER
                marker.write_text(json.dumps(journal), encoding="utf-8")
                if malformed is None:
                    self.assertEqual(len(archive._read_journal(root, stage)["files"]), 6)
                    archive._cleanup_stage(root, stage, rollback=True)
                else:
                    with self.assertRaises(archive.ArchiveError) as failure:
                        archive._read_journal(root, stage)
                    self.assertEqual(failure.exception.code, "export_recovery_required")
                    self.assertTrue(marker.exists())

    def test_committed_six_format_recovery_preserves_every_published_file(self):
        original = archive._cleanup_stage

        def fail_after_commit(root, stage, *, rollback):
            if not rollback:
                raise PermissionError("synthetic cleanup interruption")
            return original(root, stage, rollback=rollback)

        with mock.patch.object(archive, "_cleanup_stage", side_effect=fail_after_commit):
            result = export(self.root, [self.media_source()], formats=tuple(FORMAT_FILENAMES))
        product = Path(result["path"])
        before = {file.relative_to(product).as_posix(): file.read_bytes()
                  for file in product.rglob("*") if file.is_file()}
        self.assertTrue(list(product.parent.glob(archive.STAGE_PREFIX + "*")))
        export(self.root, [source(title="下一组")], formats=("txt",))
        self.assertEqual({file.relative_to(product).as_posix(): file.read_bytes()
                          for file in product.rglob("*") if file.is_file()}, before)
        self.assertFalse(list(product.parent.glob(archive.STAGE_PREFIX + "*")))

    def test_invalid_format_values_return_safe_errors(self):
        for formats in (("csv", "csv"), ("binary",), ([],), (True,), ()):
            with self.subTest(formats=formats), self.assertRaises(archive.ArchiveError) as failure:
                export(self.root, [source()], formats=formats)
            self.assertEqual(failure.exception.code, "invalid_formats")


if __name__ == "__main__":
    unittest.main()
