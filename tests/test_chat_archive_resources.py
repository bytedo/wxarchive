"""Resource publication uses only isolated synthetic messages and files."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock


APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))
sys.path.insert(0, str(APP / "backend"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import chat_archive as archive
from chat_archive_resources import ResourceMaterializer, ResourceError, resource_path
from test_chat_archive import source, export
from test_contact_export import png_bytes
from sns_snapshot import SnapshotCancelled


class ResourcePublicationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="chat-resources-synthetic-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def media_source(self, cancel=None):
        self.calls = 0
        self.image = png_bytes("green")
        digest = hashlib.sha256(self.image).hexdigest()

        def resolver(record, product, cancel=None):
            self.calls += 1
            relative = f"resources/images/{digest}.png"
            destination = resource_path(product, relative)
            destination.parent.mkdir(parents=True, exist_ok=True)
            if not destination.exists():
                destination.write_bytes(self.image)
            if cancel is not None:
                cancel.set()
            return [{"kind": "image", "status": "available", "path": relative,
                     "mime_type": "image/png", "byte_length": len(self.image), "sha256": digest,
                     "source_type": "synthetic", "reason": None, "quality": "full_image"}]

        item = source(records=[(11, 3, 1, "peer_a", 1613720921, "[图片]", 0),
                               (12, 1, 2, "me", 1613720950, "纯文本不增加资源字段", 0)],
                      resolve_media=resolver)
        # Other renderers are under development in a separate agent; these
        # publication checks need no avatar dependency to exercise resources.
        item["assets"] = {}
        item["account_profile"]["avatar"]["asset_id"] = None
        return item

    def test_resolver_runs_once_and_html_json_share_external_media_bytes(self):
        item = self.media_source()
        result = export(self.root, [item])
        payload = json.loads(Path(result["json_path"]).read_text("utf-8"))
        self.assertEqual(self.calls, 1)
        media = payload["messages"][0]["media_assets"][0]
        destination = Path(result["path"]) / media["path"]
        self.assertEqual(destination.read_bytes(), self.image)
        self.assertEqual(hashlib.sha256(destination.read_bytes()).hexdigest(), media["sha256"])
        self.assertNotIn("media_assets", payload["messages"][1])
        self.assertEqual(result["counts"]["files"], 2)
        self.assertEqual(result["resource_counts"], {"files": 1, "avatars": 0, "media_available": 1, "media_unavailable": 0})
        self.assertFalse(list(Path(result["path"]).parent.glob(archive.STAGE_PREFIX + "*")))

    def test_html_image_is_the_message_and_technical_media_fields_stay_in_json(self):
        item = self.media_source()
        result = export(self.root, [item])
        page = Path(result["html_path"]).read_text("utf-8")
        import re
        noscript = re.search(r"<noscript>(.*?)</noscript>", page, re.S).group(1)
        image_message = re.search(r'<article[^>]*data-record-index="0".*?</article>', noscript, re.S).group(0)
        self.assertIn('class="media"', image_message)
        self.assertNotIn("[图片]", image_message)
        self.assertNotIn('class="bubble"', image_message)
        self.assertNotIn("原始记录", page)
        payload = json.loads(Path(result["json_path"]).read_text("utf-8"))
        self.assertTrue(payload["messages"][0]["media_assets"][0]["sha256"])
        chunk = json.loads(re.search(r'class="message-chunk">(.*?)</script>', page, re.S).group(1))[0]
        self.assertEqual(set(chunk["record"]["media_assets"][0]), {"kind", "status", "path", "mime_type"})

    def test_html_missing_media_has_short_message_without_recovery_controls(self):
        item = self.media_source()
        item["resolve_media"] = lambda *args, **kwargs: [{"kind": "image", "status": "unsupported", "path": None,
            "mime_type": None, "byte_length": None, "sha256": None, "source_type": "synthetic",
            "reason": "source-secret-diagnostic", "error_code": "image_key_unavailable"}]
        result = export(self.root, [item])
        page = Path(result["html_path"]).read_text("utf-8")
        self.assertIn("图片暂不可用", page)
        self.assertNotIn("source-secret-diagnostic", page)
        self.assertNotIn('class="media-original"', page)
        payload = json.loads(Path(result["json_path"]).read_text("utf-8"))
        self.assertEqual(payload["messages"][0]["media_assets"][0]["reason"], "source-secret-diagnostic")

    def test_file_card_keeps_real_caption_without_repeating_filename(self):
        payload = b"synthetic ordinary attachment"
        digest = hashlib.sha256(payload).hexdigest()
        relative = f"resources/files/{digest}.pdf"
        def resolver(record, product, cancel=None):
            destination = resource_path(product, relative)
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(payload)
            return [{"kind": "file", "status": "available", "path": relative, "mime_type": "application/pdf",
                     "byte_length": len(payload), "sha256": digest, "source_type": "synthetic", "reason": None}]
        item = source(records=[(11, 49, 1, "peer_a", 1613720921,
            '<msg><appmsg><type>6</type><title>旅行清单.pdf</title><des>出发前看一下</des></appmsg></msg>', 0)],
            resolve_media=resolver)
        result = export(self.root, [item])
        page = Path(result["html_path"]).read_text("utf-8")
        import re
        noscript = re.search(r"<noscript>(.*?)</noscript>", page, re.S).group(1)
        self.assertIn('<div class="bubble">出发前看一下</div>', noscript)
        self.assertIn('class="media-file"', noscript)
        self.assertEqual(noscript.count("旅行清单.pdf"), 1)

    def test_media_json_only_and_unavailable_reason_are_preserved(self):
        item = self.media_source()
        item["resolve_media"] = lambda *args, **kwargs: [{"kind": "image", "status": "missing", "path": None,
            "mime_type": None, "byte_length": None, "sha256": None, "source_type": "synthetic",
            "reason": "本机未下载此图片"}]
        result = export(self.root, [item], formats=("json",))
        payload = json.loads(Path(result["json_path"]).read_text("utf-8"))
        self.assertEqual(payload["messages"][0]["media_assets"][0]["reason"], "本机未下载此图片")
        self.assertEqual(result["resource_counts"]["media_unavailable"], 1)
        self.assertFalse((Path(result["path"]) / "resources").exists())

    def test_cancellation_after_resource_resolution_leaves_no_product_or_owned_stage(self):
        item = self.media_source()
        event = threading.Event()
        result = export(self.root, [item], cancel=event)
        self.assertTrue(result["cancelled"])
        self.assertEqual(result["counts"]["conversations"], 0)
        self.assertFalse([path for path in (self.root / "导出").iterdir() if path.is_dir()])

    def test_publication_commit_failure_rolls_back_resources_with_whole_product(self):
        item = self.media_source()
        original = archive._write_marker

        def fail_commit(stage, journal):
            if journal["state"] == "committed":
                raise OSError("synthetic failure")
            original(stage, journal)

        with mock.patch.object(archive, "_write_marker", fail_commit):
            with self.assertRaises(archive.ArchiveError):
                export(self.root, [item])
        self.assertFalse([path for path in (self.root / "导出").iterdir() if path.is_dir()])

    def test_prepared_resource_product_is_recovered_and_changed_resource_is_preserved(self):
        for changed in (False, True):
            with self.subTest(changed=changed), tempfile.TemporaryDirectory() as directory:
                item = self.media_source()
                original = archive._cleanup_stage

                def leave_stage(root, stage, *, rollback):
                    if not rollback:
                        raise PermissionError("synthetic interruption")
                    return original(root, stage, rollback=rollback)

                with mock.patch.object(archive, "_cleanup_stage", leave_stage):
                    result = export(directory, [item])
                product = Path(result["path"])
                stage = next(product.parent.glob(archive.STAGE_PREFIX + "*"))
                journal_path = stage / archive.MARKER
                journal = json.loads(journal_path.read_text("utf-8"))
                journal["state"] = "prepared"
                journal_path.write_text(json.dumps(journal), "utf-8")
                resource = Path(result["resources"][0]["path"])
                if changed:
                    resource.write_bytes(b"foreign replacement")
                    with self.assertRaises(archive.ArchiveError):
                        archive._recover(product.parent)
                    self.assertTrue(stage.exists())
                    self.assertEqual(resource.read_bytes(), b"foreign replacement")
                else:
                    archive._recover(product.parent)
                    self.assertFalse(stage.exists())
                    self.assertFalse(product.exists())

    def test_unknown_resource_is_never_removed(self):
        product = self.root / "payload"
        stage = self.root / "stage"
        product.mkdir()
        stage.mkdir()
        materializer = ResourceMaterializer(stage, product)
        try:
            foreign = product / "resources" / "images" / "foreign.txt"
            foreign.parent.mkdir(parents=True)
            foreign.write_text("preserve", "utf-8")
            from chat_archive_resources import inspect_resources
            with self.assertRaises(ResourceError):
                inspect_resources(product, materializer.inventory)
            self.assertEqual(foreign.read_text("utf-8"), "preserve")
        finally:
            materializer.close()

    def test_unknown_top_level_file_added_after_inventory_validation_is_preserved(self):
        product = self.root / "payload"
        product.mkdir()
        (product / "messages.json").write_text("{}", "utf-8")
        journal = {"files": [{"stage": "messages.json", "name": "messages.json"}]}
        original = archive._product_inventory
        foreign = product / "foreign-analysis.txt"

        def inject_after_check(*args, **kwargs):
            directories = original(*args, **kwargs)
            foreign.write_text("keep this independently added file", "utf-8")
            return directories

        with mock.patch.object(archive, "_product_inventory", side_effect=inject_after_check):
            with self.assertRaises(OSError):
                archive._remove_product(product, journal)
        self.assertTrue(product.is_dir())
        self.assertEqual(foreign.read_text("utf-8"), "keep this independently added file")

    def test_paths_with_traversal_external_or_wrong_category_are_rejected(self):
        product = self.root / "payload"
        product.mkdir()
        for relative in ("../external.png", "resources/images/../foreign.png", "/tmp/image.png",
                         "resources/scripts/" + "a" * 64 + ".js", "resources/images/short.png",
                         "resources\\images\\" + "a" * 64 + ".png"):
            with self.subTest(relative=relative), self.assertRaises(ResourceError):
                resource_path(product, relative)

    def test_materialized_original_record_identity_and_order_remain_stable(self):
        item = self.media_source()
        original_iter = item["iter_messages"]
        item["iter_messages"] = lambda cancel=None: ({**entry, "record": {**entry["record"],
            "server_id": "9223372036854775806", "content": "原文\n<xml> 保留"}}
            for entry in original_iter(cancel=cancel))
        result = export(self.root, [item], formats=("json",))
        payload = json.loads(Path(result["json_path"]).read_text("utf-8"))
        self.assertEqual(payload["messages"][0]["server_id"], "9223372036854775806")
        self.assertEqual(payload["messages"][0]["content"], "原文\n<xml> 保留")
        self.assertEqual([entry["message_id"] for entry in payload["display_messages"]], ["11", "12"])

    def test_source_changes_during_materialization_are_rejected(self):
        item = self.media_source()
        original_iter = item["iter_messages"]
        iterations = 0

        def mutate(cancel=None):
            nonlocal iterations
            iterations += 1
            for entry in original_iter(cancel=cancel):
                if iterations > 1:
                    entry["record"]["content"] = "changed source"
                yield entry

        item["iter_messages"] = mutate
        with self.assertRaises(archive.ArchiveError) as error:
            export(self.root, [item], formats=("json",))
        self.assertEqual(error.exception.code, "cache_changed")
        self.assertFalse([path for path in (self.root / "导出").iterdir() if path.is_dir()])

    def test_large_output_hash_checks_cancel_between_bounded_reads(self):
        path = self.root / "synthetic-large.json"
        content = b"a" * (3 * 1024 * 1024)
        path.write_bytes(content)
        cancel = threading.Event()
        hash_impl = hashlib.sha256
        updates = []

        class CancelAfterFirstBlock:
            def __init__(self):
                self.digest = hash_impl()

            def update(self, block):
                updates.append(len(block))
                self.digest.update(block)
                cancel.set()

            def hexdigest(self):
                return self.digest.hexdigest()

        with mock.patch.object(archive.hashlib, "sha256", side_effect=CancelAfterFirstBlock):
            with self.assertRaises(SnapshotCancelled):
                archive._file_hash(path, cancel)
        self.assertEqual(updates, [1024 * 1024])
        self.assertEqual(path.read_bytes(), content)
        self.assertEqual(archive._file_hash(path), hash_impl(content).hexdigest())


if __name__ == "__main__":
    unittest.main()
