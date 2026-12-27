"""Offline dataset QA using explicit fixtures and the real archive exporters."""
from __future__ import annotations

import csv
from contextlib import closing, redirect_stdout, redirect_stderr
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

APP_DIR = Path(__file__).resolve().parents[1]
TEST_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(APP_DIR))
sys.path.insert(0, str(APP_DIR / "backend"))
sys.path.insert(0, str(TEST_DIR))

import analysis_export as analysis


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


def write_chat(root, rows, *, peer="peer_a", append=False):
    folder = root / "聊天" / "conversations" / peer
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "index.html").write_text("<p>合成来源</p>", encoding="utf-8")
    source = folder / "messages.jsonl"
    source.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")
    index = root / "聊天" / "manifest.json"
    manifest = json.loads(index.read_text("utf-8")) if append and index.exists() else {"domain": "chat", "conversations": []}
    manifest["conversations"] = [row for row in manifest["conversations"] if row["username"] != peer]
    manifest["conversations"].append({"username": peer, "display_name": "合成会话 " + peer,
        "is_group": peer.endswith("@chatroom"), "message_count": len(rows),
        "dir": "conversations/" + peer, "page": "conversations/" + peer + "/index.html"})
    write_json(index, manifest)
    return source


def rows_from(root, table):
    connection = sqlite3.connect((root / "data" / "archive.sqlite").as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in connection.execute(f'SELECT * FROM "{table}" ORDER BY rowid')]
    finally:
        connection.close()


def snapshot(root):
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob("*") if path.is_file()}


class DatasetCase(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="analysis 中文 ")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "product"
        self.root.mkdir()

    def build(self, domain="chat", **kwargs):
        return analysis.build_dataset(self.root, account_id="account:synthetic", domain=domain, **kwargs)


