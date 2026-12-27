"""Offline analysis regressions use only synthetic SQLite and local files."""
from __future__ import annotations

from pathlib import Path as _Path
import sys as _sys
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1] / "backend"))

import csv
from contextlib import closing
import hashlib
import io
import json
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import analysis_view as view
from analysis_export import _csv_cell
from brand_assets import favicon_link


SCHEMA = """
CREATE TABLE identities(identity_id TEXT PRIMARY KEY,account_id TEXT,domain TEXT,source_id TEXT,
    display_name TEXT,kind TEXT,remark TEXT,nickname TEXT,alias TEXT,avatar_path TEXT,source_path TEXT);
CREATE TABLE conversations(container_id TEXT PRIMARY KEY,account_id TEXT,domain TEXT,source_id TEXT,
    identity_id TEXT,title TEXT,kind TEXT,is_group INTEGER,declared_count INTEGER,record_count INTEGER,
    coverage TEXT,first_timestamp_epoch INTEGER,last_timestamp_epoch INTEGER,source_path TEXT,view_path TEXT);
CREATE TABLE records(record_id TEXT PRIMARY KEY,account_id TEXT,domain TEXT,container_id TEXT,
    sender_id TEXT,source_id TEXT,sort_seq TEXT,base_type INTEGER,title TEXT,content TEXT,summary TEXT,
    kind TEXT,timestamp_epoch INTEGER,datetime_utc TEXT,local_day TEXT,local_month TEXT,local_hour INTEGER,
    source_time TEXT,source_path TEXT,view_path TEXT);
CREATE TABLE interactions(interaction_id TEXT PRIMARY KEY,account_id TEXT,domain TEXT,record_id TEXT,
    kind TEXT,actor_id TEXT,reply_to_id TEXT,source_id TEXT,content TEXT,timestamp_epoch INTEGER,
    datetime_utc TEXT,local_day TEXT,local_month TEXT,local_hour INTEGER,source_time TEXT,source_path TEXT,view_path TEXT);
CREATE TABLE media(media_id TEXT PRIMARY KEY,account_id TEXT,domain TEXT,record_id TEXT,container_id TEXT,
    source_id TEXT,ordinal INTEGER,kind TEXT,status TEXT,filename TEXT,mime_type TEXT,bytes INTEGER,
    local_path TEXT,content_hash TEXT,width INTEGER,height INTEGER,reason TEXT,timestamp_epoch INTEGER,
    datetime_utc TEXT,local_day TEXT,local_month TEXT,local_hour INTEGER,source_time TEXT,source_path TEXT,view_path TEXT);
CREATE TABLE group_members(membership_id TEXT PRIMARY KEY,account_id TEXT,domain TEXT,group_id TEXT,
    member_id TEXT,ordinal INTEGER,role TEXT,source_path TEXT);
CREATE TABLE favorite_tags(tag_id TEXT PRIMARY KEY,account_id TEXT,domain TEXT,record_id TEXT,tag TEXT,ordinal INTEGER);
CREATE TABLE labels(label_id TEXT PRIMARY KEY,account_id TEXT,domain TEXT,identity_id TEXT,label TEXT,ordinal INTEGER,source_path TEXT);
"""


