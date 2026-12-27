"""MyGO adapter regression tests: real extractors, synthetic SQLite, no WeChat."""
from __future__ import annotations

from contextlib import ExitStack, closing
import hashlib
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from unittest import mock
from urllib.parse import unquote, urlsplit
import uuid

APP_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP_DIR))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import desktop_backend as desktop
import analysis_export
import engine
from test_chat_export import make_shard
from test_contact_export import make_contact_db, make_head_db, png_bytes
from test_engine import profile_database, synthetic_content

# 保留最小内联合成夹具，仅用于验证已退役历史域被后端安全拒绝
TEXT_XML = "<favitem type='1'><desc>合成收藏笔记</desc></favitem>"


def jpeg_bytes():
    return b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"


def make_fav_db(path, items):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE fav_db_item(local_id INTEGER, fav_id TEXT, type INTEGER, update_time INTEGER, xml TEXT, from_user TEXT)")
        conn.executemany("INSERT INTO fav_db_item VALUES(?,?,?,?,?,?)", items)
        conn.commit()


def make_hardlink_db(path, images):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE image_hardlink_info_v4(md5 TEXT, file_name TEXT, file_size INTEGER, modify_time INTEGER, dir1 INTEGER, dir2 INTEGER)")
        conn.executemany("INSERT INTO image_hardlink_info_v4 VALUES(?,?,?,?,?,?)", images)
        conn.commit()


def make_account(root, domains=("moments", "chat")):
    root = Path(root)
    storage = root / "db_storage"
    storage.mkdir(parents=True)
    if "chat" in domains:
        (storage / "message").mkdir()
        make_shard(storage / "message" / "message_0.db", ["peer_a", "peer_b", "me"], {
            "peer_a": [(11, 1, 1, "peer_a", 1613720921, "合成消息甲", 0),
                       (12, 1, 2, "me", 1613720950, "合成回复", 0)],
            "peer_b": [(21, 1, 1, "peer_b", 1613900000, "合成消息乙", 0)],
        })
    if "chat" in domains or "contacts" in domains:
        (storage / "contact").mkdir()
        make_contact_db(storage / "contact" / "contact.db", people=[
            (1, "peer_a", "", "备注甲", "昵称甲", 0, 0, None),
            (2, "peer_b", "", "", "昵称乙", 0, 0, None),
            (3, "123@chatroom", "", "", "合成群", 0, 1, None),
        ], rooms=[(10, "123@chatroom", "peer_a")], memberships=[(10, 1), (10, 2)])
        (storage / "head_image").mkdir()
        make_head_db(storage / "head_image" / "head_image.db",
                     [("peer_a", png_bytes()), ("selected_account", png_bytes("green"))])
    if "moments" in domains:
        (storage / "sns").mkdir()
        path = storage / "sns" / "sns.db"
        profile_database(path, media_count=0)
        # The shared fixture also contains an unrelated album with a CDN URL.
        # Remove it so ALL/full scopes exercise no media download at all.
        with closing(sqlite3.connect(path)) as connection:
            connection.execute("DELETE FROM SnsTimeLine WHERE user_name='unselected_account'")
            connection.commit()
    if "favorites" in domains:
        make_fav_db(storage / "favorite" / "favorite.db", [(1, "10001", 1, 200, TEXT_XML, "peer_a")])
    if "media" in domains:
        directory = root / "msg" / "attach" / ("a" * 32) / "2024-09" / "Img"
        directory.mkdir(parents=True)
        image = jpeg_bytes()
        (directory / "plain.dat").write_bytes(image)
        make_hardlink_db(storage / "hardlink" / "hardlink.db", [
            (hashlib.md5(image).hexdigest(), "plain.dat", len(image), 1727000000, 150, 7),
            (hashlib.md5(b"missing").hexdigest(), "missing.dat", 20, 1727000001, 150, 7),
        ])
    return root


def file_contents(directory):
    return {str(path.relative_to(directory)): path.read_bytes()
            for path in directory.rglob("*") if path.is_file()}


def dataset_rows(product, table):
    database = (Path(product) / "data" / "archive.sqlite").resolve()
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        return [dict(row) for row in connection.execute(f'SELECT * FROM "{table}"')]


def analysis_tables(product):
    """Read the actual offline page payload, independently of its renderer."""
    class Scripts(HTMLParser):
        def __init__(self):
            super().__init__()
            self.kind, self.buffer, self.metadata, self.parts = None, [], None, []

        def handle_starttag(self, tag, attributes):
            if tag != "script":
                return
            attributes = dict(attributes)
            self.kind = "meta" if attributes.get("id") == "analysis-meta" else (
                "part" if "analysis-data" in attributes.get("class", "").split() else None)
            self.buffer = []

        def handle_data(self, data):
            if self.kind:
                self.buffer.append(data)

        def handle_endtag(self, tag):
            if tag == "script" and self.kind:
                value = json.loads("".join(self.buffer))
                if self.kind == "meta":
                    self.metadata = value
                else:
                    self.parts.append(value)
                self.kind = None

    parser = Scripts()
    parser.feed((Path(product) / "analysis.html").read_text(encoding="utf-8"))
    parser.close()
    if not isinstance(parser.metadata, dict):
        raise AssertionError("offline analysis page has no data metadata")
    tables = {table["id"]: {**table, "rows": []} for table in parser.metadata["tables"]}
    for part in parser.parts:
        tables[part["table"]]["rows"].extend(part["rows"])
    return tables


class DesktopBackendTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="mygo-backend-中文-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.detect = self.stack.enter_context(mock.patch.object(
            engine.MomentsEngine, "detect_weixin", side_effect=lambda pid=None: {
                "pid": pid or 7613, "version": "synthetic", "hook_supported": False,
            }))
        self.stack.enter_context(mock.patch.object(engine.MomentsEngine, "discover_accounts", return_value=[]))
        self.stack.enter_context(mock.patch("decrypt_service._default_cache_root", return_value=self.root / "cache"))
        self.key_scan = self.stack.enter_context(mock.patch("sns_snapshot.find_sns_key", side_effect=AssertionError("no live key scan")))
        self.network = self.stack.enter_context(mock.patch("batch_sns_export.urlopen", side_effect=AssertionError("no network")))
        self.events = []
        self.backend = self.new_backend(event_sink=self.events.append)

    def new_backend(self, **kwargs):
        backend = desktop.DesktopBackend(data_dir=self.root / ("state-" + uuid.uuid4().hex), **kwargs)
        self.addCleanup(backend.shutdown)
        return backend

    def wait_job(self, job, backend=None):
        backend = backend or self.backend
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            current = backend.get_job({"job_id": job["id"]})
            if current["state"] in desktop.FINAL_STATES:
                return current
            backend._thread.join(timeout=0.05)
        self.fail("synthetic job did not finish: " + repr(current))

    def connect(self, account, backend=None):
        backend = backend or self.backend
        identifier = backend._register_account(account)["id"]
        job = self.wait_job(backend.connect({"account_id": identifier, "pid": 7613}), backend)
        self.assertEqual(job["state"], "succeeded", job)
        return identifier

    def read(self, domain, backend=None):
        backend = backend or self.backend
        job = self.wait_job(backend.start_job({"action": "read", "domain": domain}), backend)
        self.assertEqual(job["state"], "succeeded", job)
        return backend.list_items({"domain": domain})["items"]

    def export(self, domain="chat", **params):
        if domain == "moments" and "scope" not in params:
            params["scope"] = "all"
        return self.wait_job(self.backend.start_job({"domain": domain, "output": str(self.root / "exports"), **params}))

    def assert_summary_counts(self, result, expected):
        metrics = result["summary_metrics"]
        actual = {(row["domain"], row["key"]): (row["value"], row["basis"]) for row in metrics}
        wanted = {(domain, key): (value, "archive_total" if domain == "chat" else "current_export")
                  for domain, counts in expected.items() for key, value in counts.items()}
        self.assertEqual(len(metrics), len(actual), "summary metrics must not repeat or combine unlike units")
        self.assertEqual(actual, wanted)
        for row in metrics:
            self.assertEqual(set(row), {"domain", "key", "value", "basis"})
            self.assertIs(type(row["value"]), int)
            self.assertGreaterEqual(row["value"], 0)

    def assert_analysis_product(self, product, account_id, domain, *, demo=False):
        product = Path(product)
        dataset = analysis_export.check_dataset(product, account_id=account_id, domain=domain, demo=demo)
        self.assertEqual(set(dataset["counts"]), set(analysis_export.TABLES))
        tables = analysis_tables(product)
        self.assertEqual(set(tables), set(analysis_export.TABLES))
        for table, count in dataset["counts"].items():
            self.assertEqual(tables[table]["count"], count, table)
            self.assertEqual(len(tables[table]["rows"]), count, table)
            columns = tables[table]["columns"]
            candidates = [columns.index(column) for column in ("view_path", "source_path", "local_path") if column in columns]
            for row in tables[table]["rows"]:
                if any(row[index] for index in candidates):
                    self.assertTrue(row[-1], f"{table}: source links were lost while rendering the staged page")
                    parsed = urlsplit(row[-1])
                    self.assertFalse(parsed.scheme)
                    target = (product / unquote(parsed.path)).resolve()
                    self.assertTrue(target.is_relative_to(product), row[-1])
                    self.assertTrue(target.is_file(), row[-1])
        index = (product / "index.html").read_text(encoding="utf-8")
        self.assertIn('href="analysis.html"', index)
        self.assertIn('href="data/archive.sqlite"', index)
        return dataset

    def assert_moments_without_analysis(self, product):
        product = Path(product)
        self.assertTrue((product / "index.html").is_file())
        self.assertFalse((product / "analysis.html").exists())
        self.assertFalse((product / "data").exists())
        self.assertNotIn("data-analysis-entry", (product / "index.html").read_text("utf-8"))

    def analysis_versions(self):
        """Make two real, differently populated datasets for publication faults."""
        account = make_account(self.root / "account", ("chat",))
        account_id = self.connect(account)
        old_job = self.export()
        self.assertEqual(old_job["state"], "succeeded", old_job)
        old = Path(old_job["result"]["output"])
        make_shard(account / "db_storage/message/message_1.db", ["peer_a"],
                   {"peer_a": [(13, 1, 3, "peer_a", 1613721000, "下一版本合成消息", 0)]})
        new_job = self.export(output=str(self.root / "newer-exports"))
        self.assertEqual(new_job["state"], "succeeded", new_job)
        new = Path(new_job["result"]["output"])
        self.assertEqual(len(dataset_rows(old, "records")), 3)
        self.assertEqual(len(dataset_rows(new, "records")), 4)
        binding = self.backend._binding
        plan = desktop.JobPlan(account_id=account_id, account_path=str(account), pid=binding.pid,
                               generation=binding.generation, action="export", domain="chat")
        return plan, old, new

    def interrupted_analysis(self, plan, old, new, *, transfers=4, state="preparing"):
        """Represent a stopped publisher at one of the four rename boundaries."""
        root = self.root / ("interrupted-" + uuid.uuid4().hex)
        shutil.copytree(old, root)
        data_token, view_token = uuid.uuid4().hex, uuid.uuid4().hex
        names = {
            "data_stage": ".analysis-prepare-" + data_token,
            "data_backup": ".analysis-previous-" + view_token,
            "view_stage": ".analysis-view-prepare-" + view_token + ".html",
            "view_backup": ".analysis-view-previous-" + view_token + ".html",
        }
        paths = {key: root / name for key, name in names.items()}
        shutil.copytree(new / "data", paths["data_stage"])
        shutil.copyfile(new / "analysis.html", paths["view_stage"])
        value = {"version": 1, "account_id": plan.account_id, "domain": plan.domain,
                 "demo": False, "token": view_token, **names,
                 "had_data": True, "had_view": True, "state": state}
        journal = root / ".analysis-publish.json"
        desktop._atomic_json(journal, value)
        desktop._atomic_json(root / ".analysis-write.lock", {
            "pid": 4321, "account_id": plan.account_id, "domain": plan.domain, "token": data_token})
        operations = ((root / "data", paths["data_backup"]),
                      (root / "analysis.html", paths["view_backup"]),
                      (paths["data_stage"], root / "data"),
                      (paths["view_stage"], root / "analysis.html"))
        for source, destination in operations[:transfers]:
            source.rename(destination)
        return root, paths, journal

    def test_legacy_capabilities_are_filtered_and_full_only_reads_and_exports_active_sources(self):
        from decrypt_service import DecryptService
        account = make_account(self.root / "legacy-source", ("moments", "chat", "contacts", "favorites", "media"))
        self.assertEqual(self.backend._available_domains(account), ["moments", "chat"])
        opened, original_open = [], DecryptService.open

        def open_supported(service, source, **kwargs):
            opened.append(Path(source).name)
            self.assertNotIn(Path(source).name, {"favorite.db", "hardlink.db"})
            return original_open(service, source, **kwargs)

        with mock.patch.object(DecryptService, "open", new=open_supported):
            account_id = self.connect(account)
            self.backend._accounts[account_id]["domains"] = ["contacts", "moments", "favorites", "chat", "media"]
            self.backend._items["contacts"] = [{"id": "old-contact"}]
            legacy = {"output": str(self.root / "existing-old-archive"), "counts": "历史内容"}
            self.backend.settings["last_exports"] = {str(account) + "|" + domain: dict(legacy)
                                                      for domain in desktop.DOMAIN_TITLES}
            for domain in ("contacts", "favorites", "media"):
                self.backend.settings["last_exports"][str(account) + "|" + domain] = dict(legacy)
            self.assertEqual([row["id"] for row in self.backend.describe()["domains"]], ["moments", "chat", "full"])
            status = self.backend.status()
            self.assertEqual(status["account"]["domains"], ["moments", "chat"])
            self.assertEqual(status["account"]["counts"], {"domains": 2})
            self.assertNotIn("contacts", status["loaded_domains"])
            self.assertEqual(set(status["last_exports"]), {"moments", "chat", "full"})
            self.assertEqual({row["id"] for row in self.read("full")}, {"moments", "chat"})
            chats = self.backend.list_items({"domain": "chat"})["items"]
            self.assertEqual({row["title"] for row in chats}, {"备注甲", "昵称乙"})
            full = self.export("full")
        self.assertEqual(full["state"], "succeeded", full)
        self.assertEqual([row["domain"] for row in full["result"]["domain_results"]], ["moments", "chat"])
        root = Path(full["result"]["output"])
        dataset = self.assert_analysis_product(root, account_id, "full")
        self.assertEqual(set(dataset["covered_domains"]), {"chat"})
        self.assertEqual(dataset["counts"]["records"], 3)
        identities = dataset_rows(root, "identities")
        self.assertTrue(any(row["domain"] == "chat" and row["display_name"] == "备注甲" for row in identities))
        self.assertIn("contact.db", opened)
        for name in ("联系人", "收藏", "媒体库"):
            self.assertFalse((root / name).exists())
        for domain in ("contacts", "favorites", "media"):
            self.assertEqual(self.backend.settings["last_exports"][str(account) + "|" + domain], legacy)

    def test_removed_domain_rpc_requests_are_rejected_without_jobs_or_settings_changes(self):
        self.connect(make_account(self.root / "account"))
        previous_job = self.backend.get_job()
        previous_settings = json.dumps(self.backend.settings, sort_keys=True)
        for domain in ("contacts", "favorites", "media"):
            for method, action in (("list", "read"), ("start_job", "read"),
                                   ("start_job", "export"), ("open_archive_info", "read")):
                with self.subTest(domain=domain, method=method, action=action):
                    with self.assertRaises(desktop.BackendError) as caught:
                        self.backend.dispatch(method, {"domain": domain, "action": action})
                    self.assertEqual(caught.exception.code, "invalid_domain")
                    self.assertEqual(self.backend.get_job(), previous_job)
                    self.assertEqual(json.dumps(self.backend.settings, sort_keys=True), previous_settings)
            with self.assertRaises(desktop.BackendError) as caught:
                self.backend.start_job({"domain": "full", "scope": "selected", "selected_ids": ["chat", domain]})
            self.assertEqual(caught.exception.code, "stale_selection")
        self.assertFalse((self.root / "exports").exists())

    def test_legacy_only_source_does_not_start_a_decrypt_session(self):
        account = make_account(self.root / "legacy-only", ("contacts", "favorites", "media"))
        found = self.backend._register_account(account)
        self.assertEqual(found["domains"], [])
        with mock.patch.object(self.backend, "_new_service", side_effect=AssertionError("no legacy decryption")) as opened:
            job = self.wait_job(self.backend.connect({"account_id": found["id"], "pid": 7613}))
        self.assertEqual(job["state"], "failed", job)
        self.assertEqual(job["error"]["code"], "source_missing")
        opened.assert_not_called()
        self.assertFalse(self.backend.status()["connected"])

    def test_legacy_products_recover_after_partial_cleanup_and_stay_out_of_active_home(self):
        account_id = self.connect(make_account(self.root / "account", ("chat",)))
        saved = self.export()
        self.assertEqual(saved["state"], "succeeded", saved)
        root = Path(saved["result"]["output"]).parent
        original_remove = desktop.shutil.rmtree
        expected = {}
        for name, (domain, fmt) in desktop.COMPAT_PRODUCT_NAMES.items():
            if domain in desktop.ACTIVE_DOMAINS:
                continue
            with self.subTest(domain=domain, format=fmt):
                product = root / name
                product.mkdir()
                desktop._atomic_json(product / desktop.PRODUCT_FILE,
                    {"account_id": account_id, "domain": domain, "format": fmt, "demo": False, "summary": "历史归档"})
                (product / "keep.txt").write_bytes((domain + ":" + fmt).encode())
                previous = file_contents(product)
                expected[product] = previous
                stage, backup = root / (".prepare-" + uuid.uuid4().hex), root / (".previous-" + uuid.uuid4().hex)
                shutil.copytree(product, stage)
                (stage / "keep.txt").write_bytes(b"unpublished replacement")
                product.rename(backup)
                journal = root / (".publish-" + desktop._identity(name) + ".json")
                desktop._atomic_json(journal, {"account_id": account_id, "destination": name,
                                              "stage": stage.name, "backup": backup.name})

                def fail_cleanup(path, *args, **kwargs):
                    if Path(path) == stage:
                        (stage / desktop.PRODUCT_FILE).unlink()
                        raise PermissionError("synthetic interrupted historical cleanup")
                    return original_remove(path, *args, **kwargs)

                with self.backend._archive_lock(root, account_id):
                    with mock.patch.object(desktop.shutil, "rmtree", side_effect=fail_cleanup):
                        with self.assertRaises(PermissionError):
                            self.backend._recover_products(root, account_id)
                    self.assertEqual(file_contents(product), previous)
                    self.assertEqual(json.loads((stage / desktop.PRODUCT_FILE).read_text("utf-8"))["domain"], domain)
                    self.backend._recover_products(root, account_id)
                self.assertEqual(file_contents(product), previous)
                self.assertFalse(stage.exists())
                self.assertFalse(backup.exists())
                self.assertFalse(journal.exists())
        retried = self.export()
        self.assertEqual(retried["state"], "succeeded", retried)
        home = (root / "index.html").read_text("utf-8")
        for product, previous in expected.items():
            self.assertEqual(file_contents(product), previous)
            self.assertNotIn(product.name + "/index.html", home)
            self.assertNotIn(product.name, home)

    def test_analysis_defaults_persist_and_invalid_parameters_do_not_change_settings(self):
        self.assertIs(self.backend.describe()["settings"]["analysis"], True)
        changed = self.backend.set_settings({"analysis": False})
        self.assertIs(changed["analysis"], False)
        self.assertIs(json.loads(self.backend.settings_path.read_text("utf-8"))["analysis"], False)
        restored = desktop.DesktopBackend(data_dir=self.backend.data_dir)
        self.addCleanup(restored.shutdown)
        self.assertIs(restored.describe()["settings"]["analysis"], False)
        account_id = self.connect(make_account(self.root / "account", ("chat",)))
        before_settings = json.dumps(self.backend.settings, sort_keys=True)
        before_file = self.backend.settings_path.read_bytes()
        before_job = self.backend.get_job()
        for invalid in (None, 0, 1, "false", "true", [], {}):
            for method in ("set_settings", "start_job"):
                with self.subTest(value=invalid, method=method), self.assertRaises(desktop.BackendError) as caught:
                    self.backend.dispatch(method, {"analysis": invalid, "output": str(self.root / "changed"),
                        "account_id": account_id, "domain": "chat"})
                self.assertEqual(caught.exception.code, "invalid_params")
                self.assertEqual(json.dumps(self.backend.settings, sort_keys=True), before_settings)
                self.assertEqual(self.backend.settings_path.read_bytes(), before_file)
                self.assertEqual(self.backend.get_job(), before_job)
        old_state = self.root / "old-settings"
        desktop._atomic_json(old_state / "settings.json", {"output": str(self.root / "old-output"), "watch": False})
        upgraded = desktop.DesktopBackend(data_dir=old_state)
        self.addCleanup(upgraded.shutdown)
        self.assertIs(upgraded.describe()["settings"]["analysis"], True)

    def test_analysis_disabled_default_and_explicit_override_control_real_artifacts(self):
        account_id = self.connect(make_account(self.root / "account", ("chat",)))
        self.backend.set_settings({"analysis": False})
        first = self.export()
        self.assertEqual(first["state"], "succeeded", first)
        self.assertFalse(first["plan"]["analysis"])
        product = Path(first["result"]["output"])
        self.assertFalse((product / "data").exists())
        self.assertFalse((product / "analysis.html").exists())
        self.assertNotIn("data-analysis-entry", (product / "index.html").read_text("utf-8"))
        archive = self.backend.open_archive_info({"job_id": first["id"]})
        self.assertEqual((archive.get("analysis_path", ""), archive.get("data_path", "")), ("", ""))
        enabled = self.export(analysis=True)
        self.assertEqual(enabled["state"], "succeeded", enabled)
        self.assertTrue(self.backend.describe()["settings"]["analysis"])
        self.assertEqual(self.assert_analysis_product(product, account_id, "chat")["counts"]["records"], 3)
        disabled = self.export(analysis=False)
        self.assertEqual(disabled["state"], "succeeded", disabled)
        self.assertFalse((product / "data").exists())
        self.assertFalse((product / "analysis.html").exists())
        page = (product / "index.html").read_text("utf-8")
        self.assertNotIn("data-analysis-entry", page)
        self.assertNotIn('href="analysis.html"', page)
        self.assertNotIn('href="data/', page)
        self.assertTrue((product / "聊天/manifest.json").is_file())
        archive = self.backend.open_archive_info({"job_id": disabled["id"]})
        self.assertEqual((archive.get("analysis_path", ""), archive.get("data_path", "")), ("", ""))

    def test_demo_active_domains_and_full_keep_eight_table_schema_with_optional_empty_tables(self):
        backend = self.new_backend(demo=True)
        output = self.root / "demo-export"
        domains = ("moments", "chat")
        saved_counts, summary_counts = {}, {}
        with mock.patch.object(backend, "_demo_pause", side_effect=desktop._check_cancel):
            self.wait_job(backend.connect({"account_id": "demo-personal"}), backend)
            for domain in domains:
                with self.subTest(domain=domain):
                    job = self.wait_job(backend.start_job({"domain": domain, "scope": "all", "output": str(output)}), backend)
                    self.assertEqual(job["state"], "succeeded", job)
                    if domain == "moments":
                        self.assertEqual(len(job["result"]["groups"]), 5)
                        for group in job["result"]["groups"]:
                            product = Path(group["output"])
                            self.assertTrue(product.name.startswith("朋友圈_"))
                            self.assert_moments_without_analysis(product)
                            payload = json.loads((product / "demo-data.json").read_text("utf-8"))
                            self.assertEqual(len(payload["items"]), 1)
                            self.assertEqual(len(payload["records"]), 2)
                        summary_counts[domain] = {"albums": 5, "posts": 10, "media": 0}
                        self.assert_summary_counts(job["result"], {domain: summary_counts[domain]})
                        continue
                    product = Path(job["result"]["output"])
                    dataset = self.assert_analysis_product(product, "demo-personal", domain, demo=True)
                    saved_counts[domain] = dataset["counts"]
                    payload = json.loads((product / "demo-data.json").read_text("utf-8"))
                    self.assertEqual(dataset["counts"]["records"], len(payload["records"]))
                    self.assertGreater(dataset["counts"]["identities"], 0)
                    if domain == "moments":
                        summary_counts[domain] = {"albums": len(payload["items"]), "posts": len(payload["records"]),
                                                  "media": sum(len(row.get("media") or []) for row in payload["records"])}
                    else:
                        summary_counts[domain] = {"conversations": len(payload["items"]), "messages": len(payload["records"]),
                                                  "decode_errors": 0}
                    self.assert_summary_counts(job["result"], {domain: summary_counts[domain]})
                    self.assertTrue(dataset["demo"])
                    self.assertTrue(all(row["account_id"] == "demo-personal" for row in dataset_rows(product, "records")))
            full = self.wait_job(backend.start_job({"domain": "full", "output": str(output)}), backend)
        self.assertEqual(full["state"], "succeeded", full)
        self.assert_summary_counts(full["result"], summary_counts)
        self.assertEqual(full["result"]["counts"], {"domains": 2})
        root = Path(full["result"]["output"])
        dataset = self.assert_analysis_product(root, "demo-personal", "full", demo=True)
        self.assertEqual(set(dataset["covered_domains"]), {"chat"})
        for item in full["result"]["domain_results"]:
            if item["domain"] in saved_counts:
                self.assertEqual(item["analysis"]["counts"], saved_counts[item["domain"]])
        for table, count in dataset["counts"].items():
            self.assertEqual(count, sum(len(dataset_rows(Path(item["output"]), table)) for item in full["result"]["domain_results"] if item["domain"] == "chat"))
        for table in ("media", "group_members", "favorite_tags", "labels"):
            self.assertEqual(dataset["counts"][table], 0, table)
        self.detect.assert_not_called()
        self.key_scan.assert_not_called()
        self.network.assert_not_called()

    def test_selected_chat_reexports_keep_old_rows_and_original_source_links(self):
        account = make_account(self.root / "account", ("chat",))
        account_id = self.connect(account)
        self.read("chat")
        first_id, second_id = desktop._item_id("chat", "peer_a"), desktop._item_id("chat", "peer_b")
        first = self.export(scope="selected", selected_ids=[first_id])
        self.assertEqual(first["state"], "succeeded", first)
        self.assert_summary_counts(first["result"], {"chat": {"conversations": 1, "messages": 2, "decode_errors": 0}})
        product = Path(first["result"]["output"])
        initial_rows = dataset_rows(product, "records")
        self.assertEqual(len(initial_rows), 2)
        source = product / initial_rows[0]["source_path"]
        source_bytes = source.read_bytes()
        second = self.export(scope="selected", selected_ids=[second_id])
        self.assertEqual(second["state"], "succeeded", second)
        self.assert_summary_counts(second["result"], {"chat": {"conversations": 2, "messages": 3, "decode_errors": 0}})
        self.assertEqual(source.read_bytes(), source_bytes)
        dataset = self.assert_analysis_product(product, account_id, "chat")
        self.assertEqual((dataset["counts"]["records"], dataset["counts"]["conversations"]), (3, 2))
        self.assertLessEqual({row["record_id"] for row in initial_rows}, {row["record_id"] for row in dataset_rows(product, "records")})
        make_shard(account / "db_storage/message/message_1.db", ["peer_a"],
                   {"peer_a": [(13, 1, 3, "peer_a", 1613721000, "后续合成消息", 0)]})
        third = self.export(scope="selected", selected_ids=[first_id])
        self.assertEqual(third["state"], "succeeded", third)
        self.assert_summary_counts(third["result"], {"chat": {"conversations": 2, "messages": 4, "decode_errors": 0}})
        dataset = self.assert_analysis_product(product, account_id, "chat")
        self.assertEqual(dataset["counts"]["records"], 4)
        self.assertEqual({row["content"] for row in dataset_rows(product, "records")},
                         {"合成消息甲", "合成回复", "合成消息乙", "后续合成消息"})

    def test_damaged_chat_is_partial_for_every_render_with_or_without_analysis(self):
        import chat_export
        account = make_account(self.root / "account", ("chat",))
        damaged = chat_export.ZSTD_MAGIC + b"synthetic-private-payload\xff"
        make_shard(account / "db_storage/message/message_1.db", ["peer_a"],
                   {"peer_a": [(99, 1, 3, "peer_a", 1613721000, damaged, 4)]})
        account_id = self.connect(account)
        for enabled in (False, True):
            for fmt in desktop.DOMAIN_FORMATS["chat"]:
                with self.subTest(analysis=enabled, format=fmt):
                    options = {"analysis": enabled, "format": fmt, "output": str(self.root / ("decode-" + str(enabled)))}
                    job = self.export(**options)
                    self.assertEqual(job["state"], "partial", job)
                    result = job["result"]
                    self.assertTrue(result["partial"])
                    self.assertEqual((result["counts"]["messages"], result["counts"]["decode_errors"]), (4, 1))
                    self.assert_summary_counts(result, {"chat": {"conversations": 2, "messages": 4, "decode_errors": 1}})
                    self.assertTrue(any("解码" in warning["message"] or "解析" in warning["message"] for warning in result["warnings"]))
                    product = Path(result["output"])
                    manifest = json.loads((product / "聊天/manifest.json").read_text("utf-8"))
                    raw = [json.loads(line) for item in manifest["conversations"]
                           for line in (product / "聊天" / item["data"]).read_text("utf-8").splitlines()]
                    self.assertEqual(sum(row["parse_status"] != "ok" for row in raw), 1)
                    failure = next(row for row in raw if row["parse_status"] != "ok")
                    self.assertEqual(failure["parse_error"], "内容解码失败")
                    public = json.dumps({"job": job, "events": self.events}, ensure_ascii=False)
                    for secret in ("synthetic-private-payload", failure["raw_content_b64"], str(account)):
                        self.assertNotIn(secret, public)
                    if enabled:
                        dataset = self.assert_analysis_product(product, account_id, "chat")
                        self.assertEqual(dataset["coverage"]["decode_errors"], 1)
                        self.assertEqual(sum(row["parse_status"] != "ok" for row in dataset_rows(product, "records")), 1)
                    else:
                        self.assertFalse((product / "data").exists())
                        self.assertFalse((product / "analysis.html").exists())
                    kept = self.export(scope="selected", selected_ids=[desktop._item_id("chat", "peer_b")], **options)
                    self.assertEqual(kept["state"], "partial", kept)
                    self.assertEqual(kept["result"]["counts"]["decode_errors"], 1)

    def test_analysis_page_cancellation_preserves_previous_published_product(self):
        import analysis_view
        self.connect(make_account(self.root / "account", ("chat",)))
        first = self.export()
        self.assertEqual(first["state"], "succeeded", first)
        product = Path(first["result"]["output"])
        previous = file_contents(product)
        original = analysis_view.build_analysis_page
        reached = []

        def cancel_before_page(root, dataset, **kwargs):
            reached.append(Path(root))
            self.assertTrue(self.backend.get_job()["can_cancel"])
            self.backend.cancel()
            return original(root, dataset, **kwargs)

        with mock.patch.object(analysis_view, "build_analysis_page", side_effect=cancel_before_page):
            cancelled = self.export()
        self.assertTrue(reached)
        self.assertEqual(cancelled["state"], "cancelled", cancelled)
        self.assertEqual(file_contents(product), previous)
        self.assertFalse(list(product.parent.glob(".prepare-*")))
        self.assertFalse(list(product.parent.glob(".previous-*")))

    def test_analysis_failure_has_safe_public_error_and_preserves_saved_product(self):
        import analysis_view
        self.connect(make_account(self.root / "account", ("chat",)))
        first = self.export()
        product = Path(first["result"]["output"])
        previous = file_contents(product)
        secret = "SELECT private-message FROM C:/decrypted-secret.sqlite aes-key-private"
        with mock.patch.object(analysis_view, "build_analysis_page", side_effect=sqlite3.DatabaseError(secret)):
            failed = self.export()
        self.assertEqual(failed["state"], "failed", failed)
        self.assertEqual(failed["error"]["code"], "operation_failed")
        self.assertEqual(file_contents(product), previous)
        self.assertNotIn(secret, json.dumps({"job": failed, "events": self.events}))
        self.assertNotIn("decrypted-secret", json.dumps({"job": failed, "events": self.events}))

    def test_analysis_second_view_rename_failure_restores_previous_data_and_page(self):
        account = make_account(self.root / "account", ("moments", "chat"))
        account_id = self.connect(account)
        first = self.export("full")
        self.assertEqual(first["state"], "succeeded", first)
        root = Path(first["result"]["output"])
        old_data, old_view = file_contents(root / "data"), (root / "analysis.html").read_bytes()
        make_shard(account / "db_storage/message/message_1.db", ["peer_a"],
                   {"peer_a": [(13, 1, 3, "peer_a", 1613721000, "页面替换前的新消息", 0)]})
        rename, attempted = Path.rename, []

        def locked_page(path, destination):
            if path.parent == root and path.name.startswith(".analysis-view-prepare-"):
                self.assertEqual(Path(destination), root / "analysis.html")
                self.assertEqual(len(dataset_rows(root, "records")), 4)
                self.assertFalse(self.backend.get_job()["can_cancel"])
                attempted.append(path)
                raise PermissionError("synthetic view-lock secret-path")
            return rename(path, destination)

        with mock.patch.object(Path, "rename", new=locked_page):
            failed = self.export("full")
        self.assertEqual(len(attempted), 1)
        self.assertEqual(failed["state"], "partial", failed)
        self.assertIsNone(failed["error"])
        self.assertTrue(failed["result"]["account_analysis_stale"])
        self.assertIn("analysis_unavailable", [row["code"] for row in failed["result"]["warnings"]])
        self.assertEqual(file_contents(root / "data"), old_data)
        self.assertEqual((root / "analysis.html").read_bytes(), old_view)
        self.assertEqual(self.assert_analysis_product(root, account_id, "full")["counts"]["records"], 3)
        self.assertFalse(list(root.glob(".analysis-*")))
        self.assertNotIn("secret-path", json.dumps({"job": failed, "events": self.events}))
        retried = self.export("full")
        self.assertEqual(retried["state"], "succeeded", retried)
        self.assertEqual(self.assert_analysis_product(root, account_id, "full")["counts"]["records"], 4)

    def test_analysis_committed_cleanup_failure_retains_new_pair_and_recovers(self):
        account = make_account(self.root / "account", ("moments", "chat"))
        account_id = self.connect(account)
        first = self.export("full")
        self.assertEqual(first["state"], "succeeded", first)
        root = Path(first["result"]["output"])
        previous_marker = json.loads((root / "data/dataset.json").read_text("utf-8"))
        make_shard(account / "db_storage/message/message_1.db", ["peer_a"],
                   {"peer_a": [(13, 1, 3, "peer_a", 1613721000, "已提交的合成消息", 0)]})
        remove, blocked = desktop.shutil.rmtree, []

        def partial_cleanup(path, *args, **kwargs):
            path = Path(path)
            if path.parent == root and path.name.startswith(".analysis-previous-"):
                (path / "dataset.json").unlink()
                blocked.append(path)
                raise PermissionError("synthetic in-use analysis backup")
            return remove(path, *args, **kwargs)

        with mock.patch.object(desktop.shutil, "rmtree", side_effect=partial_cleanup):
            published = self.export("full")
        self.assertEqual(published["state"], "succeeded", published)
        self.assertEqual(len(blocked), 1)
        self.assertEqual(json.loads((blocked[0] / "dataset.json").read_text("utf-8")), previous_marker)
        journal = root / ".analysis-publish.json"
        self.assertEqual(json.loads(journal.read_text("utf-8"))["state"], "committed")
        self.assertEqual(self.assert_analysis_product(root, account_id, "full")["counts"]["records"], 4)
        current_data, current_view = file_contents(root / "data"), (root / "analysis.html").read_bytes()
        binding = self.backend._binding
        plan = desktop.JobPlan(account_id=account_id, account_path=str(account), pid=binding.pid,
                               generation=binding.generation, action="export", domain="full")
        with self.backend._archive_lock(root, account_id):
            self.backend._recover_analysis(plan, root)
        self.assertEqual(file_contents(root / "data"), current_data)
        self.assertEqual((root / "analysis.html").read_bytes(), current_view)
        self.assertFalse(list(root.glob(".analysis-*")))

    def test_analysis_preparing_journal_restores_old_pair_at_every_rename_boundary(self):
        plan, old, new = self.analysis_versions()
        expected = file_contents(old)
        for transfers in range(5):
            with self.subTest(completed_renames=transfers):
                root, paths, journal = self.interrupted_analysis(plan, old, new, transfers=transfers)
                with (self.backend._archive_lock(root, plan.account_id),
                      mock.patch("decrypt_service._process_alive", return_value=False)):
                    self.backend._recover_analysis(plan, root)
                self.assertEqual(file_contents(root), expected)
                self.assertEqual(self.assert_analysis_product(root, plan.account_id, "chat")["counts"]["records"], 3)
                self.assertFalse(any(path.exists() for path in paths.values()))
                self.assertFalse(journal.exists())
                self.assertFalse((root / ".analysis-write.lock").exists())
                self.backend._recover_analysis(plan, root)
                self.assertEqual(file_contents(root), expected)

    def test_analysis_recovery_retries_after_interrupted_view_restore(self):
        plan, old, new = self.analysis_versions()
        root, paths, journal = self.interrupted_analysis(plan, old, new)
        rename = Path.rename

        def locked_backup(path, destination):
            if path == paths["view_backup"]:
                raise PermissionError("synthetic interrupted old-page restoration")
            return rename(path, destination)

        with (self.backend._archive_lock(root, plan.account_id),
              mock.patch("decrypt_service._process_alive", return_value=False)):
            with mock.patch.object(Path, "rename", new=locked_backup), self.assertRaises(PermissionError):
                self.backend._recover_analysis(plan, root)
            self.assertEqual(file_contents(root / "data"), file_contents(old / "data"))
            self.assertTrue(paths["view_backup"].is_file())
            self.assertTrue(journal.exists())
            self.backend._recover_analysis(plan, root)
        self.assertEqual(file_contents(root), file_contents(old))
        self.assertFalse(list(root.glob(".analysis-*")))

    def test_analysis_recovery_retries_after_build_finally_cleans_prepared_files(self):
        plan, old, new = self.analysis_versions()
        old_data, old_view = file_contents(old / "data"), (old / "analysis.html").read_bytes()
        rename = Path.rename
        for failed_publish, failed_restore in (("old_view", "old_data"), ("new_view", "old_view")):
            with self.subTest(publish=failed_publish, restore=failed_restore):
                root = self.root / ("finally-cleaned-" + uuid.uuid4().hex)
                shutil.copytree(old, root)
                shutil.copytree(new / "聊天", root / "聊天", dirs_exist_ok=True)
                failures = []

                def locked_pair(path, destination):
                    if path.parent == root:
                        publishing = ((failed_publish == "old_view" and path.name == "analysis.html")
                                      or (failed_publish == "new_view" and path.name.startswith(".analysis-view-prepare-")))
                        restoring = ((failed_restore == "old_data" and path.name.startswith(".analysis-previous-"))
                                     or (failed_restore == "old_view" and path.name.startswith(".analysis-view-previous-")))
                        if publishing or restoring:
                            failures.append("publish" if publishing else "restore")
                            raise PermissionError("synthetic locked analysis pair")
                    return rename(path, destination)

                with self.backend._archive_lock(root, plan.account_id):
                    with mock.patch.object(Path, "rename", new=locked_pair):
                        with self.assertRaises(desktop.BackendError) as caught:
                            self.backend._build_analysis(plan, root, threading.Event())
                    self.assertEqual(caught.exception.code, "analysis_restore_required")
                    self.assertEqual(failures, ["publish", "restore"])
                    self.assertFalse(list(root.glob(".analysis-prepare-*")))
                    self.assertFalse(list(root.glob(".analysis-view-prepare-*")))
                    self.assertFalse((root / ".analysis-write.lock").exists())
                    self.assertTrue((root / ".analysis-publish.json").is_file())
                    self.backend._recover_analysis(plan, root)
                self.assertEqual(file_contents(root / "data"), old_data)
                self.assertEqual((root / "analysis.html").read_bytes(), old_view)
                self.assertFalse(list(root.glob(".analysis-*")))

    def test_analysis_rollback_journal_write_failure_is_retryable_after_finally_cleanup(self):
        plan, old, new = self.analysis_versions()
        old_data, old_view = file_contents(old / "data"), (old / "analysis.html").read_bytes()
        rename, write_json = Path.rename, desktop._atomic_json
        for failed_publish in ("old_data", "old_view", "new_data", "new_view"):
            for journal_state in ("preparing", "rolled_back"):
                with self.subTest(publish=failed_publish, journal_write=journal_state):
                    root = self.root / ("journal-failure-" + uuid.uuid4().hex)
                    shutil.copytree(old, root)
                    shutil.copytree(new / "聊天", root / "聊天", dirs_exist_ok=True)
                    publish_failures, journal_failures = [], []

                    def locked_publish(path, destination):
                        if path.parent == root:
                            matches = ((failed_publish == "old_data" and path.name == "data")
                                       or (failed_publish == "old_view" and path.name == "analysis.html")
                                       or (failed_publish == "new_data" and path.name.startswith(".analysis-prepare-"))
                                       or (failed_publish == "new_view" and path.name.startswith(".analysis-view-prepare-")))
                            if matches:
                                publish_failures.append(path)
                                raise PermissionError("synthetic interrupted analysis publication")
                        return rename(path, destination)

                    def failed_journal(path, value):
                        if (publish_failures and Path(path) == root / ".analysis-publish.json"
                                and value.get("state") == journal_state and "rollback_data_digest" in value):
                            journal_failures.append(dict(value))
                            raise OSError("synthetic journal write failure")
                        return write_json(path, value)

                    with self.backend._archive_lock(root, plan.account_id):
                        with (mock.patch.object(Path, "rename", new=locked_publish),
                              mock.patch.object(desktop, "_atomic_json", side_effect=failed_journal)):
                            with self.assertRaises(desktop.BackendError) as caught:
                                self.backend._build_analysis(plan, root, threading.Event())
                        self.assertEqual(caught.exception.code, "analysis_restore_required")
                        self.assertEqual(len(publish_failures), 1)
                        self.assertEqual(len(journal_failures), 1)
                        self.assertFalse(list(root.glob(".analysis-prepare-*")))
                        self.assertFalse(list(root.glob(".analysis-view-prepare-*")))
                        self.assertFalse((root / ".analysis-write.lock").exists())
                        self.assertTrue((root / ".analysis-publish.json").is_file())
                        self.backend._recover_analysis(plan, root)
                    self.assertEqual(file_contents(root / "data"), old_data)
                    self.assertEqual((root / "analysis.html").read_bytes(), old_view)
                    self.assertFalse(list(root.glob(".analysis-*")))

    def test_analysis_recovery_refuses_invalid_paths_owners_and_unknown_files_without_mutation(self):
        plan, old, new = self.analysis_versions()
        old_data_digest = hashlib.sha256((old / "data/dataset.json").read_bytes()).hexdigest()
        old_view_digest = hashlib.sha256((old / "analysis.html").read_bytes()).hexdigest()
        outside = self.root / "unrelated-user-directory"
        outside.mkdir()
        (outside / "keep.txt").write_text("user-owned content", encoding="utf-8")
        scenarios = (
            ("parent-path", {"data_stage": "../unrelated-user-directory"}),
            ("absolute-path", {"data_backup": str(outside)}),
            ("wrong-token", {"view_backup": ".analysis-view-previous-" + "0" * 32 + ".html"}),
            ("wrong-account", {"account_id": "different-account"}),
            ("wrong-domain", {"domain": "contacts"}),
            ("wrong-demo", {"demo": True}),
            ("unknown-state", {"state": "published-maybe"}),
            ("wrong-data-digest", {"rollback_data_digest": "0" * 64, "rollback_view_digest": old_view_digest}),
            ("wrong-view-digest", {"rollback_data_digest": old_data_digest, "rollback_view_digest": "0" * 64}),
            ("incomplete-digest", {"rollback_data_digest": old_data_digest}),
            ("unknown-backup-file", {}),
            ("unknown-current-file", {}),
            ("unowned-backup-page", {}),
            ("wrong-lock", {}),
        )
        for scenario, changes in scenarios:
            with self.subTest(scenario=scenario):
                root, paths, journal = self.interrupted_analysis(plan, old, new)
                value = json.loads(journal.read_text("utf-8"))
                desktop._atomic_json(journal, {**value, **changes})
                if scenario == "unknown-backup-file":
                    (paths["data_backup"] / "personal-note.txt").write_text("keep this note", encoding="utf-8")
                elif scenario == "unknown-current-file":
                    (root / "data/csv/personal-note.txt").write_text("keep this note", encoding="utf-8")
                elif scenario == "unowned-backup-page":
                    paths["view_backup"].write_text("<html>Unrelated user page</html>", encoding="utf-8")
                elif scenario == "wrong-lock":
                    lock = root / ".analysis-write.lock"
                    desktop._atomic_json(lock, {**json.loads(lock.read_text("utf-8")), "token": "0" * 32})
                before, unrelated = file_contents(root), file_contents(outside)
                with mock.patch("decrypt_service._process_alive", return_value=False):
                    with self.assertRaises((desktop.BackendError, analysis_export.AnalysisError)):
                        self.backend._recover_analysis(plan, root)
                self.assertEqual(file_contents(root), before)
                self.assertEqual(file_contents(outside), unrelated)

    def test_disabling_analysis_refuses_unknown_files_inside_existing_data(self):
        self.connect(make_account(self.root / "account", ("chat",)))
        first = self.export()
        product = Path(first["result"]["output"])
        (product / "data/personal-note.txt").write_text("user-owned content", encoding="utf-8")
        previous = file_contents(product)
        failed = self.export(analysis=False)
        self.assertEqual(failed["state"], "failed", failed)
        self.assertEqual(file_contents(product), previous)

    def test_full_analysis_page_cancellation_preserves_previous_aggregate(self):
        import analysis_view
        account = make_account(self.root / "account", ("moments", "chat"))
        account_id = self.connect(account)
        first = self.export("full")
        self.assertEqual(first["state"], "succeeded", first)
        root = Path(first["result"]["output"])
        previous_data, previous_page = file_contents(root / "data"), (root / "analysis.html").read_bytes()
        make_shard(account / "db_storage/message/message_1.db", ["peer_a"],
                   {"peer_a": [(13, 1, 3, "peer_a", 1613721000, "已发布的新消息", 0)]})
        original = analysis_view.build_analysis_page
        reached = []

        def cancel_full_page(output, dataset, **kwargs):
            if dataset["domain"] == "full":
                reached.append(Path(output))
                self.assertTrue(self.backend.get_job()["can_cancel"])
                self.backend.cancel()
            return original(output, dataset, **kwargs)

        with mock.patch.object(analysis_view, "build_analysis_page", side_effect=cancel_full_page):
            cancelled = self.export("full")
        self.assertTrue(reached)
        self.assertEqual(cancelled["state"], "cancelled", cancelled)
        self.assertEqual(cancelled["result"]["counts"], {"domains": 2})
        self.assert_summary_counts(cancelled["result"], {
            "chat": {"conversations": 2, "messages": 4, "decode_errors": 0},
            "moments": {"albums": 1, "posts": 1, "media": 0},
        })
        self.assertEqual(file_contents(root / "data"), previous_data)
        self.assertEqual((root / "analysis.html").read_bytes(), previous_page)
        self.assertEqual(analysis_export.check_dataset(root, account_id=account_id, domain="full")["counts"]["records"], 3)
        self.assertEqual(len(dataset_rows(root / "聊天记录", "records")), 4)
        self.assertFalse((root / ".desktop-write.lock").exists())

    def test_existing_full_analysis_refreshes_after_single_domain_update_without_crossing_accounts(self):
        account_a = make_account(self.root / "account-a", ("moments", "chat"))
        account_b = make_account(self.root / "account-b", ("moments", "chat"))
        first_id = self.connect(account_a)
        first = self.export("full")
        self.assertEqual(first["state"], "succeeded", first)
        root_a = Path(first["result"]["output"])
        old_ids = {row["record_id"] for row in dataset_rows(root_a, "records")}
        second_id = self.connect(account_b)
        second = self.export("full")
        self.assertEqual(second["state"], "succeeded", second)
        root_b = Path(second["result"]["output"])
        original_b = file_contents(root_b)
        self.assertTrue(old_ids.isdisjoint({row["record_id"] for row in dataset_rows(root_b, "records")}))
        make_shard(account_a / "db_storage/message/message_1.db", ["peer_a"],
                   {"peer_a": [(13, 1, 3, "peer_a", 1613721000, "仅账号甲新增", 0)]})
        self.connect(account_a)
        self.read("chat")
        updated = self.export(scope="selected", selected_ids=[desktop._item_id("chat", "peer_a")])
        self.assertEqual(updated["state"], "succeeded", updated)
        dataset = self.assert_analysis_product(root_a, first_id, "full")
        self.assertEqual(set(dataset["covered_domains"]), {"chat"})
        self.assertEqual(dataset["counts"]["records"], 4)
        self.assertEqual(dataset["counts"]["group_members"], 0)
        self.assertEqual(file_contents(root_b), original_b)
        self.assertLessEqual(old_ids, {row["record_id"] for row in dataset_rows(root_a, "records")})
        for table in analysis_export.TABLES:
            for row in dataset_rows(root_a, table):
                self.assertEqual(row["account_id"], first_id)
                self.assertNotEqual(row["account_id"], second_id)
                for column in analysis_export.PATH_COLUMNS & row.keys():
                    if row[column]:
                        path = (root_a / row[column]).resolve()
                        self.assertTrue(path.is_relative_to(root_a))
                        self.assertFalse(path.is_relative_to(root_b))
                        self.assertTrue(path.is_file())
        opened = self.backend.open_archive_info({"account_id": first_id, "domain": "full"})
        self.assertEqual(opened["analysis_path"], str(root_a / "analysis.html"))
        self.assertEqual(opened["data_path"], str(root_a / "data"))

    def test_full_export_without_analysis_removes_its_previous_analysis_navigation(self):
        self.connect(make_account(self.root / "account", ("moments", "chat")))
        first = self.export("full")
        self.assertEqual(first["state"], "succeeded", first)
        root = Path(first["result"]["output"])
        disabled = self.export("full", analysis=False)
        self.assertEqual(disabled["state"], "succeeded", disabled)
        self.assertEqual(disabled["result"]["counts"], {"domains": 2})
        self.assert_summary_counts(disabled["result"], {
            "chat": {"conversations": 2, "messages": 3, "decode_errors": 0},
            "moments": {"albums": 1, "posts": 1, "media": 0},
        })
        for path in (root, root / "聊天记录", root / "朋友圈"):
            self.assertFalse((path / "data").exists(), path)
            self.assertFalse((path / "analysis.html").exists(), path)
            page = (path / "index.html").read_text("utf-8")
            self.assertNotIn("data-analysis-entry", page)
            self.assertNotIn('href="analysis.html"', page)
            self.assertNotIn('href="data/', page)
        opened = self.backend.open_archive_info({"domain": "full"})
        self.assertEqual((opened.get("analysis_path", ""), opened.get("data_path", "")), ("", ""))

    def test_single_domain_analysis_optout_keeps_other_products_independent_analysis(self):
        account_id = self.connect(make_account(self.root / "account", ("moments", "chat")))
        first = self.export("full")
        self.assertEqual(first["state"], "succeeded", first)
        root = Path(first["result"]["output"])
        moments = root / "朋友圈"
        previous_moments = file_contents(moments)
        disabled = self.export("chat", analysis=False)
        self.assertEqual(disabled["state"], "succeeded", disabled)
        for product in (root, root / "聊天记录"):
            self.assertFalse((product / "data").exists())
            self.assertFalse((product / "analysis.html").exists())
            self.assertNotIn("data-analysis-entry", (product / "index.html").read_text("utf-8"))
        self.assertEqual(file_contents(moments), previous_moments)
        self.assert_moments_without_analysis(moments)
        opened = self.backend.open_archive_info({"domain": "moments"})
        self.assertEqual(opened["analysis_path"], "")

    def test_chat_only_account_connects_without_sns_and_cleans_snapshots(self):
        account = make_account(self.root / "chat-only", ("chat",))
        identifier = self.connect(account)
        cache_dir = self.backend._service.cache_dir
        self.assertTrue(cache_dir.is_dir())
        rows = self.read("chat")
        self.assertEqual(sum(row["counts"]["messages"] for row in rows), 3)
        self.assertEqual(self.backend.status()["account_id"], identifier)
        self.assertEqual(self.backend.status()["pid"], 7613)
        self.assertEqual(self.detect.call_args_list, [mock.call(pid=7613)])
        self.key_scan.assert_not_called()
        self.network.assert_not_called()
        public = json.dumps(self.events, ensure_ascii=False)
        self.assertNotIn(str(account), public)
        self.assertNotIn(str(cache_dir), public)
        self.backend.disconnect()
        self.assertFalse(cache_dir.exists())
        self.assertFalse(self.backend.status()["connected"])
        self.assertEqual(self.backend.status()["loaded_domains"], {})

    def test_manual_discovery_accepts_chat_only_and_lists_ambiguous_processes(self):
        account = make_account(self.root / "chat-only", ("chat",))
        candidates = [{"pid": 1, "version": "one"}, {"pid": 2, "version": "two"}]
        self.detect.side_effect = engine.WeixinProcessSelectionRequired(candidates)
        with mock.patch.object(Path, "home", return_value=self.root / "fake-home"):
            found = self.backend.discover({"path": str(account)})
        self.assertEqual(found["items"][0]["domains"], ["chat"])
        self.assertEqual([p["pid"] for p in found["processes"]], [1, 2])
        job = self.wait_job(self.backend.connect({"account_id": found["items"][0]["id"]}))
        self.assertEqual(job["error"]["code"], "process_selection_required")
        self.assertFalse(self.backend.status()["connected"])

    def test_real_extractors_read_and_export_supported_formats(self):
        account_id = self.connect(make_account(self.root / "account"))
        expected = {"moments": 1, "chat": 2}
        for domain, amount in expected.items():
            with self.subTest(read=domain):
                self.assertEqual(len(self.read(domain)), amount)
        for domain in expected:
            for fmt in desktop.DOMAIN_FORMATS[domain]:
                with self.subTest(domain=domain, format=fmt):
                    job = self.export(domain, format=fmt)
                    self.assertEqual(job["state"], "succeeded", job)
                    product = Path(job["result"]["output"])
                    marker = json.loads((product / desktop.PRODUCT_FILE).read_text(encoding="utf-8"))
                    self.assertEqual((marker["domain"], marker["format"]), (domain, fmt))
                    self.assertEqual(self.backend.open_archive_info({"job_id": job["id"]})["path"], str(product))
                    archive = self.backend.open_archive_info({"job_id": job["id"]})
                    if domain == "moments":
                        self.assertFalse(job["plan"]["analysis"])
                        self.assert_moments_without_analysis(product)
                        self.assertEqual((archive["analysis_path"], archive["data_path"]), ("", ""))
                    else:
                        self.assertTrue(job["plan"]["analysis"])
                        dataset = self.assert_analysis_product(product, account_id, domain)
                        self.assertEqual(archive["analysis_path"], str(product / "analysis.html"))
                        self.assertEqual(archive["data_path"], str(product / "data"))
                        self.assertEqual(job["result"]["analysis"]["counts"], dataset["counts"])
                    if domain == "chat":
                        manifest = json.loads((product / "聊天" / "manifest.json").read_text(encoding="utf-8"))
                        self.assertEqual({row["username"] for row in manifest["conversations"]}, {"peer_a", "peer_b"})
                        self.assertEqual(job["result"]["counts"]["messages"], 3)
                    elif domain == "moments":
                        album = product
                        manifest = json.loads((album / "manifest.json").read_text(encoding="utf-8"))
                        self.assertEqual([p["id"] for p in manifest["posts"]], ["1"])
                        self.assertTrue((album / "其他记录" / "index.html").is_file())
                    self.assertFalse(list(product.parent.glob(".prepare-*")))
                    self.assertFalse(list(product.parent.glob(".previous-*")))
        self.key_scan.assert_not_called()
        self.network.assert_not_called()
        self.assertTrue(all(call.kwargs.get("pid") == 7613 for call in self.detect.call_args_list))

    def test_empty_and_stale_selection_do_not_become_all(self):
        self.connect(make_account(self.root / "account", ("chat",)))
        self.read("chat")
        for selected, code in (([], "empty_selection"), (["chat:old-account"], "stale_selection")):
            with self.subTest(selected=selected), self.assertRaises(desktop.BackendError) as caught:
                self.backend.start_job({"domain": "chat", "scope": "selected", "selected_ids": selected})
            self.assertEqual(caught.exception.code, code)
        self.assertFalse((self.root / "exports").exists())

    def test_moments_default_current_is_explicit_and_each_export_is_an_independent_directory(self):
        account_id = self.connect(make_account(self.root / "single-moments", ("moments",)))
        rows = self.read("moments")
        before = self.backend._job_id
        saved_settings = json.loads(self.backend.settings_path.read_text("utf-8"))
        with self.assertRaises(desktop.BackendError) as caught:
            self.backend.start_job({"domain": "moments", "output": str(self.root / "exports")})
        self.assertEqual(caught.exception.code, "empty_selection")
        self.assertEqual(self.backend._job_id, before)
        self.assertEqual(json.loads(self.backend.settings_path.read_text("utf-8")), saved_settings)
        with mock.patch("desktop_backend._now", return_value="2026-11-08T12:34:56+08:00"):
            first = self.wait_job(self.backend.start_job({"domain": "moments", "selected_ids": [rows[0]["id"]],
                                                         "output": str(self.root / "exports")}))
            second = self.wait_job(self.backend.start_job({"domain": "moments", "selected_ids": [rows[0]["id"]],
                                                          "output": str(self.root / "exports")}))
        self.assertEqual(first["state"], "succeeded", first)
        self.assertEqual(second["state"], "succeeded", second)
        self.assertEqual(first["plan"]["scope"], "current")
        product, another = Path(first["result"]["output"]), Path(second["result"]["output"])
        self.assertEqual(product.name, "朋友圈_测试作者_2026-11-08_12-34-56")
        self.assertEqual(another.name, product.name + "_02")
        self.assertTrue((product / "index.html").is_file())
        self.assertTrue((another / "index.html").is_file())
        self.assertEqual(first["result"]["counts"]["albums"], 1)
        self.assert_moments_without_analysis(product)
        self.assert_moments_without_analysis(another)
        self.assertEqual(self.backend.open_archive_info({"job_id": first["id"]})["path"], str(product))
        self.assertFalse(list(product.parent.glob(".prepare-moments-*")))
        self.assertFalse(list(product.parent.glob(".publish-moments-*")))

    def test_moments_exports_refuse_connection_cache_before_changing_jobs_or_settings(self):
        self.connect(make_account(self.root / "cache-output-moments", ("moments",)))
        row = self.read("moments")[0]
        before = self.backend._job_id
        saved_settings = json.loads(self.backend.settings_path.read_text("utf-8"))
        for output in (self.backend.data_dir, self.backend.data_dir / "desktop-cache",
                       self.backend._service_root, self.backend._service_root / "exports"):
            with self.subTest(output=output), self.assertRaises(desktop.BackendError) as caught:
                self.backend.start_job({"domain": "moments", "selected_ids": [row["id"]], "output": str(output)})
            self.assertEqual(caught.exception.code, "invalid_output")
        self.assertEqual(self.backend._job_id, before)
        self.assertEqual(json.loads(self.backend.settings_path.read_text("utf-8")), saved_settings)

    def test_moments_analysis_is_ignored_without_changing_chat_preference_or_old_products(self):
        self.connect(make_account(self.root / "no-moments-analysis"))
        self.read("moments")
        for preference in (True, False):
            self.backend.set_settings({"analysis": preference})
            saved = self.export("moments", analysis=True)
            self.assertEqual(saved["state"], "succeeded", saved)
            self.assertFalse(saved["plan"]["analysis"])
            product = Path(saved["result"]["output"])
            self.assert_moments_without_analysis(product)
            self.assertIs(self.backend.describe()["settings"]["analysis"], preference)
            self.assertIs(json.loads(self.backend.settings_path.read_text("utf-8"))["analysis"], preference)
        # Represent a previously saved independent album and user analysis files.
        (product / "analysis.html").write_text("历史分析页面", encoding="utf-8")
        (product / "data").mkdir()
        (product / "data/user-notes.json").write_text('{"keep":"历史数据"}', encoding="utf-8")
        old_bytes = file_contents(product)
        again = self.export("moments", analysis=True)
        self.assertEqual(again["state"], "succeeded", again)
        self.assertEqual(file_contents(product), old_bytes)
        self.assert_moments_without_analysis(again["result"]["output"])
        chat = self.export("chat")
        self.assertEqual(chat["state"], "succeeded", chat)
        self.assertFalse(chat["plan"]["analysis"])

    def test_full_moments_only_skips_analysis_and_keeps_historical_aggregate_bytes(self):
        self.connect(make_account(self.root / "only-moments", ("moments",)))
        saved = self.export("full", analysis=True)
        self.assertEqual(saved["state"], "succeeded", saved)
        root = Path(saved["result"]["output"])
        self.assert_moments_without_analysis(root / "朋友圈")
        self.assertNotIn("analysis", saved["result"])
        (root / "analysis.html").write_text("历史聚合页面", encoding="utf-8")
        (root / "data").mkdir()
        (root / "data/dataset.json").write_text('{"keep":"历史聚合数据"}', encoding="utf-8")
        old_page, old_data = (root / "analysis.html").read_bytes(), file_contents(root / "data")
        again = self.export("full", analysis=True)
        self.assertEqual(again["state"], "succeeded", again)
        self.assertFalse(again["result"]["partial"])
        self.assertEqual((root / "analysis.html").read_bytes(), old_page)
        self.assertEqual(file_contents(root / "data"), old_data)
        self.assertNotIn("data-analysis-entry", (root / "index.html").read_text("utf-8"))
        self.assertEqual(self.backend.open_archive_info({"job_id": again["id"]})["analysis_path"], "")

    def test_full_keeps_legacy_moments_analysis_and_recovery_evidence_without_new_analysis(self):
        account_id = self.connect(make_account(self.root / "legacy-moments"))
        saved = self.export("full", analysis=True)
        self.assertEqual(saved["state"], "succeeded", saved)
        root = Path(saved["result"]["output"])
        moments = root / "朋友圈"
        # Build the historical fixture explicitly, outside the new export policy.
        plan = desktop.JobPlan(account_id, str(self.root / "legacy-moments"), 7613,
                               self.backend.status()["source_generation"], "export", "moments")
        self.backend._build_analysis(plan, moments, threading.Event())
        self.backend._add_analysis_navigation(moments)
        sentinel = b'{"preserve":"interrupted historical analysis"}'
        (moments / ".analysis-publish.json").write_bytes(sentinel)
        old_data, old_page = file_contents(moments / "data"), (moments / "analysis.html").read_bytes()
        again = self.export("full", analysis=True)
        self.assertEqual(again["state"], "succeeded", again)
        self.assertEqual(file_contents(moments / "data"), old_data)
        self.assertEqual((moments / "analysis.html").read_bytes(), old_page)
        self.assertEqual((moments / ".analysis-publish.json").read_bytes(), sentinel)
        self.assertNotIn("data-analysis-entry", (moments / "index.html").read_text("utf-8"))
        moment_result = next(item for item in again["result"]["domain_results"] if item["domain"] == "moments")
        self.assertNotIn("analysis_path", moment_result)
        dataset = self.assert_analysis_product(root, account_id, "full")
        self.assertEqual(set(dataset["covered_domains"]), {"chat", "moments"})
        self.assertEqual(dataset["counts"]["records"], 5)

    def test_moments_watch_report_preserves_old_analysis_without_running_analysis_helpers(self):
        self.connect(make_account(self.root / "watch-no-analysis", ("moments",)))
        self.read("moments")
        saved = self.export("moments", analysis=True)
        product = Path(saved["result"]["output"])
        (product / "analysis.html").write_text("历史分析页面", encoding="utf-8")
        (product / "data").mkdir()
        (product / "data/user-data.json").write_text("历史分析数据", encoding="utf-8")
        (product / ".analysis-publish.json").write_text("保留恢复现场", encoding="utf-8")
        retained = {name: content for name, content in file_contents(product).items()
                    if name.startswith("data/") or name in {"analysis.html", ".analysis-publish.json"}}
        binding = self.backend._binding
        self.backend._watch_plan = desktop.JobPlan(binding.account_id, binding.account_path, binding.pid,
            binding.generation, "export", "moments", selected_ids=tuple(saved["plan"]["selected_ids"]),
            output=saved["plan"]["output"], analysis=True)
        self.backend._watch_output = product
        self.backend._watch_result = {**saved["result"], "analysis_path": str(product / "analysis.html"),
                                      "data_path": str(product / "data")}
        with mock.patch.object(self.backend, "_build_analysis", side_effect=AssertionError("no build")), \
             mock.patch.object(self.backend, "_drop_analysis", side_effect=AssertionError("no drop")), \
             mock.patch.object(self.backend, "_recover_analysis", side_effect=AssertionError("no recovery")), \
             mock.patch.object(self.backend, "_refresh_account_analysis", side_effect=AssertionError("no aggregate")):
            self.backend._record_watch_report({"posts": [{"media": []}, {"media": []}]})
        self.assertEqual(self.backend._watch_result["counts"]["posts"], 2)
        self.assertEqual({name: file_contents(product)[name] for name in retained}, retained)
        self.assertNotIn("analysis_path", self.backend._watch_result)

    def test_moments_batch_all_is_unfiltered_and_failure_keeps_completed_albums(self):
        account = make_account(self.root / "batch-moments", ("moments",))
        with closing(sqlite3.connect(account / "db_storage/sns/sns.db")) as connection:
            connection.execute("INSERT INTO SnsTimeLine(tid,user_name,content) VALUES(?,?,?)",
                               (3, "another", synthetic_content("another", "同名相册", tid=3)))
            connection.commit()
        account_id = self.connect(account)
        rows = self.read("moments")
        self.backend.list_items({"domain": "moments", "query": "不存在", "limit": 1})
        all_job = self.export("moments", scope="all")
        self.assertEqual(all_job["state"], "succeeded", all_job)
        self.assertEqual(all_job["result"]["counts"]["albums"], 2)
        self.assertEqual(len({row["output"] for row in all_job["result"]["groups"]}), 2)
        for group in all_job["result"]["groups"]:
            self.assert_moments_without_analysis(group["output"])
        original = self.backend._export_moments_album
        calls = []

        def fail_second(plan, *args, **kwargs):
            calls.append(plan)
            if len(calls) == 2:
                raise sqlite3.DatabaseError("synthetic private SQL")
            return original(plan, *args, **kwargs)

        with mock.patch.object(self.backend, "_export_moments_album", side_effect=fail_second):
            partial = self.export("moments", scope="selected", selected_ids=[row["id"] for row in rows])
        self.assertEqual(partial["state"], "partial", partial)
        self.assertEqual(partial["result"]["counts"]["albums"], 1)
        self.assertTrue(Path(partial["result"]["groups"][0]["html_path"]).is_file())
        self.assertNotIn("private SQL", json.dumps(partial, ensure_ascii=False))

    def test_moments_interrupted_preparation_recovers_without_changing_saved_products(self):
        self.connect(make_account(self.root / "recover-moments", ("moments",)))
        rows = self.read("moments")
        saved = self.export("moments", scope="current", selected_ids=[rows[0]["id"]])
        product = Path(saved["result"]["output"])
        original = file_contents(product)
        marker = json.loads((product / desktop.PRODUCT_FILE).read_text("utf-8"))
        root = product.parent
        token = "a" * 32
        stage = root / (".prepare-moments-" + token)
        stage.mkdir()
        desktop._atomic_json(stage / desktop.PRODUCT_FILE, {**marker, "token": token})
        (stage / "incomplete.txt").write_text("synthetic preparation", encoding="utf-8")
        journal = root / (".publish-moments-" + token + ".json")
        desktop._atomic_json(journal, {"kind": "moments-single-export", "token": token, "state": "prepared",
                                       "account_id": marker["account_id"], "demo": False, "stage": stage.name,
                                       "destination": "朋友圈_未发布_2026-11-08_12-00-00"})
        with self.backend._archive_lock(root, marker["account_id"]):
            self.backend._recover_moments_products(root)
        self.assertEqual(file_contents(product), original)
        self.assertFalse(stage.exists())
        self.assertFalse(journal.exists())

    def test_moments_renamed_preparation_with_changed_marker_keeps_recovery_evidence(self):
        account_id = self.connect(make_account(self.root / "changed-moments", ("moments",)))
        row = self.read("moments")[0]
        saved = self.export("moments", scope="current", selected_ids=[row["id"]])
        target = Path(saved["result"]["output"])
        marker = json.loads((target / desktop.PRODUCT_FILE).read_text("utf-8"))
        token = marker["token"]
        journal = target.parent / (".publish-moments-" + token + ".json")
        desktop._atomic_json(journal, {"kind": "moments-single-export", "token": token, "state": "prepared",
                                       "account_id": account_id, "demo": False,
                                       "stage": ".prepare-moments-" + token, "destination": target.name})
        (target / desktop.PRODUCT_FILE).unlink()
        original = file_contents(target)
        with self.backend._archive_lock(target.parent, account_id):
            with self.assertRaises(desktop.BackendError) as caught:
                self.backend._recover_moments_products(target.parent)
        self.assertEqual(caught.exception.code, "invalid_publish_state")
        self.assertEqual(file_contents(target), original)
        self.assertTrue(journal.is_file())

    def test_stale_account_requests_cannot_read_or_export_new_source(self):
        first_id = self.connect(make_account(self.root / "first", ("chat",)))
        first_row = self.read("chat")[0]["id"]
        second = make_account(self.root / "second", ("chat",))
        second_id = self.backend._register_account(second)["id"]
        self.backend.select_account({"account_id": second_id})
        output = self.root / "stale-request-output"
        for connected in (False, True):
            if connected:
                self.connect(second)
            previous_job = self.backend.get_job()
            previous_settings = self.backend.describe()["settings"]
            for action in ("read", "export"):
                with self.subTest(connected=connected, action=action), self.assertRaises(desktop.BackendError) as caught:
                    self.backend.dispatch("start_job", {"account_id": first_id, "action": action, "domain": "chat",
                        "scope": "selected", "selected_ids": [first_row], "output": str(output)})
                self.assertEqual(caught.exception.code, "stale_account")
            self.assertEqual(self.backend.get_job(), previous_job)
            self.assertEqual(self.backend.describe()["settings"], previous_settings)
            self.assertEqual(self.backend.status()["account_id"], second_id)
            self.assertEqual(self.backend.status()["loaded_domains"], {})
            self.assertFalse(output.exists())
        read = self.wait_job(self.backend.start_job({"account_id": second_id, "action": "read", "domain": "chat"}))
        self.assertEqual(read["state"], "succeeded", read)
        self.assertEqual(read["plan"]["account_id"], second_id)
        # The two synthetic accounts intentionally share a peer ID. The
        # selected-item check alone would therefore not catch the old request.
        self.assertIn(first_row, [row["id"] for row in self.backend.list_items({"domain": "chat"})["items"]])
        with self.assertRaises(desktop.BackendError) as caught:
            self.backend.start_job({"account_id": first_id, "domain": "chat", "scope": "selected",
                                    "selected_ids": [first_row], "output": str(output)})
        self.assertEqual(caught.exception.code, "stale_account")
        self.assertFalse(output.exists())

    def test_source_generation_tags_status_lists_and_frozen_jobs_with_legacy_compatibility(self):
        initial = self.backend.status()
        self.assertIs(type(initial["source_generation"]), int)
        self.assertGreaterEqual(initial["source_generation"], 0)
        self.assertEqual(self.backend.status({"source_generation": initial["source_generation"]}), initial)
        account_id = self.connect(make_account(self.root / "account", ("chat",)))
        status = self.backend.status({"account_id": account_id})
        generation = status["source_generation"]
        self.assertGreater(generation, initial["source_generation"])
        self.assertEqual(status["account"]["id"], account_id)
        self.assertEqual(status["loaded_domains"], {})
        unread = self.backend.list_items({"account_id": account_id, "domain": "chat", "source_generation": generation})
        self.assertFalse(unread["loaded"])
        self.assertEqual(unread["source_generation"], generation)
        # Existing clients omit the optional captured generation. Their jobs
        # still publish the actual generation selected by the backend.
        read = self.wait_job(self.backend.start_job({"action": "read", "domain": "chat"}))
        self.assertEqual(read["state"], "succeeded", read)
        self.assertEqual(read["source_generation"], generation)
        self.assertEqual(read["plan"]["source_generation"], generation)
        loaded = self.backend.list_items({"domain": "chat"})
        self.assertTrue(loaded["loaded"])
        self.assertEqual((loaded["account_id"], loaded["source_generation"], loaded["total"]), (account_id, generation, 2))
        exported = self.export(analysis=False)
        self.assertEqual(exported["state"], "succeeded", exported)
        self.assertEqual(exported["source_generation"], generation)
        self.assertEqual(exported["plan"]["source_generation"], generation)
        self.assertEqual(self.backend.status()["source_generation"], generation)

    def test_invalid_source_generation_is_rejected_before_jobs_or_settings_change(self):
        account_id = self.connect(make_account(self.root / "account", ("chat",)))
        selected_id = self.read("chat")[0]["id"]
        before_job = self.backend.get_job()
        before_settings = json.dumps(self.backend.settings, sort_keys=True)
        before_file = self.backend.settings_path.read_bytes()
        before_status = self.backend.status()
        output = self.root / "invalid-generation-output"
        for invalid in (None, False, True, -1, 1.5, 2.0, "2", "", [], {}):
            for method, action in (("status", "read"), ("list", "read"),
                                   ("start_job", "read"), ("start_job", "export"), ("set_settings", "export")):
                with self.subTest(value=invalid, method=method, action=action):
                    with self.assertRaises(desktop.BackendError) as caught:
                        self.backend.dispatch(method, {
                            "account_id": account_id, "source_generation": invalid,
                            "action": action, "domain": "chat", "scope": "selected",
                            "selected_ids": [selected_id], "output": str(output), "analysis": False})
                    self.assertEqual(caught.exception.code, "invalid_params")
                    self.assertEqual(self.backend.get_job(), before_job)
                    self.assertEqual(json.dumps(self.backend.settings, sort_keys=True), before_settings)
                    self.assertEqual(self.backend.settings_path.read_bytes(), before_file)
                    self.assertEqual(self.backend.status(), before_status)
                    self.assertFalse(output.exists())

    def test_same_account_reconnect_rejects_old_generation_even_with_matching_selected_ids(self):
        account = make_account(self.root / "account", ("chat",))
        account_id = self.connect(account)
        selected_id = self.read("chat")[0]["id"]
        old_generation = self.backend.status()["source_generation"]
        output = self.root / "stale-generation-output"
        frozen = {"account_id": account_id, "source_generation": old_generation,
                  "domain": "chat", "scope": "selected", "selected_ids": [selected_id],
                  "output": str(output), "analysis": False}
        self.connect(account)
        generation = self.backend.status()["source_generation"]
        self.assertGreater(generation, old_generation)
        for reloaded in (False, True):
            if reloaded:
                read = self.wait_job(self.backend.start_job({"account_id": account_id, "source_generation": generation,
                                                           "action": "read", "domain": "chat"}))
                self.assertEqual(read["state"], "succeeded", read)
                self.assertIn(selected_id, [row["id"] for row in self.backend.list_items({"domain": "chat"})["items"]])
            before_job = self.backend.get_job()
            before_settings = self.backend.settings_path.read_bytes()
            # Zero is a valid integer token, but cannot refer to this live
            # connection. It must not be treated as an omitted generation.
            for stale in (old_generation, 0):
                for method, action in (("status", "read"), ("list", "read"),
                                       ("start_job", "read"), ("start_job", "export"), ("set_settings", "export")):
                    with self.subTest(reloaded=reloaded, generation=stale, method=method, action=action):
                        with self.assertRaises(desktop.BackendError) as caught:
                            self.backend.dispatch(method, {**frozen, "source_generation": stale, "action": action})
                        self.assertEqual(caught.exception.code, "stale_source")
                        self.assertEqual(self.backend.get_job(), before_job)
                        self.assertEqual(self.backend.settings_path.read_bytes(), before_settings)
                        self.assertFalse(output.exists())
        exported = self.wait_job(self.backend.start_job({**frozen, "source_generation": generation}))
        self.assertEqual(exported["state"], "succeeded", exported)
        self.assertEqual(exported["plan"]["source_generation"], generation)
        self.assertEqual(exported["source_generation"], generation)
        self.assertEqual(exported["plan"]["selected_ids"], [selected_id])
        manifest = json.loads((Path(exported["result"]["output"]) / "聊天/manifest.json").read_text("utf-8"))
        self.assertEqual(len(manifest["conversations"]), 1)

    def test_reconnect_clears_cached_source_before_proof_and_after_failure(self):
        account = make_account(self.root / "account", ("chat",))
        account_id = self.connect(account)
        self.read("chat")
        generation = self.backend.status()["source_generation"]
        entered, release = threading.Event(), threading.Event()

        def failed_proof(pid=None):
            entered.set()
            if not release.wait(5):
                raise RuntimeError("synthetic reconnect gate timed out")
            return None

        with mock.patch.object(engine.MomentsEngine, "detect_weixin", side_effect=failed_proof):
            reconnect = self.backend.connect({"account_id": account_id, "pid": 7613})
            try:
                self.assertTrue(entered.wait(5))
                status = self.backend.status({"account_id": account_id})
                self.assertFalse(status["connected"])
                self.assertGreater(status["source_generation"], generation)
                self.assertEqual(status["loaded_domains"], {})
                self.assertEqual(self.backend._records, {})
                rows = self.backend.list_items({"account_id": account_id, "domain": "chat"})
                self.assertEqual((rows["loaded"], rows["items"], rows["total"]), (False, [], 0))
                self.assertEqual(rows["source_generation"], status["source_generation"])
                before_job, before_settings = self.backend.get_job(), self.backend.settings_path.read_bytes()
                for stale, code in ((generation, "stale_source"), (True, "invalid_params")):
                    with self.subTest(source_generation=stale), self.assertRaises(desktop.BackendError) as caught:
                        self.backend.start_job({"account_id": account_id, "source_generation": stale,
                            "domain": "chat", "output": str(self.root / "changed-output"), "analysis": False})
                    self.assertEqual(caught.exception.code, code)
                    self.assertEqual(self.backend.get_job(), before_job)
                    self.assertEqual(self.backend.settings_path.read_bytes(), before_settings)
            finally:
                release.set()
            failed = self.wait_job(reconnect)
        self.assertEqual(failed["state"], "failed", failed)
        self.assertEqual(failed["error"]["code"], "wechat_not_running")
        self.assertFalse(self.backend.status()["connected"])
        self.assertEqual(self.backend.status()["loaded_domains"], {})
        self.assertEqual(self.backend._records, {})
        self.assertFalse(self.backend.list_items({"domain": "chat"})["loaded"])

    def test_queued_connect_retires_cache_before_its_runner_starts(self):
        for destination in ("same-account", "other-account"):
            with self.subTest(destination=destination):
                first = make_account(self.root / destination / "first", ("chat",))
                first_id = self.connect(first)
                selected_id = self.read("chat")[0]["id"]
                old_generation = self.backend.status()["source_generation"]
                old_service = self.backend._service
                old_cache = old_service.cache_dir
                target_id = first_id
                if destination == "other-account":
                    second = make_account(self.root / destination / "second", ("chat",))
                    target_id = self.backend._register_account(second)["id"]
                entered, release = threading.Event(), threading.Event()
                original = self.backend._execute_job

                def wait_before_runner(*args):
                    entered.set()
                    if not release.wait(15):
                        args[2].set()
                    return original(*args)

                output = self.root / ("rejected-queued-" + destination)
                before_settings = self.backend.settings_path.read_bytes()
                with mock.patch.object(self.backend, "_execute_job", side_effect=wait_before_runner):
                    queued = self.backend.connect({"account_id": target_id, "pid": 7613})
                    try:
                        self.assertTrue(entered.wait(5))
                        current = self.backend.get_job()
                        self.assertEqual((queued["state"], current["state"]), ("queued", "queued"))
                        accepted_generation = current["source_generation"]
                        self.assertGreater(accepted_generation, old_generation)
                        self.assertEqual(current["plan"]["source_generation"], accepted_generation)
                        self.assertEqual(current["account_id"], target_id)
                        self.assertIsNone(self.backend._binding)
                        self.assertEqual((self.backend._items, self.backend._records), ({}, {}))
                        # Resources remain owned until the worker gets to its
                        # cleanup step; they must already be inaccessible as a source.
                        self.assertIs(self.backend._service, old_service)
                        self.assertTrue(old_cache.is_dir())
                        for params in ({}, {"account_id": target_id},
                                       {"account_id": target_id, "source_generation": accepted_generation}):
                            status = self.backend.status(params)
                            self.assertEqual((status["account_id"], status["source_generation"]), (target_id, accepted_generation))
                            self.assertFalse(status["connected"])
                            self.assertEqual((status["pid"], status["loaded_domains"]), (0, {}))
                            rows = self.backend.list_items({**params, "domain": "chat"})
                            self.assertEqual((rows["account_id"], rows["source_generation"]), (target_id, accepted_generation))
                            self.assertEqual((rows["loaded"], rows["items"], rows["total"]), (False, [], 0))
                        tokens = ((old_generation, "stale_source"), (0, "stale_source"),
                                  (None, "invalid_params"), (True, "invalid_params"),
                                  (float(accepted_generation), "invalid_params"))
                        for generation, code in tokens:
                            for method, action in (("status", "read"), ("list", "read"),
                                                   ("start_job", "read"), ("start_job", "export"), ("set_settings", "export")):
                                with self.subTest(generation=generation, method=method, action=action):
                                    with self.assertRaises(desktop.BackendError) as caught:
                                        self.backend.dispatch(method, {
                                            "account_id": target_id, "source_generation": generation,
                                            "domain": "chat", "action": action, "scope": "selected",
                                            "selected_ids": [selected_id], "output": str(output), "analysis": False,
                                        })
                                    self.assertEqual(caught.exception.code, code)
                                    self.assertEqual(self.backend.get_job(), current)
                                    self.assertEqual(self.backend.settings_path.read_bytes(), before_settings)
                                    self.assertFalse(output.exists())
                        if target_id != first_id:
                            for method in ("status", "list"):
                                with self.assertRaises(desktop.BackendError) as caught:
                                    self.backend.dispatch(method, {"account_id": first_id, "domain": "chat"})
                                self.assertEqual(caught.exception.code, "stale_account")
                    finally:
                        release.set()
                    completed = self.wait_job(queued)
                self.assertEqual(completed["state"], "succeeded", completed)
                self.assertEqual(completed["account_id"], target_id)
                self.assertGreater(completed["source_generation"], accepted_generation)
                self.assertFalse(old_cache.exists())
                status = self.backend.status({"account_id": target_id})
                self.assertTrue(status["connected"])
                self.assertEqual(status["loaded_domains"], {})
                self.assertFalse(self.backend.list_items({"domain": "chat"})["loaded"])
        self.key_scan.assert_not_called()
        self.network.assert_not_called()

    def test_status_and_list_reject_other_captured_account_without_exposing_its_rows(self):
        first_id = self.connect(make_account(self.root / "first", ("chat",)))
        self.read("chat")
        second = make_account(self.root / "second", ("chat",))
        second_id = self.connect(second)
        self.read("chat")
        before = self.backend.status()
        before_file = self.backend.settings_path.read_bytes()
        generation = before["source_generation"]
        for method in ("status", "list", "set_settings"):
            with self.subTest(method=method), self.assertRaises(desktop.BackendError) as caught:
                self.backend.dispatch(method, {"account_id": first_id, "source_generation": generation, "domain": "chat",
                                               "output": str(self.root / "wrong-account-output"), "analysis": False})
            self.assertEqual(caught.exception.code, "stale_account")
            self.assertEqual(self.backend.status(), before)
            self.assertEqual(self.backend.settings_path.read_bytes(), before_file)
        status = self.backend.status({"account_id": second_id, "source_generation": generation})
        self.assertEqual(status["account_id"], status["account"]["id"])
        self.assertEqual(status["account_id"], second_id)
        rows = self.backend.list_items({"account_id": second_id, "source_generation": generation, "domain": "chat"})
        self.assertEqual((rows["account_id"], rows["source_generation"]), (second_id, generation))
        self.assertTrue(rows["loaded"])

    def test_loaded_empty_list_remains_loaded_for_its_source_generation(self):
        account = make_account(self.root / "empty", ())
        messages = account / "db_storage/message"
        messages.mkdir()
        make_shard(messages / "message_0.db", [], {})
        account_id = self.connect(account)
        generation = self.backend.status()["source_generation"]
        self.assertEqual(self.read("chat"), [])
        status = self.backend.status({"account_id": account_id, "source_generation": generation})
        self.assertEqual(status["loaded_domains"], {"chat": 0})
        for _ in range(2):
            rows = self.backend.list_items({"account_id": account_id, "source_generation": generation, "domain": "chat"})
            self.assertEqual((rows["loaded"], rows["items"], rows["total"]), (True, [], 0))
            self.assertEqual(rows["source_generation"], generation)

    def test_selected_account_and_binding_must_match_even_without_request_id(self):
        self.connect(make_account(self.root / "bound", ("chat",)))
        other = self.backend._register_account(make_account(self.root / "selected", ("chat",)))
        # Simulate an inconsistent source snapshot; never accept the implicit
        # account fallback as authority to read the still-bound old account.
        self.backend._selected_account_id = other["id"]
        for values in ({}, {"account_id": other["id"]}):
            with self.subTest(explicit=bool(values)), self.assertRaises(desktop.BackendError) as caught:
                self.backend.start_job({"action": "read", "domain": "chat", **values})
            self.assertEqual(caught.exception.code, "source_changed")
        self.assertEqual(self.backend.status()["loaded_domains"], {})

    def test_running_plan_freezes_selection_account_pid_and_output(self):
        account = make_account(self.root / "account", ("chat",))
        account_id = self.connect(account)
        rows = self.read("chat")
        first, second = desktop._item_id("chat", "peer_a"), desktop._item_id("chat", "peer_b")
        self.assertLessEqual({first, second}, {row["id"] for row in rows})
        other = self.backend._register_account(make_account(self.root / "other", ("chat",)))
        entered, release = threading.Event(), threading.Event()
        original = self.backend._export_domain
        plans = []

        def held(plan, stage, cancel):
            plans.append(plan)
            entered.set()
            if not release.wait(5):
                raise RuntimeError("test gate timed out")
            return original(plan, stage, cancel)

        generation = self.backend.status()["source_generation"]
        params = {"account_id": account_id, "source_generation": generation, "domain": "chat", "scope": "selected",
                  "selected_ids": [first], "output": str(self.root / "exports"), "analysis": True}
        with mock.patch.object(self.backend, "_export_domain", side_effect=held):
            job = self.backend.dispatch("start_job", params)
            try:
                self.assertTrue(entered.wait(5))
                params["account_id"] = other["id"]
                params["selected_ids"][:] = [second]
                params["output"] = str(self.root / "changed")
                params["analysis"] = False
                params["source_generation"] = generation + 1
                self.backend.set_settings({"output": str(self.root / "changed"), "analysis": False})
                for method, values in (("select_account", {"account_id": other["id"]}),
                                       ("start_job", {"domain": "moments", "action": "read"})):
                    with self.assertRaises(desktop.BackendError) as caught:
                        self.backend.dispatch(method, values)
                    self.assertEqual(caught.exception.code, "busy")
            finally:
                release.set()
            job = self.wait_job(job)
        self.assertEqual(job["state"], "succeeded", job)
        self.assertEqual(plans[0].selected_ids, (first,))
        self.assertEqual(plans[0].account_id, account_id)
        self.assertEqual(job["plan"]["account_id"], account_id)
        self.assertEqual(job["plan"]["source_generation"], generation)
        self.assertEqual(job["source_generation"], generation)
        self.assertEqual(plans[0].generation, generation)
        self.assertTrue(job["plan"]["analysis"])
        self.assertTrue(plans[0].analysis)
        self.assertFalse(self.backend.describe()["settings"]["analysis"])
        self.assertEqual(plans[0].pid, 7613)
        self.assertEqual(plans[0].account_path, str(account))
        product = Path(job["result"]["output"])
        self.assertTrue(product.is_relative_to(self.root / "exports"))
        manifest = json.loads((product / "聊天" / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual([r["username"] for r in manifest["conversations"]], ["peer_a"])
        self.assertEqual(self.assert_analysis_product(product, account_id, "chat")["counts"]["records"], 2)

    def test_real_cancellation_and_failed_swap_preserve_previous_product(self):
        self.connect(make_account(self.root / "account", ("chat",)))
        first = self.export()
        self.assertEqual(first["state"], "succeeded", first)
        product = Path(first["result"]["output"])
        previous = file_contents(product)
        progress = self.backend._progress

        def cancel_progress(completed, total):
            self.backend.cancel()
            progress(completed, total)

        with mock.patch.object(self.backend, "_progress", side_effect=cancel_progress):
            cancelled = self.export()
        self.assertEqual(cancelled["state"], "cancelled", cancelled)
        self.assertEqual(file_contents(product), previous)
        rename = Path.rename

        def fail_new_version(path, target):
            if path.name.startswith(".prepare-") and Path(target) == product:
                raise PermissionError("synthetic locked destination; secret-path")
            return rename(path, target)

        with mock.patch.object(Path, "rename", new=fail_new_version):
            failed = self.export()
        self.assertEqual(failed["state"], "failed", failed)
        self.assertEqual(failed["error"]["code"], "permission_denied")
        self.assertEqual(file_contents(product), previous)
        self.assertFalse(list(product.parent.glob(".prepare-*")))
        self.assertFalse(list(product.parent.glob(".previous-*")))
        self.assertNotIn("secret-path", json.dumps(self.events))

    def test_recovery_restores_previous_directory_before_any_new_export(self):
        account_id = self.connect(make_account(self.root / "account", ("chat",)))
        job = self.export()
        product = Path(job["result"]["output"])
        previous = file_contents(product)
        root = product.parent
        stage, backup = root / (".prepare-" + uuid.uuid4().hex), root / (".previous-" + uuid.uuid4().hex)
        shutil.copytree(product, stage)
        (stage / "index.html").write_text("unpublished", encoding="utf-8")
        product.rename(backup)
        journal = root / (".publish-" + desktop._identity(product.name) + ".json")
        desktop._atomic_json(journal, {"account_id": account_id, "destination": product.name,
                                     "stage": stage.name, "backup": backup.name})
        with self.backend._archive_lock(root, account_id):
            self.backend._recover_products(root, account_id)
        self.assertEqual(file_contents(product), previous)
        self.assertFalse(stage.exists())
        self.assertFalse(backup.exists())
        self.assertFalse(journal.exists())

    def test_recovery_refuses_unknown_product_and_preserves_every_directory(self):
        for product_name in ("unrelated-user-folder", desktop.DOMAIN_TITLES["chat"]):
            with self.subTest(product_name=product_name):
                root = self.root / ("restore-" + uuid.uuid4().hex)
                root.mkdir()
                desktop._atomic_json(root / desktop.OWNER_FILE, {"account_id": "a", "demo": False})
                destination = root / product_name
                destination.mkdir()
                (destination / "keep.txt").write_text("keep", encoding="utf-8")
                stage, backup = root / (".prepare-" + uuid.uuid4().hex), root / (".previous-" + uuid.uuid4().hex)
                stage.mkdir()
                backup.mkdir()
                (backup / "foreign.txt").write_text("unmarked user directory", encoding="utf-8")
                if product_name == desktop.DOMAIN_TITLES["chat"]:
                    for owned in (destination, stage):
                        desktop._atomic_json(owned / desktop.PRODUCT_FILE,
                                             {"account_id": "a", "domain": "chat", "format": "html", "demo": False})
                journal = root / (".publish-" + desktop._identity(destination.name) + ".json")
                desktop._atomic_json(journal, {"account_id": "a", "destination": destination.name,
                                             "stage": stage.name, "backup": backup.name})
                before = file_contents(root)
                with self.assertRaises(desktop.BackendError) as caught:
                    self.backend._recover_products(root, "a")
                self.assertEqual(caught.exception.code, "invalid_publish_state")
                self.assertEqual(file_contents(root), before)
                self.assertTrue(all(p.exists() for p in (destination, stage, backup, journal)))

    def test_partial_backup_cleanup_restores_marker_and_next_export_recovers(self):
        account_id = self.connect(make_account(self.root / "account", ("chat",)))
        first = self.export()
        self.assertEqual(first["state"], "succeeded", first)
        product = Path(first["result"]["output"])
        foreign = product.parent / (".previous-" + uuid.uuid4().hex)
        foreign.mkdir()
        (foreign / "keep.txt").write_text("unmarked directory without a journal", encoding="utf-8")
        previous_marker = json.loads((product / desktop.PRODUCT_FILE).read_text(encoding="utf-8"))
        failed_backups = []
        remove = desktop.shutil.rmtree

        def partial_cleanup(path, *args, **kwargs):
            path = Path(path)
            if path.name.startswith(".previous-"):
                (path / desktop.PRODUCT_FILE).unlink()
                failed_backups.append(path)
                raise PermissionError("synthetic in-use file after marker deletion")
            return remove(path, *args, **kwargs)

        with mock.patch.object(desktop.shutil, "rmtree", side_effect=partial_cleanup):
            published = self.export()
        self.assertEqual(published["state"], "succeeded", published)
        self.assertEqual(len(failed_backups), 1)
        backup = failed_backups[0]
        self.assertEqual(json.loads((backup / desktop.PRODUCT_FILE).read_text(encoding="utf-8")), previous_marker)
        self.assertTrue(list(product.parent.glob(".publish-*.json")))
        self.assertTrue(self.backend.open_archive_info({"job_id": published["id"], "account_id": account_id})["exists"])
        recovered = self.export()
        self.assertEqual(recovered["state"], "succeeded", recovered)
        self.assertFalse(backup.exists())
        self.assertFalse(list(product.parent.glob(".publish-*.json")))
        self.assertFalse(list(product.parent.glob(".prepare-*")))
        self.assertEqual((foreign / "keep.txt").read_text(encoding="utf-8"), "unmarked directory without a journal")

    def test_published_product_remains_openable_if_history_or_index_fails(self):
        self.connect(make_account(self.root / "account", ("chat",)))
        for method, code in (("_record_export", "history_write_failed"), ("_write_account_page", "archive_index_failed")):
            with self.subTest(method=method), mock.patch.object(self.backend, method, side_effect=OSError("secret-path")):
                job = self.export()
            self.assertEqual(job["state"], "partial", job)
            self.assertIn(code, [warning["code"] for warning in job["result"]["warnings"]])
            archive = self.backend.open_archive_info({"job_id": job["id"]})
            self.assertTrue(archive["exists"])
            self.assertTrue(Path(archive["html_path"]).is_file())
            self.assertNotIn("secret-path", json.dumps(job))

    def test_connect_failure_and_late_cancel_release_bound_session(self):
        account = make_account(self.root / "account", ("chat",))
        identifier = self.backend._register_account(account)["id"]
        with mock.patch.object(desktop, "_atomic_json", side_effect=PermissionError("secret settings path")):
            job = self.wait_job(self.backend.connect({"account_id": identifier, "pid": 7613}))
        self.assertEqual(job["state"], "failed", job)
        self.assertFalse(self.backend.status()["connected"])
        sessions = self.backend.data_dir / "desktop-cache" / "decrypt-sessions"
        self.assertFalse(list(sessions.glob("session-*")))
        original = self.backend._run_connect

        def late_cancel(plan, cancel):
            result = original(plan, cancel)
            cancel.set()
            return result

        with mock.patch.object(self.backend, "_run_connect", side_effect=late_cancel):
            job = self.wait_job(self.backend.connect({"account_id": identifier, "pid": 7613}))
        self.assertEqual(job["state"], "cancelled", job)
        self.assertFalse(self.backend.status()["connected"])
        self.assertFalse(list(sessions.glob("session-*")))

    def test_frozen_helper_uses_user_data_and_does_not_write_install_directory(self):
        account = make_account(self.root / "account", ("chat",))
        install = self.root / "Program Files" / "MomentsArchive" / "backend"
        install.mkdir(parents=True)
        local = self.root / "user" / "AppData" / "Local"
        with (mock.patch.object(sys, "frozen", True, create=True),
              mock.patch.object(sys, "executable", str(install / "MomentsBackend.exe")),
              mock.patch.object(sys, "_MEIPASS", str(install / "_internal"), create=True),
              mock.patch.dict(os.environ, {"LOCALAPPDATA": str(local)}),
              mock.patch.object(Path, "home", return_value=self.root / "user"),
              mock.patch("decrypt_service._default_cache_root", side_effect=AssertionError("install cache forbidden"))):
            backend = desktop.DesktopBackend()
            self.addCleanup(backend.shutdown)
            self.connect(account, backend)
            cache = backend._service.cache_dir
            session = backend._service_root
            self.assertTrue(cache.is_relative_to(local / "MomentsArchive"))
            self.assertTrue(backend.settings_path.is_file())
            self.assertEqual(backend.default_output, str(self.root / "user" / "Documents" / "微信归档"))
            self.read("chat", backend)
            backend.shutdown()
            self.assertFalse(session.exists())
            legacy_output = self.root / "user" / "Documents" / "朋友圈归档"
            saved_settings = desktop._read_json(backend.settings_path)
            saved_settings["output"] = str(legacy_output)
            desktop._atomic_json(backend.settings_path, saved_settings)
            persisted_settings = backend.settings_path.read_bytes()
            restored = desktop.DesktopBackend()
            self.addCleanup(restored.shutdown)
            self.assertEqual(restored.default_output, str(self.root / "user" / "Documents" / "微信归档"))
            self.assertEqual(restored.describe()["settings"]["output"], str(legacy_output))
            self.assertEqual(restored.settings_path, backend.settings_path)
            self.assertEqual(restored.settings_path.read_bytes(), persisted_settings)
            restored.shutdown()
            self.assertEqual(file_contents(install), {})

    def test_shared_data_directory_keeps_live_sessions_and_sweeps_dead_owned_session(self):
        account = make_account(self.root / "account", ("chat",))
        self.connect(account)
        first = self.backend._service_root
        dead = first.parent / ("session-4321-" + uuid.uuid4().hex)
        dead.mkdir()
        desktop._atomic_json(dead / "owner.json", {"kind": "moments-desktop-decrypt", "pid": 4321})
        (dead / "stale.sqlite").write_bytes(b"synthetic stale snapshot")
        unrelated = first.parent / ("session-4321-" + uuid.uuid4().hex)
        unrelated.mkdir()
        (unrelated / "keep.txt").write_text("no ownership marker", encoding="utf-8")
        backend = desktop.DesktopBackend(data_dir=self.backend.data_dir)
        self.addCleanup(backend.shutdown)
        with mock.patch("decrypt_service._process_alive", side_effect=lambda pid: pid != 4321):
            self.connect(account, backend)
        self.assertNotEqual(first, backend._service_root)
        self.assertTrue(first.is_dir())
        self.assertFalse(dead.exists())
        self.assertTrue((unrelated / "keep.txt").is_file())
        self.backend.disconnect()
        self.assertFalse(first.exists())
        self.assertTrue(backend._service.cache_dir.is_dir())
        self.assertEqual(len(self.read("chat", backend)), 2)

    def test_dead_process_sns_snapshots_are_swept_and_live_sessions_are_preserved(self):
        account = make_account(self.root / "crashed-account", ("moments",))
        state = self.root / "shared-moments-state"
        script = textwrap.dedent("""
            import os
            from pathlib import Path
            import sys
            import time
            from unittest import mock
            sys.path.insert(0, str(Path.cwd() / 'backend'))
            import desktop_backend as desktop
            import engine

            def done(backend, job):
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    job = backend.get_job({'job_id': job['id']})
                    if job['state'] in desktop.FINAL_STATES:
                        assert job['state'] == 'succeeded', job.get('error')
                        return
                    backend._thread.join(0.05)
                raise AssertionError('synthetic child job timed out')

            with (mock.patch.object(engine.MomentsEngine, 'detect_weixin', return_value={
                        'pid': 7613, 'version': 'synthetic', 'hook_supported': False}),
                  mock.patch('sns_snapshot.find_sns_key', side_effect=AssertionError('no live key scan')),
                  mock.patch('batch_sns_export.urlopen', side_effect=AssertionError('no network'))):
                backend = desktop.DesktopBackend(data_dir=Path(sys.argv[2]))
                account_id = backend._register_account(Path(sys.argv[1]))['id']
                done(backend, backend.connect({'account_id': account_id, 'pid': 7613}))
                done(backend, backend.start_job({'account_id': account_id, 'action': 'read', 'domain': 'moments'}))
                assert backend._engine.snapshot_path.is_file()
                # Bypass shutdown and TemporaryDirectory finalizers to leave
                # the exact plaintext/cache layout of a terminated helper.
                os._exit(0)
        """)
        child = subprocess.run([sys.executable, "-B", "-c", script, str(account), str(state)], cwd=APP_DIR,
                               capture_output=True, text=True, encoding="utf-8", timeout=15,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.assertEqual(child.returncode, 0, child.stderr)
        sessions = state / "desktop-cache" / "decrypt-sessions"
        dead_sessions = list(sessions.glob("session-*"))
        self.assertEqual(len(dead_sessions), 1)
        dead = dead_sessions[0]
        snapshot = next(dead.glob("moments-session-*/sns.sqlite"))
        self.assertEqual(snapshot.read_bytes()[:16], b"SQLite format 3\x00")
        owner = json.loads((dead / "owner.json").read_text(encoding="utf-8"))
        from decrypt_service import _process_alive
        self.assertFalse(_process_alive(owner["pid"]))

        backend = desktop.DesktopBackend(data_dir=state)
        self.addCleanup(backend.shutdown)
        self.connect(account, backend)
        self.assertFalse(dead.exists())
        self.read("moments", backend)
        live = backend._service_root
        first_snapshot = backend._engine.snapshot_path
        self.assertTrue(first_snapshot.is_relative_to(live))
        self.read("moments", backend)
        self.assertFalse(first_snapshot.exists())
        current_snapshot = backend._engine.snapshot_path
        self.assertTrue(current_snapshot.is_file())
        self.assertTrue(current_snapshot.is_relative_to(live))
        other = desktop.DesktopBackend(data_dir=state)
        self.addCleanup(other.shutdown)
        self.connect(account, other)
        self.assertTrue(current_snapshot.is_file())
        backend.disconnect()
        self.assertFalse(live.exists())
        self.assertTrue(other._service.cache_dir.is_dir())

    def test_summary_metrics_excludes_unknown_keys_and_invalid_numeric_values(self):
        cases = {
            "moments": ({"albums": 1, "posts": 1.5, "media": -1, "unknown": 900}, {"albums": 1}),
            "chat": ({"conversations": True, "messages": 4, "decode_errors": "2", "selected": 8}, {"messages": 4}),
            "contacts": ({"contacts": None, "groups": 0, "officials": 2, "members": 10}, {"groups": 0, "officials": 2}),
            "favorites": ({"items": 3, "exported": 2, "placeholder": 0.0, "out_dir": "private"}, {"items": 3, "exported": 2}),
            "media": ({"images_total": 2, "images_exported": 1, "files_total": True,
                       "videos_exported": -1, "bytes": 1000}, {"images_total": 2, "images_exported": 1}),
        }
        for domain, (source, expected) in cases.items():
            with self.subTest(domain=domain):
                self.assert_summary_counts({"summary_metrics": desktop._summary_metrics(domain, source)}, {domain: expected})
        self.assertEqual(desktop._summary_metrics("unrecognized", {"items": 5}), [])
        for invalid in (None, [], "private", 1):
            self.assertEqual(desktop._summary_metrics("chat", invalid), [])

    def test_full_summary_matches_published_files_and_progress_with_or_without_analysis(self):
        self.connect(make_account(self.root / "account"))
        expected = {
            "moments": {"albums": 1, "posts": 1, "media": 0},
            "chat": {"conversations": 2, "messages": 3, "decode_errors": 0},
        }
        for enabled in (False, True):
            with self.subTest(analysis=enabled):
                job = self.export("full", analysis=enabled, output=str(self.root / ("full-" + str(enabled))))
                self.assertEqual(job["state"], "succeeded", job)
                result = job["result"]
                self.assertEqual(result["counts"], {"domains": 2})
                self.assert_summary_counts(result, expected)
                for text in ("已保存 2/2", "1 个相册", "1 条动态", "2 个会话", "3 条消息"):
                    self.assertIn(text, result["summary"])
                published = {row["domain"]: Path(row["output"]) for row in result["domain_results"]}
                for row in result["domain_results"]:
                    self.assert_summary_counts(row, {row["domain"]: expected[row["domain"]]})
                    self.assertTrue(Path(row["html_path"]).is_file())
                albums = list((published["moments"] / "albums").iterdir())
                self.assertEqual(len(albums), 1)
                posts = json.loads((albums[0] / "manifest.json").read_text("utf-8"))["posts"]
                self.assertEqual(len(posts), expected["moments"]["posts"])
                self.assertTrue((albums[0] / "其他记录/index.html").is_file())
                conversations = json.loads((published["chat"] / "聊天/manifest.json").read_text("utf-8"))["conversations"]
                self.assertEqual(len(conversations), expected["chat"]["conversations"])
                self.assertEqual(sum(len((published["chat"] / "聊天" / row["data"]).read_text("utf-8").splitlines())
                                     for row in conversations), expected["chat"]["messages"])
                if enabled:
                    # The separate "other records" row belongs to the dataset,
                    # not to the ordinary Moments-post count in this summary.
                    self.assert_moments_without_analysis(published["moments"])
                else:
                    for path in [Path(result["output"]), *published.values()]:
                        self.assertFalse((path / "data").exists())
                        self.assertFalse((path / "analysis.html").exists())
                progress = [event["data"]["result"] for event in self.events
                            if event["data"]["id"] == job["id"] and (event["data"].get("result") or {}).get("domain_results")]
                self.assertTrue(any(0 < row["counts"]["domains"] < 2 for row in progress))
                for checkpoint in progress:
                    saved = {row["domain"] for row in checkpoint["domain_results"] if row["state"] in {"succeeded", "partial"}}
                    self.assertEqual(checkpoint["counts"], {"domains": len(saved)})
                    self.assert_summary_counts(checkpoint, {domain: expected[domain] for domain in saved})
        self.key_scan.assert_not_called()
        self.network.assert_not_called()

    def test_full_summary_keeps_decode_counts_and_warning_without_analysis(self):
        import chat_export
        account = make_account(self.root / "account", ("moments", "chat"))
        damaged = chat_export.ZSTD_MAGIC + b"synthetic-private-payload\xff"
        make_shard(account / "db_storage/message/message_1.db", ["peer_a"],
                   {"peer_a": [(99, 1, 3, "peer_a", 1613721000, damaged, 4)]})
        self.connect(account)
        job = self.export("full", analysis=False)
        self.assertEqual(job["state"], "partial", job)
        result = job["result"]
        self.assertEqual(result["counts"], {"domains": 2})
        self.assert_summary_counts(result, {
            "chat": {"conversations": 2, "messages": 4, "decode_errors": 1},
            "moments": {"albums": 1, "posts": 1, "media": 0},
        })
        self.assertEqual({row["domain"]: row["state"] for row in result["domain_results"]},
                         {"moments": "succeeded", "chat": "partial"})
        self.assertTrue(any(warning["code"] == "message_decode_error" for warning in result["warnings"]))
        self.assertIn("聊天记录", next(warning["message"] for warning in result["warnings"] if warning["code"] == "message_decode_error"))
        self.assertNotIn("synthetic-private-payload", json.dumps({"job": job, "events": self.events}))
        for path in [Path(result["output"]), *(Path(row["output"]) for row in result["domain_results"])]:
            self.assertFalse((path / "data").exists())
            self.assertFalse((path / "analysis.html").exists())

    def test_cancelled_full_summary_counts_only_products_published_this_run(self):
        account = make_account(self.root / "account", ("moments", "chat"))
        account_id = self.connect(account)
        previous = self.export("full")
        self.assertEqual(previous["state"], "succeeded", previous)
        root = Path(previous["result"]["output"])
        old_data, old_page = file_contents(root / "data"), (root / "analysis.html").read_bytes()
        old_moments = file_contents(root / "朋友圈")
        make_shard(account / "db_storage/message/message_1.db", ["peer_a"],
                   {"peer_a": [(13, 1, 3, "peer_a", 1613721000, "本轮已发布新消息", 0)]})
        original = self.backend._export_product
        started = []

        def cancel_before_moments(plan, account_root, cancel):
            started.append(plan.domain)
            if plan.domain == "moments":
                self.backend.cancel()
                desktop._check_cancel(cancel)
            return original(plan, account_root, cancel)

        with mock.patch.object(self.backend, "_export_product", side_effect=cancel_before_moments):
            job = self.export("full", scope="selected", selected_ids=["chat", "moments"])
        self.assertEqual(job["state"], "cancelled", job)
        self.assertEqual(started, ["chat", "moments"])
        result = job["result"]
        self.assertEqual(result["counts"], {"domains": 1})
        self.assert_summary_counts(result, {"chat": {"conversations": 2, "messages": 4, "decode_errors": 0}})
        self.assertIn("已停止", result["summary"])
        self.assertIn("已保存 1/2", result["summary"])
        self.assertEqual([row["domain"] for row in result["domain_results"]], ["chat"])
        self.assertEqual(len(dataset_rows(root / "聊天记录", "records")), 4)
        self.assertEqual(file_contents(root / "朋友圈"), old_moments)
        self.assertEqual(file_contents(root / "data"), old_data)
        self.assertEqual((root / "analysis.html").read_bytes(), old_page)
        self.assertEqual(analysis_export.check_dataset(root, account_id=account_id, domain="full")["counts"]["records"], 3)
        self.assertTrue(Path(result["html_path"]).is_file())
        self.assertFalse((root / ".desktop-write.lock").exists())

    def test_full_export_reports_partial_and_keeps_successful_domains(self):
        account = make_account(self.root / "account", ("moments", "chat"))
        account_id = self.connect(account)
        previous = self.export("full")
        self.assertEqual(previous["state"], "succeeded", previous)
        root = Path(previous["result"]["output"])
        old_moments = file_contents(root / "朋友圈")
        make_shard(account / "db_storage/message/message_1.db", ["peer_a"],
                   {"peer_a": [(13, 1, 3, "peer_a", 1613721000, "成功域新增消息", 0)]})
        original = self.backend._export_domain

        def fail_moments(plan, stage, cancel):
            if plan.domain == "moments":
                raise sqlite3.DatabaseError("SELECT secret-body FROM decrypted-secret.sqlite")
            return original(plan, stage, cancel)

        with mock.patch.object(self.backend, "_export_domain", side_effect=fail_moments):
            job = self.export("full")
        self.assertEqual(job["state"], "partial", job)
        results = {item["domain"]: item for item in job["result"]["domain_results"]}
        self.assertEqual(results["chat"]["state"], "succeeded")
        self.assertEqual(results["moments"]["state"], "failed")
        self.assertEqual(job["result"]["counts"], {"domains": 1})
        self.assert_summary_counts(job["result"], {"chat": {"conversations": 2, "messages": 4, "decode_errors": 0}})
        self.assertTrue(any(warning["code"] == "domain_export_failed" for warning in job["result"]["warnings"]))
        self.assertEqual(file_contents(root / "朋友圈"), old_moments)
        self.assertEqual(set(analysis_export.check_dataset(root, account_id=account_id, domain="full")["covered_domains"]),
                         {"chat"})
        self.assertTrue(Path(results["chat"]["html_path"]).is_file())
        self.assertNotIn("secret", json.dumps(job))
        self.assertTrue(self.backend.open_archive_info({"domain": "full"})["exists"])

    def test_two_accounts_use_separate_products_under_same_output(self):
        account_a = make_account(self.root / "account-a", ("chat",))
        account_b = make_account(self.root / "account-b", ("chat",))
        self.connect(account_a)
        first = self.export()
        first_path = Path(first["result"]["output"])
        original = file_contents(first_path)
        self.connect(account_b)
        second = self.export()
        second_path = Path(second["result"]["output"])
        self.assertNotEqual(first_path, second_path)
        self.assertEqual(first_path.parent.parent, second_path.parent.parent)
        self.assertEqual(file_contents(first_path), original)

    def test_open_archive_validates_captured_account_and_still_works_offline(self):
        first_id = self.connect(make_account(self.root / "account-a", ("chat",)))
        first = self.export()
        self.assertEqual(first["state"], "succeeded", first)
        second_id = self.backend._register_account(make_account(self.root / "account-b", ("chat",)))["id"]
        self.backend.select_account({"account_id": second_id})
        for params in ({"account_id": first_id, "domain": "chat"},
                       {"account_id": first_id, "job_id": first["id"]},
                       {"account_id": second_id, "job_id": first["id"]}):
            with self.subTest(params=params), self.assertRaises(desktop.BackendError) as caught:
                self.backend.open_archive_info(params)
            self.assertEqual(caught.exception.code, "stale_account")
        self.assertFalse(self.backend.open_archive_info({"account_id": second_id, "domain": "chat"})["exists"])
        self.backend.select_account({"account_id": first_id})
        self.assertFalse(self.backend.status()["connected"])
        for params in ({"account_id": first_id, "domain": "chat"}, {"account_id": first_id, "job_id": first["id"]}):
            location = self.backend.open_archive_info(params)
            self.assertTrue(location["exists"])
            self.assertEqual(location["path"], first["result"]["output"])

    def test_account_output_symlink_cannot_escape_selected_directory(self):
        identifier = self.connect(make_account(self.root / "account", ("chat",)))
        output = self.root / "exports"
        group = output / "账号归档_"
        group.mkdir(parents=True)
        outside = self.root / "outside"
        outside.mkdir()
        link = group / desktop._identity(identifier)
        try:
            os.symlink(outside, link, target_is_directory=True)
        except OSError as error:
            self.skipTest("directory symlinks unavailable: " + type(error).__name__)
        self.addCleanup(lambda: link.unlink(missing_ok=True))
        job = self.export()
        self.assertEqual(job["state"], "failed", job)
        self.assertEqual(job["error"]["code"], "unsafe_archive")
        self.assertEqual(list(outside.iterdir()), [])

    def test_raw_engine_payload_never_appears_in_public_events(self):
        backend = self.new_backend(demo=True, event_sink=self.events.append)
        self.wait_job(backend.connect({"account_id": "demo-personal"}), backend)
        secret = "raw-key SELECT body FROM C:/decrypted/secret.sqlite"
        for event in ({"type": "log", "message": secret}, {"type": "error", "message": secret},
                      {"type": "phase", "phase": "download", "message": secret, "db": secret},
                      {"type": "progress", "current": 1, "total": 2, "message": secret},
                      {"type": "complete", "report": {"posts": [{"content": secret}]}}):
            backend._engine_event(event)
        self.assertNotIn(secret, json.dumps(self.events))
        self.assertEqual(backend.get_job()["phase"], "download")

    def test_real_watcher_holds_lock_updates_counts_and_stops_cleanly(self):
        account = make_account(self.root / "account", ("moments",))
        identifier = self.connect(account)
        rows = self.read("moments")
        updated = threading.Event()

        def sink(event):
            self.events.append(event)
            result = event["data"].get("result") or {}
            if result.get("counts", {}).get("posts") == 2:
                updated.set()

        self.backend._sink = sink
        original = self.backend._moments
        changed = False

        def new_data_before_watch(plan, cancel, refresh=False):
            nonlocal changed
            if self.backend._watch_output is not None and not changed:
                changed = True
                with closing(sqlite3.connect(account / "db_storage" / "sns" / "sns.db")) as connection:
                    connection.execute("INSERT INTO SnsTimeLine(tid,user_name,content) VALUES(4,'selected_account',?)",
                                       (synthetic_content(tid=4, media=0),))
                    connection.commit()
            return original(plan, cancel, refresh)

        with mock.patch.object(self.backend, "_moments", side_effect=new_data_before_watch):
            job = self.backend.start_job({"domain": "moments", "scope": "selected", "selected_ids": [rows[0]["id"]],
                                          "watch": True, "output": str(self.root / "exports")})
            try:
                self.assertTrue(updated.wait(10), self.backend.get_job())
                result = self.backend.get_job()["result"]
                product = Path(result["output"])
                with self.assertRaises(desktop.BackendError) as caught:
                    with self.backend._archive_lock(product.parent, identifier):
                        pass
                self.assertEqual(caught.exception.code, "archive_busy")
                metadata = json.loads((product / desktop.PRODUCT_FILE).read_text(encoding="utf-8"))
                self.assertEqual(metadata["counts"]["posts"], 2)
            finally:
                self.backend.cancel()
            job = self.wait_job(job)
        self.assertEqual(job["state"], "cancelled", job)
        self.assertEqual(job["result"]["counts"]["posts"], 2)
        self.assert_summary_counts(job["result"], {"moments": {"albums": 1, "posts": 2, "media": 0}})
        self.assert_moments_without_analysis(product)
        self.assertEqual({row["id"] for row in json.loads((product / "manifest.json").read_text("utf-8"))["posts"]}, {"1", "4"})
        self.assertTrue(self.backend.describe()["settings"]["analysis"])
        self.assertFalse((product.parent / ".desktop-write.lock").exists())
        self.assertTrue(Path(job["result"]["html_path"]).is_file())
        self.backend.shutdown()
        self.assertFalse(list((self.backend.data_dir / "desktop-cache").glob("moments-session-*")))

    def test_terminal_event_can_launch_next_watcher_without_old_thread_resetting_it(self):
        backend = self.new_backend(demo=True)
        with mock.patch.object(backend, "_demo_pause", side_effect=desktop._check_cancel):
            self.wait_job(backend.connect({"account_id": "demo-personal"}), backend)
            rows = self.read("moments", backend)
            watching, delivered = threading.Event(), threading.Event()
            launched = []

            def sink(event):
                data = event["data"]
                if data["kind"] == "read" and data["state"] == "succeeded" and not launched:
                    launched.append(backend.start_job({"domain": "moments", "scope": "selected",
                        "selected_ids": [rows[0]["id"]], "watch": True, "output": str(self.root / "demo-export")}))
                    watching.wait(5)
                    delivered.set()
                elif data["kind"] == "export" and data["phase"] == "watching":
                    watching.set()

            backend._sink = sink
            with backend._lock:
                backend.start_job({"action": "read", "domain": "moments"})
                old_thread = backend._thread
            try:
                self.assertTrue(delivered.wait(6))
                old_thread.join(timeout=1)
                self.assertTrue(watching.is_set())
                self.assertIsNotNone(backend._watch_output)
                self.assertIsNotNone(backend._watch_plan)
            finally:
                backend.cancel()
            self.assertEqual(self.wait_job(launched[0], backend)["state"], "cancelled")

    def test_legacy_archive_can_open_without_connecting(self):
        account = make_account(self.root / "account", ("chat",))
        self.backend._register_account(account)
        archive = self.root / "legacy"
        archive.mkdir()
        (archive / "index.html").write_text("existing archive", encoding="utf-8")
        self.backend.settings["last_exports"] = {str(account) + "|chat": {
            "output": str(archive), "format": "html", "time": "2026-01-01", "counts": "3 条消息",
        }}
        self.assertFalse(self.backend.status()["connected"])
        self.assertEqual(self.backend.open_archive_info({"domain": "chat"})["html_path"], str(archive / "index.html"))


if __name__ == "__main__":
    unittest.main()