class DatasetTests(DatasetCase):
    def test_prepared_dataset_is_valid_but_not_published(self):
        write_chat(self.root, [{"content": "prepared only", "id": "1"}])
        with analysis.prepare_dataset(self.root, account_id="account:synthetic", domain="chat") as (metadata, stage):
            self.assertEqual(stage.parent, self.root)
            self.assertRegex(stage.name, r"^\.analysis-prepare-[0-9a-f]{32}$")
            self.assertFalse((self.root / "data").exists())
            self.assertTrue((self.root / ".analysis-write.lock").is_file())
            self.assertEqual(metadata["counts"]["records"], 1)
            self.assertEqual(analysis._inspect_bundle(self.root, stage, account_id="account:synthetic", domain="chat", demo=False), metadata)
        self.assertFalse(stage.exists())
        self.assertFalse((self.root / "data").exists())
        self.assertFalse((self.root / ".analysis-write.lock").exists())

    def test_prepare_holds_lock_and_preserves_live_data_until_caller_publishes(self):
        write_chat(self.root, [{"content": "old"}])
        self.build()
        previous = snapshot(self.root / "data")
        write_chat(self.root, [{"content": "new"}, {"content": "second"}])
        with analysis.prepare_dataset(self.root, account_id="account:synthetic", domain="chat") as (metadata, stage):
            self.assertEqual(metadata["counts"]["records"], 2)
            self.assertEqual(snapshot(self.root / "data"), previous)
            with self.assertRaises(analysis.AnalysisError) as error:
                self.build()
            self.assertEqual(error.exception.code, "dataset_busy")
            self.assertTrue(stage.is_dir())
            self.assertTrue((self.root / ".analysis-write.lock").is_file())
        self.assertEqual(snapshot(self.root / "data"), previous)
        self.assertFalse(stage.exists())
        self.assertFalse((self.root / ".analysis-write.lock").exists())

    def test_prepare_caller_failure_or_cancel_cleans_only_its_stage(self):
        write_chat(self.root, [{"content": "old"}])
        self.build()
        (self.root / "analysis.html").write_text("previous page", encoding="utf-8")
        unrelated = self.root / (".analysis-prepare-" + "a" * 32)
        unrelated.mkdir()
        (unrelated / "keep.txt").write_text("other invocation", encoding="utf-8")
        previous = snapshot(self.root)
        for exception in (RuntimeError("caller page failed"), OSError("caller disk failed"), analysis.AnalysisCancelled()):
            with self.subTest(exception=type(exception).__name__):
                with self.assertRaises(type(exception)) as raised:
                    with analysis.prepare_dataset(self.root, account_id="account:synthetic", domain="chat") as (_, stage):
                        self.assertTrue(stage.is_dir())
                        raise exception
                self.assertIs(raised.exception, exception)
                self.assertFalse(stage.exists())
                self.assertEqual(snapshot(self.root), previous)

    def test_prepared_stage_renamed_into_live_data_survives_context_exit(self):
        write_chat(self.root, [{"content": "caller publishes"}])
        with analysis.prepare_dataset(self.root, account_id="account:synthetic", domain="chat") as (metadata, stage):
            stage.rename(self.root / "data")
            self.assertTrue((self.root / ".analysis-write.lock").is_file())
        self.assertFalse(stage.exists())
        self.assertFalse((self.root / ".analysis-write.lock").exists())
        self.assertEqual(analysis.check_dataset(self.root), metadata)

    def test_unicode_big_ids_duplicate_rows_time_and_csv_round_trip(self):
        body = '=HYPERLINK("https://example.invalid")\n中文🙂\t"引号"\x00'
        rows = [{"server_id": 184467440737095516159999, "sort_seq": 184467440737095516159998,
                 "content": body, "sender_username": "me", "sender": "甲", "time": 1704038400, "kind": "text"},
                {"server_id": "0", "content": "相同正文", "sort_seq": "7", "time": 0},
                {"server_id": None, "content": "相同正文", "sort_seq": "7", "time": 0},
                {"content": "\t@SUM(1+1)", "time": "2024-01-01 08:30:00"}]
        write_chat(self.root, rows)
        result = self.build()
        records = rows_from(self.root, "records")
        self.assertEqual(result["counts"]["records"], 4)
        self.assertEqual(len({r["record_id"] for r in records}), 4)
        self.assertEqual(records[0]["source_id"], str(rows[0]["server_id"]))
        self.assertEqual(records[0]["sort_seq"], str(rows[0]["sort_seq"]))
        self.assertEqual(records[0]["content"], body)
        self.assertEqual((records[0]["datetime_utc"], records[0]["local_day"], records[0]["local_hour"]),
                         ("2023-12-31T16:00:00Z", "2024-01-01", 0))
        self.assertEqual(records[3]["datetime_utc"], "2024-01-01T00:30:00Z")
        for row in records[1:3]:
            self.assertIsNone(row["source_id"])
            self.assertIsNone(row["timestamp_epoch"])
            self.assertIsNone(row["datetime_utc"])
            self.assertIsNone(row["local_day"])
        exported = [json.loads(line) for line in (self.root / "data/jsonl/records.jsonl").read_text("utf-8").splitlines()]
        self.assertEqual({r["record_id"]: r for r in exported}, {r["record_id"]: r for r in records})
        raw_csv = (self.root / "data/csv/records.csv").read_bytes()
        self.assertTrue(raw_csv.startswith(b"\xef\xbb\xbf"))
        with (self.root / "data/csv/records.csv").open(encoding="utf-8-sig", newline="") as stream:
            csv_rows = {row["record_id"]: row for row in csv.DictReader(stream)}
        self.assertEqual(csv_rows[records[0]["record_id"]]["content"], "'" + body)
        self.assertEqual(csv_rows[records[0]["record_id"]]["source_id"], "'" + str(rows[0]["server_id"]))
        self.assertEqual(csv_rows[records[3]["record_id"]]["content"], "'\t@SUM(1+1)")
        self.assertEqual(result, analysis.check_dataset(self.root))
        self.build()
        self.assertEqual([r["record_id"] for r in rows_from(self.root, "records")], [r["record_id"] for r in records])

    def test_account_ids_are_namespaced_and_xml_content_stays_exact(self):
        body = '<msg><aeskey>private-in-original-content</aeskey><url>x</url></msg>'
        source = write_chat(self.root, [{"id": "same", "content": body, "aeskey": "never-copy-metadata",
            "cdn": {"key": "not-a-column"}, "database": "C:/private/decrypted.db"}])
        self.build()
        other = self.root.parent / "other"
        write_chat(other, [{"id": "same", "content": body}])
        analysis.build_dataset(other, account_id="different-account", domain="chat")
        first, second = rows_from(self.root, "records")[0], rows_from(other, "records")[0]
        self.assertNotEqual(first["record_id"], second["record_id"])
        self.assertEqual(first["content"], body)
        self.assertEqual(first["source_path"], source.relative_to(self.root).as_posix())
        payload = (self.root / "data/jsonl/records.jsonl").read_text("utf-8")
        self.assertNotIn("never-copy-metadata", payload)
        self.assertNotIn("C:/private", payload)

    def test_chat_explicit_readable_text_including_empty_takes_precedence(self):
        raw = '<msg><appmsg><title>原文件.txt</title><type>6</type><appattach><aeskey>private-key</aeskey></appattach></appmsg></msg>'
        source = write_chat(self.root, [
            {"id": "ready", "base_type": 49, "content": raw, "content_text": "[文件] 已解析.txt", "summary": "简短说明"},
            {"id": "empty", "base_type": 49, "content": raw, "content_text": ""},
        ])
        original = source.read_bytes()
        self.build()
        first, empty = rows_from(self.root, "records")
        self.assertEqual((first["content"], first["summary"]), ("[文件] 已解析.txt", "简短说明"))
        self.assertEqual((empty["content"], empty["summary"]), ("", ""))
        self.assertEqual(source.read_bytes(), original)

    def test_legacy_chat_protocol_is_readable_in_all_analysis_formats_and_raw_is_locatable(self):
        raw = '<msg><appmsg><title><![CDATA[会议 & 记录.txt]]></title><type>6</type><appattach><aeskey>private-key</aeskey><totallen>24</totallen></appattach></appmsg></msg>'
        suffix = '<msgsource><atuserlist>technical-peer</atuserlist></msgsource>'
        source = write_chat(self.root, [
            {"id": "file", "base_type": 49, "content": raw, "summary": raw},
            {"id": "text", "base_type": 1, "content": "正文\n第二行\n" + suffix},
        ])
        original = source.read_bytes()
        metadata = self.build()
        records = rows_from(self.root, "records")
        self.assertEqual((records[0]["content"], records[0]["summary"]), ("[文件] 会议 & 记录.txt", "[文件] 会议 & 记录.txt"))
        self.assertEqual((records[1]["content"], records[1]["summary"]), ("正文\n第二行", "正文\n第二行"))
        for record in records:
            self.assertEqual(record["source_path"], source.relative_to(self.root).as_posix())
        self.assertEqual(source.read_bytes(), original)
        self.assertEqual(json.loads(source.read_text("utf-8").splitlines()[0])["content"], raw)
        for kind in ("csv", "jsonl"):
            exported = (self.root / f"data/{kind}/records.{kind}").read_text("utf-8-sig")
            self.assertNotIn("private-key", exported)
            self.assertNotIn("technical-peer", exported)
            self.assertNotIn("<appmsg>", exported)
            self.assertNotIn("raw_content", exported)
        self.assertEqual(metadata["schema_version"], 1)
        self.assertEqual(set(metadata["counts"]), set(analysis.TABLES))
        self.assertIn("content_text", metadata["text_semantics"]["records.content"])
        self.assertIn("source_path", metadata["text_semantics"]["chat_raw_source"])
        schema = json.loads((self.root / "data/schema.json").read_text("utf-8"))
        fields = {field["name"]: field["semantics"] for field in schema["tables"]["records"]["columns"]}
        self.assertIn("可读分析文本", fields["content"])
        self.assertIn("原消息 content", fields["content"])

    def test_legacy_chat_json_fallback_derives_readable_text(self):
        source = write_chat(self.root, [{"content": "placeholder"}])
        source.unlink()
        raw = '<msg><appmsg><title>离线文件.txt</title><type>6</type></appmsg></msg>'
        json_source = source.with_suffix(".json")
        write_json(json_source, {"messages": [{"id": "legacy", "base_type": 49, "content": raw}]})
        original = json_source.read_bytes()
        self.build()
        record = rows_from(self.root, "records")[0]
        self.assertEqual((record["content"], record["summary"]), ("[文件] 离线文件.txt", "[文件] 离线文件.txt"))
        self.assertEqual(record["source_path"], json_source.relative_to(self.root).as_posix())
        self.assertEqual(json_source.read_bytes(), original)

    def test_chat_legacy_local_type_low_bits_supply_missing_base_type(self):
        raw = '<msg><appmsg><type>5</type><title>文章</title><url>https://example.invalid/hidden</url></appmsg></msg>'
        source = write_chat(self.root, [{"id": str(local_type), "local_type": str(local_type), "kind": "链接/文件",
            "content": raw, "summary": raw, "parse_status": "ok"} for local_type in (49, (6 << 32) | 49)])
        original = source.read_bytes()
        self.build()
        for record in rows_from(self.root, "records"):
            self.assertEqual((record["base_type"], record["content"], record["summary"]), (49, "文章", "文章"))
        self.assertEqual(source.read_bytes(), original)

    def test_chat_decode_failure_ignores_stale_readable_fields(self):
        source = write_chat(self.root, [{"id": f"failed-{index}", "base_type": 49, "content": content,
            "content_text": "不能冒充成功正文", "summary": "不能冒充成功摘要", "parse_status": "error",
            "parse_error": "zstd_error", "raw_content_b64": "U1lOVEhFVElDLVJBVy1CWVRFUw=="}
            for index, content in enumerate(("", "部分原解码正文"))])
        original = source.read_bytes()
        metadata = self.build()
        for record, content in zip(rows_from(self.root, "records"), ("", "部分原解码正文")):
            self.assertEqual((record["content"], record["summary"]), (content, "[不可解析] 内容解码失败"))
            self.assertEqual((record["parse_status"], record["parse_error"]), ("error", "zstd_error"))
        self.assertEqual(metadata["coverage"]["decode_errors"], 2)
        self.assertEqual(rows_from(self.root, "conversations")[0]["coverage"], "partial")
        self.assertEqual(source.read_bytes(), original)
        self.assertNotIn("不能冒充", (self.root / "data/jsonl/records.jsonl").read_text("utf-8"))

    def test_chat_fallback_ids_use_raw_content_and_stay_stable_with_explicit_text(self):
        messages = [{"base_type": 3, "content": f'<msg><img aeskey="private-{index}"/></msg>'} for index in (1, 2)]
        write_chat(self.root, messages)
        self.build()
        original_records = rows_from(self.root, "records")
        self.assertEqual({row["content"] for row in original_records}, {"[图片]"})
        original_ids = [row["record_id"] for row in original_records]
        self.assertEqual(len(set(original_ids)), 2)
        for message in messages:
            message["content_text"] = "新的可读图片说明"
        write_chat(self.root, messages)
        self.build()
        self.assertEqual([row["record_id"] for row in rows_from(self.root, "records")], original_ids)

    def test_legacy_schema_one_description_is_accepted_but_other_edits_are_rejected(self):
        write_chat(self.root, [{"content": "旧数据"}])
        self.build()
        schema_path = self.root / "data/schema.json"
        schema = json.loads(schema_path.read_text("utf-8"))
        schema["text_semantics"] = "SQLite/JSONL 保留正文；不额外复制 CDN/AES/key 字段。正文自身可能含私人技术信息。"
        for column in schema["tables"]["records"]["columns"]:
            if column["name"] == "content":
                column["semantics"] = "来源正文原样保存，含 Unicode、换行及可能存在的原始 XML。"
            if column["name"] == "summary":
                column["semantics"] = "来源提供的摘要；不截断、不替代 content。"
        metadata_path = self.root / "data/dataset.json"
        metadata = json.loads(metadata_path.read_text("utf-8"))
        metadata.pop("text_semantics")
        write_json(schema_path, schema)
        metadata["checksums"]["data/schema.json"] = hashlib.sha256(schema_path.read_bytes()).hexdigest()
        write_json(metadata_path, metadata)
        self.assertEqual(analysis.check_dataset(self.root), metadata)
        schema["tables"]["records"]["columns"][0]["semantics"] = "unregistered contract"
        write_json(schema_path, schema)
        metadata["checksums"]["data/schema.json"] = hashlib.sha256(schema_path.read_bytes()).hexdigest()
        write_json(metadata_path, metadata)
        with self.assertRaises(analysis.AnalysisError) as error:
            analysis.check_dataset(self.root)
        self.assertEqual(error.exception.code, "invalid_dataset_schema")

    def test_readable_chat_derivation_does_not_change_moments_or_favorites(self):
        raw = '<msg><appmsg><title>用户自己写的 XML</title><type>6</type></appmsg></msg>'
        write_json(self.root / "manifest.json", {"posts": [{"id": "moment", "text": raw,
            "summary": raw, "base_type": 49, "content_text": "不能覆盖朋友圈"}]})
        self.build("moments")
        record = rows_from(self.root, "records")[0]
        self.assertEqual((record["content"], record["summary"]), (raw, raw))
        favorite_root = self.root.parent / "favorites"
        write_json(favorite_root / "收藏/manifest.json", {"items": [{"local_id": "favorite", "desc": raw,
            "summary": raw, "base_type": 49, "content_text": "不能覆盖收藏"}]})
        analysis.build_dataset(favorite_root, account_id="account:synthetic", domain="favorites")
        record = rows_from(favorite_root, "records")[0]
        self.assertEqual((record["content"], record["summary"]), (raw, raw))

    def test_decode_error_is_retained_with_partial_coverage_and_raw_source(self):
        write_chat(self.root, [{"server_id": "1", "content": "正常", "parse_status": "ok"},
            {"server_id": "2", "content": "", "parse_status": "error", "parse_error": "zstd_error",
             "raw_content_b64": "U1lOVEhFVElDLVJBVy1CWVRFUw=="}])
        result = self.build()
        self.assertEqual(result["coverage"]["decode_errors"], 1)
        self.assertEqual(rows_from(self.root, "conversations")[0]["coverage"], "partial")
        row = rows_from(self.root, "records")[1]
        self.assertEqual((row["parse_status"], row["parse_error"]), ("error", "zstd_error"))
        self.assertTrue(any(w["code"] == "message_decode_error" for w in result["source_warnings"]))
        self.assertNotIn("raw_content_b64", (self.root / "data/jsonl/records.jsonl").read_text("utf-8"))
        self.assertIn("raw_content_b64", (self.root / row["source_path"]).read_text("utf-8"))

    def test_legacy_missing_raw_source_preserves_conversation_count_without_fabrication(self):
        source = write_chat(self.root, [{"content": "old"}])
        source.unlink()
        result = self.build()
        self.assertEqual(result["counts"]["records"], 0)
        row = rows_from(self.root, "conversations")[0]
        self.assertEqual((row["declared_count"], row["record_count"], row["coverage"]), (1, 0, "missing_source"))
        self.assertTrue(any(w["code"] == "missing_message_source" for w in result["source_warnings"]))

    def test_legacy_json_fallback_and_declared_mismatch(self):
        source = write_chat(self.root, [{"content": "first"}])
        source.unlink()
        write_json(source.with_suffix(".json"), {"messages": [{"content": "old format"}, {"content": "second"}]})
        result = self.build()
        self.assertEqual(result["counts"]["records"], 2)
        self.assertEqual(rows_from(self.root, "conversations")[0]["coverage"], "partial")

    def test_moments_interactions_media_and_extra_records(self):
        album = self.root / "albums/a"
        write_json(self.root / "albums.json", {"albums": {"a": {"title": "合成相册", "path": "albums/a/index.html"}}})
        write_json(album / "manifest.json", {"profile_username": "author", "extra_archive_path": "其他记录/index.html", "posts": [
            {"id": "big-1", "username": "author", "text": "动态\n正文", "timestamp": 1704038400,
             "comments": [{"username": "friend", "nickname": "乙", "to_username": "author", "content": "回复🙂",
                           "create_time_str": "2024-01-01 10:00:00"}],
             "likes": [{"username": "friend", "nickname": "乙"}],
             "media": [{"type": "image", "path": "assets/a.jpg", "status": "downloaded", "cdn": {"aeskey": "omit"}}]}]})
        (album / "index.html").write_text("main", encoding="utf-8")
        (album / "assets").mkdir()
        (album / "assets/a.jpg").write_bytes(b"synthetic")
        write_json(album / "其他记录/manifest.json", {"posts": [{"id": "extra", "text": "补充", "timestamp": 0}]})
        (album / "其他记录/index.html").write_text("extra", encoding="utf-8")
        result = self.build("moments")
        self.assertEqual((result["counts"]["records"], result["counts"]["interactions"], result["counts"]["media"]), (2, 2, 1))
        interactions = rows_from(self.root, "interactions")
        comment = next(row for row in interactions if row["kind"] == "comment")
        self.assertEqual(comment["local_hour"], 10)
        self.assertEqual(comment["content"], "回复🙂")
        self.assertIsNotNone(comment["reply_to_id"])
        self.assertEqual(rows_from(self.root, "media")[0]["local_path"], "albums/a/assets/a.jpg")
        self.assertEqual(rows_from(self.root, "records")[1]["source_path"], "albums/a/其他记录/manifest.json")

    def test_demo_uses_only_explicit_records_not_display_counts(self):
        write_json(self.root / "demo-data.json", {"demo": True, "domain": "chat",
            "items": [{"id": "chat", "title": "演示", "count": 9999}],
            "records": [{"id": "one", "container_id": "chat", "content": "明确一条"}]})
        result = self.build(demo=True)
        self.assertEqual(result["counts"]["records"], 1)
        self.assertTrue(result["demo"])

    def test_cancel_and_failed_generation_leave_previous_data_byte_identical(self):
        write_chat(self.root, [{"id": "old", "content": "old"}])
        self.build()
        previous = snapshot(self.root / "data")
        write_chat(self.root, [{"id": "new", "content": "new"}])
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(analysis.AnalysisCancelled):
            self.build(cancel=cancel)
        self.assertEqual(snapshot(self.root / "data"), previous)
        cancel.clear()
        original_hash = analysis._hash

        def cancel_on_hash(path, signal=None):
            cancel.set()
            return original_hash(path, signal)

        with mock.patch.object(analysis, "_hash", side_effect=cancel_on_hash), self.assertRaises(analysis.AnalysisCancelled):
            self.build(cancel=cancel)
        self.assertEqual(snapshot(self.root / "data"), previous)
        with mock.patch.object(analysis, "_write_tabular", side_effect=OSError("synthetic failure")), self.assertRaises(analysis.AnalysisError):
            self.build()
        self.assertEqual(snapshot(self.root / "data"), previous)
        self.assertFalse(list(self.root.glob(".analysis-*")))

    def test_cancellation_during_message_iteration_preserves_previous_dataset(self):
        write_chat(self.root, [{"content": "old"}])
        self.build()
        previous = snapshot(self.root / "data")
        write_chat(self.root, [{"id": str(index), "content": "new"} for index in range(50)])
        cancel = threading.Event()
        original = analysis._Dataset.record
        examined = 0

        def stop_after_three(writer, *args, **kwargs):
            nonlocal examined
            examined += 1
            if examined == 3:
                cancel.set()
            return original(writer, *args, **kwargs)

        with mock.patch.object(analysis._Dataset, "record", new=stop_after_three), self.assertRaises(analysis.AnalysisCancelled):
            self.build(cancel=cancel)
        self.assertEqual(examined, 3)
        self.assertEqual(snapshot(self.root / "data"), previous)

    def test_rename_failure_restores_old_directory(self):
        write_chat(self.root, [{"content": "old"}])
        self.build()
        previous = snapshot(self.root / "data")
        write_chat(self.root, [{"content": "new"}])
        rename = Path.rename

        def fail_stage(path, target):
            if path.name.startswith(".analysis-prepare-"):
                raise PermissionError("synthetic file lock")
            return rename(path, target)

        with mock.patch.object(Path, "rename", new=fail_stage), self.assertRaises(analysis.AnalysisError):
            self.build()
        self.assertEqual(snapshot(self.root / "data"), previous)
        self.assertFalse(list(self.root.glob(".analysis-*")))

    def test_unowned_data_and_extra_files_are_never_replaced(self):
        write_chat(self.root, [{"content": "one"}])
        (self.root / "data").mkdir()
        (self.root / "data/user-file.txt").write_text("keep", encoding="utf-8")
        with self.assertRaises(analysis.AnalysisError) as error:
            self.build()
        self.assertEqual(error.exception.code, "unowned_dataset")
        (self.root / "data/user-file.txt").unlink()
        (self.root / "data").rmdir()
        self.build()
        (self.root / "data/user-file.txt").write_text("keep", encoding="utf-8")
        old = snapshot(self.root / "data")
        with self.assertRaises(analysis.AnalysisError):
            self.build()
        self.assertEqual(snapshot(self.root / "data"), old)

    def test_explicit_manifest_paths_reject_traversal_private_directories_and_absolute_paths(self):
        for path in ("../outside", "C:/private/decrypted.db", "data/private", "work/private", "safe/./other"):
            with self.subTest(path=path):
                write_json(self.root / "聊天/manifest.json", {"conversations": [{"username": "peer", "dir": path}]})
                with self.assertRaises(analysis.AnalysisError) as error:
                    self.build()
                self.assertEqual(error.exception.code, "unsafe_source_path")
                self.assertFalse((self.root / "data").exists())

    def test_declared_source_symlink_is_rejected(self):
        source = write_chat(self.root, [{"content": "safe"}])
        outside = self.root.parent / "private.jsonl"
        source.rename(outside)
        try:
            source.symlink_to(outside)
        except OSError as exc:
            self.skipTest("Host cannot create test symlinks: " + str(exc))
        with self.assertRaises(analysis.AnalysisError) as error:
            self.build()
        self.assertEqual(error.exception.code, "unsafe_source_path")

    def test_check_is_read_only_and_detects_corrupt_exports(self):
        write_chat(self.root, [{"content": "one"}])
        self.build()
        previous = snapshot(self.root)
        analysis.check_dataset(self.root)
        self.assertEqual(snapshot(self.root), previous)
        with (self.root / "data/csv/records.csv").open("ab") as stream:
            stream.write(b"tamper")
        with self.assertRaises(analysis.AnalysisError) as error:
            analysis.check_dataset(self.root)
        self.assertEqual(error.exception.code, "dataset_checksum_mismatch")

    def test_check_rejects_broken_foreign_keys_after_matching_file_hash(self):
        write_chat(self.root, [{"content": "one", "sender_username": "peer"}])
        self.build()
        database = self.root / "data/archive.sqlite"
        with closing(sqlite3.connect(database)) as connection:
            connection.execute("UPDATE records SET sender_id='not-a-declared-identity'")
            connection.commit()
        metadata = json.loads((self.root / "data/dataset.json").read_text("utf-8"))
        metadata["checksums"]["data/archive.sqlite"] = hashlib.sha256(database.read_bytes()).hexdigest()
        write_json(self.root / "data/dataset.json", metadata)
        previous = snapshot(self.root)
        with self.assertRaises(analysis.AnalysisError) as error:
            analysis.check_dataset(self.root)
        self.assertEqual(error.exception.code, "invalid_relations")
        self.assertEqual(snapshot(self.root), previous)

    def test_builder_rejects_conflicting_product_owner_before_creating_data(self):
        write_chat(self.root, [{"content": "one"}])
        write_json(self.root / ".desktop-product.json", {"account_id": "other", "domain": "chat", "demo": False})
        previous = snapshot(self.root)
        with self.assertRaises(analysis.AnalysisError) as error:
            self.build()
        self.assertEqual(error.exception.code, "dataset_owner_mismatch")
        self.assertEqual(snapshot(self.root), previous)

    def test_malformed_message_source_does_not_replace_existing_data(self):
        source = write_chat(self.root, [{"content": "old"}])
        self.build()
        previous = snapshot(self.root / "data")
        source.write_text('{"content":"broken"\n', encoding="utf-8")
        with self.assertRaises(analysis.AnalysisError) as error:
            self.build()
        self.assertEqual(error.exception.code, "invalid_message_source")
        self.assertEqual(snapshot(self.root / "data"), previous)

    def test_cli_infers_product_owner_and_checks_legacy_explicit_identity(self):
        write_chat(self.root, [{"content": "one"}])
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(analysis.main([str(self.root)]), 1)
            self.assertEqual(analysis.main([str(self.root), "--account-id", "account:synthetic", "--domain", "chat"]), 0)
            self.assertEqual(analysis.main([str(self.root), "--check"]), 0)
        write_json(self.root / ".desktop-product.json", {"account_id": "account:synthetic", "domain": "chat", "demo": False})
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(analysis.main([str(self.root)]), 0)
            self.assertEqual(analysis.main([str(self.root), "--account-id", "wrong"]), 1)