def make_fixture(root, count=3):
    root = Path(root)
    (root / "data" / "csv").mkdir(parents=True)
    (root / "data" / "jsonl").mkdir(parents=True)
    (root / "阅读").mkdir()
    (root / "阅读" / "记录.html").write_text("<!doctype html><p>合成原记录</p>", encoding="utf-8")
    (root / "index.html").write_text("<!doctype html><p>合成归档</p>", encoding="utf-8")
    (root / "data" / "schema.json").write_text("{}", encoding="utf-8")
    (root / "data" / "dataset.json").write_text("{}", encoding="utf-8")
    (root / "data" / "csv" / "records.csv").write_text('"record_id"\r\n', encoding="utf-8")
    (root / "data" / "jsonl" / "records.jsonl").write_text("{}\n", encoding="utf-8")
    with closing(sqlite3.connect(root / "data" / "archive.sqlite")) as connection, connection:
        connection.executescript(SCHEMA)
        connection.execute("INSERT INTO identities(identity_id,display_name,nickname,kind) VALUES(?,?,?,?)", ("0007", "林然 <合成>", "林然", "person"))
        connection.execute("INSERT INTO identities(identity_id,display_name,kind) VALUES(?,?,?)", ("group-1", "项目讨论组", "group"))
        connection.execute("INSERT INTO conversations(container_id,title,kind,record_count,first_timestamp_epoch,last_timestamp_epoch,view_path) VALUES(?,?,?,?,?,?,?)",
                           ("conversation-1", "本地合成会话", "single", count, 1767196800, 1767283200, "阅读/记录.html"))
        for index in range(count):
            connection.execute("""INSERT INTO records(record_id,account_id,domain,container_id,sender_id,source_id,
                sort_seq,kind,timestamp_epoch,datetime_utc,local_day,local_month,title,content,source_path,view_path)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (f"{index:020}", "synthetic-account", "chat" if index % 2 == 0 else "moments", "conversation-1", "0007", str(index),
                 f"{index:020}", "text", 1767196800 + index * 60, "2025-12-31T16:00:00Z", "2026-01-01", "2026-01",
                 "合成标题", "正文第一行\n第二行 <script>globalThis.untrusted=1</script>" if index == 0 else f"合成正文 {index}",
                 "missing.json", "阅读/记录.html#记录-" + str(index)))
        connection.execute("INSERT INTO media(media_id,domain,container_id,kind,status,filename,bytes,local_path) VALUES(?,?,?,?,?,?,?,?)",
                           ("media-1", "media", "conversation-1", "image", "missing", "未缓存图片.jpg", 1024, "missing.jpg"))
        connection.execute("INSERT INTO group_members(membership_id,group_id,member_id,role) VALUES(?,?,?,?)", ("m-1", "group-1", "0007", "member"))
        connection.execute("INSERT INTO labels(label_id,identity_id,label) VALUES(?,?,?)", ("label-1", "0007", "合成标签"))
        if count:
            connection.execute("INSERT INTO interactions(interaction_id,record_id,kind,actor_id,content) VALUES(?,?,?,?,?)",
                               ("comment-1", f"{0:020}", "comment", "0007", "合成评论"))
            connection.execute("INSERT INTO favorite_tags(tag_id,record_id,tag) VALUES(?,?,?)", ("tag-1", f"{0:020}", "资料"))
    return {"schema_version": 1, "title": "合成数据集", "demo": True, "counts": {"records": 999999},
            "source_warnings": [{"code": "synthetic", "message": "合成来源提示"}],
            "coverage": {"basis": "archived_product", "scope": "cumulative", "note": "仅统计已保存的合成内容。"},
            "generated_at": "2026-11-05T10:00:00Z"}


def read_payload(document):
    metadata = json.loads(re.search(r"<script id='analysis-meta' type='application/json'>(.*?)</script>", document, re.S).group(1))
    chunks = [json.loads(value) for value in re.findall(r"<script class='analysis-data' type='application/json'>(.*?)</script>", document, re.S)]
    tables = {table["id"]: {**table, "rows": []} for table in metadata["tables"]}
    for chunk in chunks:
        tables[chunk["table"]]["rows"].extend(chunk["rows"])
    return tables, chunks


class AnalysisViewTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="analysis-view-合成-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def test_sqlite_is_the_count_source_and_is_not_modified(self):
        dataset = make_fixture(self.root)
        database = self.root / "data" / "archive.sqlite"
        before = hashlib.sha256(database.read_bytes()).hexdigest()
        result = view.build_analysis_page(self.root, dataset)
        self.assertEqual(result["counts"]["records"], 3)
        self.assertEqual(result["counts"]["identities"], 2)
        self.assertEqual(result["analysis_path"], str(self.root / "analysis.html"))
        self.assertEqual(hashlib.sha256(database.read_bytes()).hexdigest(), before)
        document = Path(result["analysis_path"]).read_text(encoding="utf-8")
        self.assertNotIn("999999", document)
        tables, _ = read_payload(document)
        records = tables["records"]
        names = records["columns"]
        self.assertEqual({row[names.index("sender_name")] for row in records["rows"]}, {"林然 <合成>"})
        self.assertEqual(records["rows"][-1][names.index("record_id")], "00000000000000000000")
        self.assertEqual(records["rows"][-1][names.index("datetime_local")], "2026-01-01 00:00:00")
        self.assertEqual(tables["group_members"]["rows"][0][tables["group_members"]["columns"].index("member_name")], "林然 <合成>")

    def test_staged_data_builds_staged_page_with_live_downloads_and_root_originals(self):
        dataset = make_fixture(self.root)
        stage = self.root / (".analysis-prepare-" + "b" * 32)
        (self.root / "data").rename(stage)
        live_page = self.root / "analysis.html"
        live_page.write_text("previous valid page", encoding="utf-8")
        output = self.root / (".analysis-view-prepare-" + "c" * 32 + ".html")
        before = hashlib.sha256((stage / "archive.sqlite").read_bytes()).hexdigest()
        result = view.build_analysis_page(self.root, dataset, data_directory=stage, output_path=output)
        self.assertEqual(result["analysis_path"], str(output))
        self.assertEqual(result["counts"]["records"], 3)
        self.assertFalse((self.root / "data").exists())
        self.assertEqual(live_page.read_text("utf-8"), "previous valid page")
        self.assertEqual(hashlib.sha256((stage / "archive.sqlite").read_bytes()).hexdigest(), before)
        document = output.read_text("utf-8")
        for path in ("archive.sqlite", "dataset.json", "schema.json", "csv/records.csv", "jsonl/records.jsonl"):
            self.assertIn("href='data/" + path + "' download", document)
        self.assertNotIn(stage.name, document)
        tables, _ = read_payload(document)
        self.assertTrue(all(row[-1].startswith("%E9%98%85%E8%AF%BB/") for row in tables["records"]["rows"]))
        self.assertIn("href='index.html'", document)

    def test_unsafe_staging_and_output_paths_are_rejected_before_writing(self):
        dataset = make_fixture(self.root)
        for data in (Path("data"), self.root.parent, self.root, self.root / ".." / self.root.name / "data"):
            with self.subTest(data=data), self.assertRaises(ValueError):
                view.build_analysis_page(self.root, dataset, data_directory=data)
        for output in (Path("analysis.html"), self.root.parent / "outside.html", self.root,
                       self.root / "data" / "archive.sqlite", self.root / "data" / "nested.html",
                       self.root / ".." / self.root.name / "analysis.html", self.root / "unsafe.html:stream"):
            with self.subTest(output=output), self.assertRaises(ValueError):
                view.build_analysis_page(self.root, dataset, output_path=output)
        self.assertFalse((self.root / "analysis.html").exists())
        self.assertFalse(list(self.root.glob(".analysis-*.tmp")))

    def test_symlink_staging_and_output_paths_are_rejected(self):
        dataset = make_fixture(self.root)
        stage_link = self.root / "stage-link"
        try:
            stage_link.symlink_to(self.root / "data", target_is_directory=True)
        except OSError as exc:
            self.skipTest("Host cannot create test symlinks: " + str(exc))
        output_target = self.root / "keep.html"
        output_target.write_text("keep original", encoding="utf-8")
        output_link = self.root / "redirect.html"
        output_link.symlink_to(output_target)
        with self.assertRaises(ValueError):
            view.build_analysis_page(self.root, dataset, data_directory=stage_link)
        with self.assertRaises(ValueError):
            view.build_analysis_page(self.root, dataset, output_path=output_link)
        self.assertEqual(output_target.read_text("utf-8"), "keep original")

    def test_untrusted_text_is_inert_and_original_links_are_local_checked(self):
        dataset = make_fixture(self.root)
        dataset["title"] = "</h2><script>badTitle()</script>"
        dataset["source_warnings"] = [{"message": "</script><img src=https://evil.invalid/x onerror=bad()>"}]
        with closing(sqlite3.connect(self.root / "data" / "archive.sqlite")) as connection, connection:
            connection.execute("UPDATE records SET view_path=?,source_path=? WHERE record_id=?", ("javascript:bad()", "https://evil.invalid/private", "00000000000000000001"))
            connection.execute("UPDATE records SET view_path=?,source_path=? WHERE record_id=?", ("../outside.html", "missing.json", "00000000000000000002"))
        document = Path(view.build_analysis_page(self.root, dataset)["analysis_path"]).read_text(encoding="utf-8")
        self.assertNotIn("<script>badTitle()", document)
        self.assertIn("&lt;script&gt;badTitle()", document)
        self.assertNotIn("<img src=https://evil.invalid", document)
        self.assertIn("\\u003cscript\\u003e", document)
        tables, _ = read_payload(document)
        record_table = tables["records"]
        original = next(row for row in record_table["rows"] if row[record_table["columns"].index("record_id")] == "00000000000000000000")
        self.assertTrue(original[-1].startswith("%E9%98%85%E8%AF%BB/%E8%AE%B0%E5%BD%95.html#"))
        self.assertTrue(all(not row[-1] for row in record_table["rows"] if row is not original))
        self.assertNotRegex(document.replace(favicon_link(), ""), r"<(?:script|link|img|iframe)\b[^>]*(?:src|href)=")
        self.assertNotIn("@import", document)
        self.assertNotIn("fetch(", document)
        self.assertNotIn("innerHTML", view.ANALYSIS_UI_JS)

    def test_downloads_and_non_record_tables_are_available(self):
        dataset = make_fixture(self.root, count=0)
        document = Path(view.build_analysis_page(self.root, dataset)["analysis_path"]).read_text(encoding="utf-8")
        tables, _ = read_payload(document)
        self.assertEqual(tables["records"]["count"], 0)
        self.assertEqual(tables["identities"]["count"], 2)
        self.assertEqual(tables["media"]["count"], 1)
        self.assertEqual(tables["labels"]["count"], 1)
        for path in ("data/archive.sqlite", "data/schema.json", "data/dataset.json", "data/csv/records.csv", "data/jsonl/records.jsonl"):
            self.assertIn("href='" + path + "' download", document)
        self.assertNotIn("href='data/csv/media.csv'", document)
        self.assertIn("tables.find(t=>t.count>0)", view.ANALYSIS_UI_JS)

    def test_payload_is_chunked_and_html_does_not_embed_all_table_rows(self):
        dataset = make_fixture(self.root, count=2001)
        document = Path(view.build_analysis_page(self.root, dataset)["analysis_path"]).read_text(encoding="utf-8")
        tables, chunks = read_payload(document)
        self.assertEqual([len(chunk["rows"]) for chunk in chunks if chunk["table"] == "records"], [1000, 1000, 1])
        self.assertEqual(len(tables["records"]["rows"]), 2001)
        self.assertIn("<tbody id='table-body'></tbody>", document)
        self.assertEqual(document.count("<tr>"), 0)

    def test_default_columns_are_readable_but_full_fields_remain_available(self):
        dataset = make_fixture(self.root)
        document = Path(view.build_analysis_page(self.root, dataset)["analysis_path"]).read_text("utf-8")
        tables, _ = read_payload(document)
        for name, table in tables.items():
            with self.subTest(table=name):
                self.assertFalse(any(table["columns"][index].endswith("_id") for index in table["visible"]))
                self.assertIn("account_id", table["columns"])
        self.assertNotIn("title", [tables["records"]["columns"][index] for index in tables["records"]["visible"]])
        self.assertIn("title", tables["records"]["columns"])
        self.assertIn("group_id", tables["group_members"]["columns"])
        self.assertIn("member_id", tables["group_members"]["columns"])
        self.assertIn("record_id", tables["favorite_tags"]["columns"])
        self.assertIn("tag_id", tables["favorite_tags"]["columns"])
        self.assertEqual(tables["conversations"]["columns"][tables["conversations"]["time"]], "last_datetime_local")
        self.assertEqual(tables["conversations"]["time_label"], "最近记录时间")
        self.assertEqual(tables["interactions"]["sender_label_text"], "互动者")
        self.assertEqual(tables["group_members"]["sender_label_text"], "成员")

    def test_results_precede_closed_statistics_and_secondary_downloads(self):
        dataset = make_fixture(self.root)
        document = Path(view.build_analysis_page(self.root, dataset)["analysis_path"]).read_text("utf-8")
        self.assertLess(document.index("id='results'"), document.index("id='statistics'"))
        self.assertLess(document.index("id='statistics'"), document.index("id='downloads'"))
        for name in ("advanced-filters", "statistics", "downloads"):
            start_tag = re.search(r"<details\b[^>]*\bid='" + name + r"'[^>]*>", document).group(0)
            self.assertNotRegex(start_tag, r"\bopen\b")
        self.assertIn("归档总计", document)
        self.assertIn("id='advanced-count'", document)
        self.assertIn("id='active-filters'", document)
        self.assertIn("id='empty-reset'", document)

    def test_cancel_before_and_during_write_preserves_the_existing_page(self):
        dataset = make_fixture(self.root)
        output = self.root / "analysis.html"
        output.write_text("previous valid analysis", encoding="utf-8")
        cancelled = threading.Event()
        cancelled.set()
        with self.assertRaises(view.ExportCancelled):
            view.build_analysis_page(self.root, dataset, cancel=cancelled)
        with self.assertRaises(view.ExportCancelled):
            view.build_analysis_page(self.root, dataset, cancel=lambda: any(self.root.glob(".analysis-*.tmp")))
        self.assertEqual(output.read_text(encoding="utf-8"), "previous valid analysis")
        self.assertFalse(list(self.root.glob(".analysis-*.tmp")))

    def test_cancel_staged_page_preserves_live_page_and_staged_data(self):
        dataset = make_fixture(self.root)
        stage = self.root / (".analysis-prepare-" + "d" * 32)
        (self.root / "data").rename(stage)
        live_page = self.root / "analysis.html"
        live_page.write_text("previous valid analysis", encoding="utf-8")
        output = self.root / (".analysis-view-prepare-" + "e" * 32 + ".html")
        with self.assertRaises(view.ExportCancelled):
            view.build_analysis_page(self.root, dataset, data_directory=stage, output_path=output,
                                     cancel=lambda: any(self.root.glob(".analysis-*.tmp")))
        self.assertEqual(live_page.read_text("utf-8"), "previous valid analysis")
        self.assertTrue((stage / "archive.sqlite").is_file())
        self.assertFalse(output.exists())
        self.assertFalse(list(self.root.glob(".analysis-*.tmp")))

    def test_only_known_materialized_tables_are_queried(self):
        (self.root / "data").mkdir()
        with closing(sqlite3.connect(self.root / "data" / "archive.sqlite")) as connection, connection:
            connection.execute("CREATE TABLE unrelated(value TEXT)")
            connection.execute("CREATE VIEW records AS SELECT value FROM unrelated")
        with self.assertRaisesRegex(ValueError, "没有可分析的数据表"):
            view.build_analysis_page(self.root, {})
        self.assertFalse((self.root / "analysis.html").exists())


class AnalysisBrowserCoreTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        bundled = ROOT / "resources" / "node.exe"
        cls.node = str(bundled) if bundled.is_file() else shutil.which("node")
        if not cls.node:
            raise unittest.SkipTest("Node is needed to execute the offline browser core")

    def run_core(self, expression):
        command = view.ANALYSIS_CORE_JS + "\nconsole.log(JSON.stringify(" + expression + "));"
        result = subprocess.run([self.node, "-"], input=command, encoding="utf-8", capture_output=True, check=True,
                                timeout=15, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return json.loads(result.stdout)

    def test_combined_filters_use_local_dates_and_unknown_times_sort_last(self):
        table = {"columns": ["record_id", "domain", "kind", "datetime_utc", "local_day", "local_month", "content", "sort_seq"],
                 "domain": 1, "type": 2, "time": 3, "day": 4, "month": 5, "sequence": 7,
                 "rows": [["0001", "chat", "text", "2025-12-31T16:30:00Z", "2026-01-01", "2026-01", "计划\n第二行", "001"],
                          ["0002", "moments", "image", "2026-01-02T00:00:00Z", "2026-01-02", "2026-01", "计划配图", "002"],
                          ["0003", "chat", "text", "", "", "", "计划没有时间", "003"]]}
        encoded = view._json(table)
        filters = {"query": "第二行", "domain": "chat", "type": "text", "month": "2026-01", "start": "2026-01-01", "end": "2026-01-01", "order": "newest"}
        self.assertEqual(self.run_core(f"AnalysisCore.filterRows({encoded},{view._json(filters)}).map(r=>r[0])"), ["0001"])
        self.assertEqual(self.run_core(f"AnalysisCore.filterRows({encoded},{{order:'oldest'}}).map(r=>r[0])"), ["0001", "0002", "0003"])
        self.assertEqual(self.run_core(f"AnalysisCore.filterRows({encoded},{{order:'newest'}}).map(r=>r[0])"), ["0002", "0001", "0003"])
        self.assertEqual(self.run_core(f"AnalysisCore.filterRows({encoded},{{start:'2026-02-01',end:'2026-01-01'}})"), [])

    def test_filtered_csv_keeps_all_pages_quotes_newlines_and_protects_formulas(self):
        table = {"columns": ["record_id", "content"], "rows": [[f"{n:020}", '正文,含"引号"\n第二行'] for n in range(205)],
                 "domain": -1, "type": -1, "time": -1, "day": -1, "month": -1, "sequence": -1}
        table["rows"][0][1] = "=1+2"
        table["rows"][1][1] = " \t@SUM(1,2)"
        table["rows"][2][1] = "\n=HYPERLINK(\"https://example.invalid\")"
        encoded = view._json(table)
        result = self.run_core(f"AnalysisCore.csvText({encoded},AnalysisCore.filterRows({encoded},{{}}))")
        self.assertTrue(result.startswith("\ufeff"))
        rows = list(csv.reader(io.StringIO(result.lstrip("\ufeff"))))
        self.assertEqual(len(rows), 206)
        self.assertEqual(rows[1], ["'00000000000000000000", "'=1+2"])
        self.assertEqual(rows[2][1], "' \t@SUM(1,2)")
        self.assertTrue(rows[3][1].startswith("'\n="))
        self.assertEqual(rows[-1][1], '正文,含"引号"\n第二行')

    def test_browser_csv_matches_full_export_text_and_numeric_protection(self):
        columns = ["record_id", "account_id", "sort_seq", "content", "ordinal"]
        values = [None, "", "0007", "123456789012345", "1234567890123456", "１２３４５６７８９０１２３４５６",
                  "٠٠٧", "12.3", "123\n", "1234567890123456\r\n", "１２３\u2028", "ordinary",
                  "正文,含\"引号\"\r\n第二行", "=SUM(1,2)", "+42", "-42", "@name",
                  " \x00\ufeff=1", "\tplain", "\rplain", "\nplain", "'already text", 7, -42, 1.25]
        rows = [[item] * len(columns) for item in values]
        table = {"columns": columns}
        result = self.run_core(f"AnalysisCore.csvText({view._json(table)},{view._json(rows)})")
        self.assertTrue(result.startswith("\ufeff"))
        self.assertTrue(result.endswith("\r\n"))
        parsed = list(csv.reader(io.StringIO(result.removeprefix("\ufeff"), newline="")))
        self.assertEqual(parsed[0], columns)
        expected = [[str(_csv_cell(item, column, "INTEGER" if isinstance(item, (int, float)) else "TEXT"))
                     for column in columns] for item in values]
        self.assertEqual(parsed[1:], expected)

    def test_same_second_order_preserves_decimal_sequence_precision(self):
        table = {"columns": ["datetime", "sort_seq"], "domain": -1, "type": -1, "time": 0,
                 "day": -1, "month": -1, "sequence": 1,
                 "rows": [["2026-01-01 08:00:00", seq] for seq in ("9", "9007199254740993", "10", "9007199254740992")]}
        encoded = view._json(table)
        self.assertEqual(self.run_core(f"AnalysisCore.filterRows({encoded},{{order:'oldest'}}).map(r=>r[1])"),
                         ["9", "10", "9007199254740992", "9007199254740993"])

    def test_enum_labels_are_readable_while_search_and_csv_keep_raw_values(self):
        pairs = [("kind", "album", "相册"), ("kind", "collection", "收藏集"), ("kind", "user", "用户"),
                 ("kind", "images", "图片"), ("kind", "videos", "视频"), ("kind", "files", "文件"),
                 ("status", "exported", "已保存"), ("status", "placeholder", "占位"),
                 ("role", "owner", "群主"), ("kind", "new-unknown-kind", "new-unknown-kind")]
        result = self.run_core(f"{view._json(pairs)}.map(([column,value])=>AnalysisCore.displayValue(column,value))")
        self.assertEqual(result, [label for _, _, label in pairs])
        table = {"columns": ["kind", "status"], "rows": [["videos", "placeholder"], ["images", "exported"]],
                 "domain": -1, "type": 0, "time": -1, "day": -1, "month": -1, "sequence": -1}
        encoded = view._json(table)
        raw = self.run_core(f"AnalysisCore.csvText({encoded},AnalysisCore.filterRows({encoded},{{type:'videos'}}))")
        self.assertEqual(list(csv.reader(io.StringIO(raw.removeprefix("\ufeff")))), [["kind", "status"], ["videos", "placeholder"]])

    def test_month_and_actor_charts_count_rows_without_inference(self):
        expression = "AnalysisCore.aggregate([['甲','2026-01'],['乙','2026-02'],['甲','2026-02'],['','']],0,{limit:8})"
        self.assertEqual(self.run_core(expression), [["甲", 2], ["乙", 1]])
        self.assertEqual(self.run_core("AnalysisCore.aggregate([['2026-03'],['2026-01'],['2026-03']],0,{chronological:true})"), [["2026-01", 1], ["2026-03", 2]])

    def test_complete_inline_script_has_valid_javascript_syntax(self):
        subprocess.run([self.node, "--check", "-"], input=view.ANALYSIS_CORE_JS + view.ANALYSIS_UI_JS,
                       encoding="utf-8", capture_output=True, check=True, timeout=15,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


if __name__ == "__main__":
    unittest.main()