class FullDatasetTests(DatasetCase):
    def product(self, name, *, account="account:synthetic", timestamp="2024-01-01T00:00:00Z", text="one"):
        domain, fmt = analysis.PRODUCTS[name]
        root = self.root / name
        if domain == "chat":
            write_chat(root, [{"id": "same", "content": text}])
        elif domain == "moments":
            root.mkdir(parents=True, exist_ok=True)
            (root / "index.html").write_text("<p>合成相册</p>", encoding="utf-8")
            (root / "image.jpg").write_bytes(b"synthetic album image")
            write_json(root / "manifest.json", {"profile_username": "author", "posts": [
                {"id": "post", "username": "author", "author": "相册作者", "text": text,
                 "timestamp": 1704038400,
                 "comments": [{"username": "friend", "nickname": "评论者", "content": "评论正文"}],
                 "media": [{"type": "image", "path": "image.jpg", "status": "saved"}]}]})
        elif domain == "contacts":
            write_json(root / "contacts.json", {"contacts": [{"username": "friend", "display_name": "好友"}]})
        elif domain == "favorites":
            write_json(root / "收藏/manifest.json", {"items": [
                {"local_id": "favorite", "desc": text, "tags": ["旧收藏标签"]}]})
        elif domain == "media":
            write_json(root / "媒体库/manifest.json", {"items": {"images": [
                {"id": "cached-image", "filename": "旧媒体.jpg", "status": "missing"}]}})
        analysis.build_dataset(root, account_id=account, domain=domain)
        write_json(root / ".desktop-product.json", {"account_id": account, "domain": domain, "format": fmt,
            "demo": False, "time": timestamp, "output": "C:/private/original/path"})
        return root

    def test_full_prefers_html_deduplicates_formats_and_keeps_accumulated_domains(self):
        html = self.product("聊天记录", text="html")
        self.product("聊天记录-JSON", timestamp="2026-01-01T00:00:00Z", text="newer-json")
        self.product("朋友圈", text="moment")
        result = self.build("full")
        self.assertEqual(result["covered_domains"], ["moments", "chat"])
        self.assertEqual(result["counts"]["records"], 2)
        row = next(row for row in rows_from(self.root, "records") if row["domain"] == "chat")
        self.assertEqual(row["content"], "html")
        self.assertEqual(row["record_id"], rows_from(html, "records")[0]["record_id"])
        self.assertTrue(row["source_path"].startswith("聊天记录/聊天/"))
        self.assertTrue(row["view_path"].startswith("聊天记录/聊天/"))
        self.assertNotIn("C:/private", (self.root / "data/dataset.json").read_text("utf-8"))
        self.assertEqual(analysis.check_dataset(self.root)["counts"], result["counts"])

    def test_full_reads_legacy_chat_xml_as_clean_text_without_rewriting_product(self):
        product = self.root / "聊天记录"
        raw = '<msg><appmsg><title>旧版文件.txt</title><type>6</type><appattach><aeskey>private-legacy-key</aeskey></appattach></appmsg></msg>'
        write_chat(product, [{"id": "legacy", "base_type": 49, "content": raw, "summary": raw}])
        legacy_schema = analysis._schema(legacy_chat=True)
        with mock.patch.object(analysis, "_schema", return_value=legacy_schema), \
             mock.patch.object(analysis, "_chat_record_text", side_effect=lambda row, body: (body, row.get("summary", ""))):
            analysis.build_dataset(product, account_id="account:synthetic", domain="chat")
        write_json(product / ".desktop-product.json", {"account_id": "account:synthetic", "domain": "chat",
            "format": "html", "demo": False, "time": "2024-01-01T00:00:00Z"})
        original = snapshot(product)
        original_id = rows_from(product, "records")[0]["record_id"]
        self.build("full")
        record = rows_from(self.root, "records")[0]
        self.assertEqual((record["content"], record["summary"]), ("[文件] 旧版文件.txt", "[文件] 旧版文件.txt"))
        self.assertEqual(record["record_id"], original_id)
        self.assertTrue(record["source_path"].startswith("聊天记录/聊天/"))
        self.assertIn(raw, (self.root / record["source_path"]).read_text("utf-8"))
        self.assertEqual(snapshot(product), original)

    def test_full_keeps_new_chat_explicit_readable_text_without_second_parse(self):
        product = self.root / "聊天记录"
        raw = '<msg><appmsg><title>原文件.txt</title><type>6</type></appmsg></msg>'
        explicit = '<msg><appmsg><title>要分析的 XML 示例</title><type>6</type></appmsg></msg>'
        write_chat(product, [{"id": "explicit", "base_type": 49, "content": raw, "content_text": explicit}])
        analysis.build_dataset(product, account_id="account:synthetic", domain="chat")
        write_json(product / ".desktop-product.json", {"account_id": "account:synthetic", "domain": "chat",
            "format": "html", "demo": False, "time": "2024-01-01T00:00:00Z"})
        self.build("full")
        record = rows_from(self.root, "records")[0]
        self.assertEqual(record["content"], explicit)
        self.assertEqual(record["record_id"], rows_from(product, "records")[0]["record_id"])

    def test_full_chooses_newest_valid_fallback_skips_bad_owner_and_corrupt_hash(self):
        bad = self.product("聊天记录", text="bad-html")
        (bad / "data/csv/records.csv").write_text("corrupted", encoding="utf-8")
        self.product("聊天记录-JSON", timestamp="2024-01-01T00:00:00Z", text="old-json")
        self.product("聊天记录-MARKDOWN", timestamp="2025-01-01T00:00:00Z", text="new-markdown")
        self.product("朋友圈", account="another")
        result = self.build("full")
        self.assertEqual(result["covered_domains"], ["chat"])
        self.assertEqual(rows_from(self.root, "records")[0]["content"], "new-markdown")
        self.assertEqual(result["products"][0]["format"], "markdown")
        self.assertTrue({"skipped_product", "skipped_dataset"} <= {w["code"] for w in result["source_warnings"]})

    def test_full_ignores_retired_products_and_preserves_people_and_record_media(self):
        self.product("聊天记录")
        self.product("朋友圈")
        retired = [self.product(name, text="retired content") for name in ("联系人-JSON", "收藏", "媒体库")]
        previous = {path: snapshot(path) for path in retired}
        result = self.build("full")
        self.assertEqual(result["covered_domains"], ["moments", "chat"])
        self.assertEqual({product["domain"] for product in result["products"]}, {"moments", "chat"})
        self.assertEqual(result["counts"]["records"], 2)
        self.assertGreater(result["counts"]["identities"], 0)
        self.assertEqual(result["counts"]["interactions"], 1)
        self.assertEqual(result["counts"]["media"], 1)
        media = rows_from(self.root, "media")[0]
        self.assertEqual((self.root / media["local_path"]).read_bytes(), b"synthetic album image")
        self.assertTrue(any(row["display_name"] == "评论者" for row in rows_from(self.root, "identities")))
        for table in analysis.TABLES:
            self.assertTrue({row["domain"] for row in rows_from(self.root, table)} <= {"moments", "chat"})
        self.assertEqual({path: snapshot(path) for path in retired}, previous)
        warnings = " ".join(warning["message"] for warning in result["source_warnings"])
        for title in ("联系人", "收藏", "媒体库"):
            self.assertNotIn(title, warnings)

    def test_full_with_only_retired_products_refuses_without_changing_sources(self):
        for name in ("联系人", "收藏", "媒体库"):
            self.product(name)
        previous = snapshot(self.root)
        with self.assertRaises(analysis.AnalysisError) as error:
            self.build("full")
        self.assertEqual(error.exception.code, "no_valid_datasets")
        self.assertEqual(snapshot(self.root), previous)

    def test_historical_five_domain_full_remains_valid_and_rebuilds_to_active_scope(self):
        for name in ("朋友圈", "聊天记录", "联系人", "收藏", "媒体库"):
            self.product(name)
        with mock.patch.object(analysis, "AGGREGATE_DOMAINS", analysis.DOMAINS):
            historical = self.build("full")
        self.assertEqual(historical["covered_domains"], list(analysis.DOMAINS))
        self.assertEqual(analysis.check_dataset(self.root), historical)
        retired = {name: snapshot(self.root / name) for name in ("联系人", "收藏", "媒体库")}
        rebuilt = self.build("full")
        self.assertEqual(rebuilt["covered_domains"], ["moments", "chat"])
        self.assertEqual(analysis.check_dataset(self.root), rebuilt)
        self.assertEqual({name: snapshot(self.root / name) for name in retired}, retired)

    def test_full_rejects_absolute_links_even_if_database_hash_was_updated(self):
        bad = self.product("聊天记录")
        database = bad / "data/archive.sqlite"
        with closing(sqlite3.connect(database)) as connection:
            connection.execute("UPDATE records SET source_path='C:/private/original.db'")
            connection.commit()
        metadata = json.loads((bad / "data/dataset.json").read_text("utf-8"))
        metadata["checksums"]["data/archive.sqlite"] = hashlib.sha256(database.read_bytes()).hexdigest()
        write_json(bad / "data/dataset.json", metadata)
        self.product("聊天记录-JSON", text="valid")
        result = self.build("full")
        self.assertEqual(rows_from(self.root, "records")[0]["content"], "valid")
        self.assertTrue(any(w["code"] == "skipped_dataset" for w in result["source_warnings"]))

    def test_full_uses_only_fixed_registered_product_directories(self):
        self.product("聊天记录")
        write_chat(self.root / "私人临时目录", [{"content": "must not scan"}])
        result = self.build("full")
        self.assertEqual(result["counts"]["records"], 1)
        self.assertNotIn("must not scan", (self.root / "data/jsonl/records.jsonl").read_text("utf-8"))

    def test_full_cli_infers_account_root_and_refuses_to_replace_on_cancel(self):
        self.product("聊天记录")
        write_json(self.root / ".desktop-archive.json", {"account_id": "account:synthetic", "demo": False})
        with redirect_stdout(io.StringIO()):
            self.assertEqual(analysis.main([str(self.root)]), 0)
        previous = snapshot(self.root / "data")
        cancel = threading.Event()
        original = analysis._Dataset.insert

        def stop_on_record(writer, table, values, **kwargs):
            if writer.domain == "full" and table == "records":
                cancel.set()
            return original(writer, table, values, **kwargs)

        with mock.patch.object(analysis._Dataset, "insert", new=stop_on_record), self.assertRaises(analysis.AnalysisCancelled):
            self.build("full", cancel=cancel)
        self.assertEqual(snapshot(self.root / "data"), previous)


class ActualExporterTests(DatasetCase):
    def test_chat_real_exporters_all_formats_and_cumulative_selection(self):
        import chat_export
        from test_chat_export import make_shard

        shard = self.root.parent / "message_0.db"
        make_shard(shard, ["me", "peer_a", "peer_b"], {
            "peer_a": [(9007199254740993, 1, 1, "peer_a", 1704038400, "第一句\n🙂", 0)],
            "peer_b": [(22, 1, 2, "me", 1704038401, "第二句", 0)]})
        for name, exporter in (("html", chat_export.export_html), ("json", chat_export.export_json), ("markdown", chat_export.export_markdown)):
            with self.subTest(format=name):
                root = self.root / name
                exporter([shard], root / "聊天", usernames=["peer_a"])
                exporter([shard], root / "聊天", usernames=["peer_b"])
                result = analysis.build_dataset(root, account_id="test", domain="chat")
                self.assertEqual((result["counts"]["conversations"], result["counts"]["records"]), (2, 2))
                records = rows_from(root, "records")
                self.assertEqual({row["source_id"] for row in records}, {"9007199254740993", "22"})
                self.assertIn("第一句\n🙂", {row["content"] for row in records})

    def test_contacts_real_export_preserves_group_members_avatars_and_labels(self):
        import contact_export
        from test_contact_export import make_contact_db, make_head_db, png_bytes

        source = self.root.parent / "contacts.db"
        make_contact_db(source, people=[(1, "peer", "alias", "备注", "昵称", 0, 0, None),
            (2, "group@chatroom", "", "", "合成群", 0, 1, None), (3, "gh_synthetic", "", "", "合成公众号", 0, 0, None)],
            rooms=[(10, "group@chatroom", "peer")], memberships=[(10, 1)], labels=[(7, "同学", 0)])
        avatars = self.root.parent / "avatars.db"
        make_head_db(avatars, [("peer", png_bytes())])
        contact_export.export_contacts(source, avatars, self.root / "联系人")
        result = self.build("contacts")
        self.assertEqual(result["counts"]["group_members"], 1)
        self.assertEqual(result["counts"]["labels"], 1)
        people = rows_from(self.root, "identities")
        peer = next(row for row in people if row["source_id"] == "peer")
        self.assertEqual((peer["remark"], peer["alias"]), ("备注", "alias"))
        self.assertTrue(peer["avatar_path"].startswith("assets/avatars/"))
        self.assertEqual(rows_from(self.root, "group_members")[0]["role"], "owner")
        self.assertIsNone(rows_from(self.root, "labels")[0]["identity_id"])

    def test_moments_real_engine_uses_declared_extra_manifest(self):
        import engine
        from test_engine import profile_database

        account = self.root.parent / "synthetic-account"
        source = account / "db_storage/sns/sns.db"
        source.parent.mkdir(parents=True)
        profile_database(source, media_count=0)
        client = engine.MomentsEngine(self.root.parent / "session", APP_DIR)
        try:
            info = {"pid": 123, "dll_path": "", "version": "synthetic", "sha256": "", "hook_supported": False}
            with mock.patch.object(client, "detect_weixin", return_value=info):
                client.connect(account)
            client.run_export("selected_account", self.root)
            result = self.build("moments")
            main = json.loads((self.root / "manifest.json").read_text("utf-8"))
            extra = json.loads((self.root / "其他记录/manifest.json").read_text("utf-8"))
            self.assertEqual(result["counts"]["records"], len(main["posts"]) + len(extra["posts"]))
            self.assertEqual(result["counts"]["records"], 2)
            self.assertTrue(any(row["source_path"].startswith("其他记录/") for row in rows_from(self.root, "records")))
        finally:
            client.disconnect()


if __name__ == "__main__":
    unittest.main()
