"""Production Moments preview against synthetic SQLite and bounded image sources."""
from __future__ import annotations

from contextlib import ExitStack, closing
import base64
import copy
import datetime as dt
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from urllib.request import Request
import xml.etree.ElementTree as ET

from PIL import Image

APP_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP_DIR))
sys.path.insert(0, str(APP_DIR / "backend"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import desktop_moments as moments
from desktop_backend import BackendError, DesktopBackend, FINAL_STATES
from sns_snapshot import SnapshotCancelled
from test_contact_export import make_head_db
from test_desktop_backend import make_account


def image_bytes(size=(720, 480), color="teal"):
    stream = io.BytesIO()
    Image.new("RGB", size, color).save(stream, format="PNG")
    return stream.getvalue()


def post_xml(username="selected_account", identifier="ordinary", timestamp=1720000000,
             text="合成动态正文", kind=1, media=1, likes=2, comments=2, thumb=None, checksum=None):
    root = ET.Element("SnsObject")
    timeline = ET.SubElement(root, "TimelineObject")
    for key, value in (("id", identifier), ("username", username), ("createTime", timestamp), ("contentDesc", text), ("private", 0)):
        ET.SubElement(timeline, key).text = str(value)
    content = ET.SubElement(timeline, "ContentObject")
    ET.SubElement(content, "type").text = str(kind)
    ET.SubElement(content, "title").text = "合成分享标题"
    ET.SubElement(content, "contentUrl").text = "https://example.com/synthetic-article"
    listing = ET.SubElement(content, "mediaList")
    for index in range(media):
        item = ET.SubElement(listing, "media")
        ET.SubElement(item, "id").text = str(index)
        ET.SubElement(item, "type").text = "2"
        ET.SubElement(item, "url", {"key": "private-source-seed", "token": "private-original-token"}).text = "https://mmbiz.qpic.cn/PRIVATE_ORIGINAL"
        if thumb:
            attributes = {"key": "private-thumb-seed", "token": "private-thumb-token"}
            if checksum:
                attributes["md5"] = checksum
            ET.SubElement(item, "thumb", attributes).text = thumb
    local = ET.SubElement(root, "LocalExtraInfo")
    ET.SubElement(local, "nickname").text = "合成作者"
    for name, count in (("like_user_list", likes), ("comment_user_list", comments)):
        entries = ET.SubElement(local, name)
        for index in range(count):
            entry = ET.SubElement(entries, "user_comment")
            for key, value in (("username", f"synthetic-peer-{index}"), ("nickname", "合成昵称"),
                               ("content", "合成评论正文"), ("ref_username", "synthetic-target"),
                               ("ref_nickname", "回复对象"), ("create_time", timestamp + 1), ("b_deleted", "0")):
                ET.SubElement(entry, key).text = str(value)
        deleted = ET.SubElement(entries, "user_comment")
        ET.SubElement(deleted, "b_deleted").text = "1"
        ET.SubElement(deleted, "content").text = "deleted-private-comment"
    return ET.tostring(root, encoding="utf-8")


class Response:
    def __init__(self, payload, url="https://mmbiz.qpic.cn/SYNTHETIC_THUMB", length=None):
        self.payload, self.url, self.position = payload, url, 0
        self.headers = {} if length is None else {"Content-Length": str(length)}
        self.reads = 0

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def geturl(self):
        return self.url

    def read(self, length):
        return self.read1(length)

    def read1(self, length):
        self.reads += 1
        chunk = self.payload[self.position:self.position + length]
        self.position += len(chunk)
        return chunk


class MomentsPreviewTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="moments-preview-中文-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(mock.patch("engine.MomentsEngine.detect_weixin", return_value={"pid": 7613, "version": "synthetic", "hook_supported": False}))
        self.discover = self.stack.enter_context(mock.patch("engine.MomentsEngine.discover_accounts", side_effect=AssertionError("no discovery")))
        self.key_scan = self.stack.enter_context(mock.patch("sns_snapshot.find_sns_key", side_effect=AssertionError("no process scan")))
        self.network = self.stack.enter_context(mock.patch("desktop_moments.build_opener", side_effect=AssertionError("no implicit network")))
        self.stack.enter_context(mock.patch("batch_sns_export.urlopen", side_effect=AssertionError("no export download")))
        self.export = self.stack.enter_context(mock.patch("engine.MomentsEngine.run_export", side_effect=AssertionError("no preview export")))
        self.stack.enter_context(mock.patch("batch_sns_export.download_group", side_effect=AssertionError("no album download")))
        self.account = make_account(self.root / "account", domains=("moments",))
        directory = self.account / "db_storage" / "head_image"
        directory.mkdir()
        make_head_db(directory / "head_image.db", [("selected_account", image_bytes()), ("unselected_account", image_bytes(color="red"))])
        self.backend = DesktopBackend(data_dir=self.root / "state")
        self.addCleanup(self.backend.shutdown)
        self.identifier = self.backend._register_account(self.account)["id"]

    def rows(self, entries, duplicate_tid=False):
        with closing(sqlite3.connect(self.account / "db_storage" / "sns" / "sns.db")) as connection:
            if duplicate_tid:
                connection.execute("DROP TABLE SnsTimeLine")
                connection.execute("CREATE TABLE SnsTimeLine(tid INTEGER,user_name TEXT,content BLOB)")
            else:
                connection.execute("DELETE FROM SnsTimeLine")
            connection.executemany("INSERT INTO SnsTimeLine(tid,user_name,content) VALUES(?,?,?)", entries)
            connection.commit()

    def wait_job(self, job, succeed=True):
        self.backend._thread.join(15)
        current = self.backend.get_job({"job_id": job["id"]})
        self.assertIn(current["state"], FINAL_STATES)
        if succeed:
            self.assertEqual(current["state"], "succeeded", current)
        return current

    def read(self, entries=None):
        if entries is not None:
            self.rows(entries)
        self.wait_job(self.backend.connect({"account_id": self.identifier, "pid": 7613}))
        self.wait_job(self.backend.start_job({"domain": "moments", "action": "read"}))
        return self.backend.list_items({"domain": "moments"})["items"]

    def prepare(self, album=None):
        status = self.backend.status()
        bound = {key: status[key] for key in ("account_id", "source_generation")}
        if album is None:
            album = self.backend.list_items({"domain": "moments"})["items"][0]["id"]
        request = {**bound, "album_id": album}
        response = self.backend.dispatch("moments.prepare_album", request)
        if response["job"]:
            self.wait_job(response["job"])
            response = self.backend.dispatch("moments.prepare_album", request)
        self.assertTrue(response["ready"])
        return {key: response[key] for key in ("account_id", "source_generation", "preview_revision", "album_id")}, response["album"]

    def asset(self, scope, identifier, *, backend=None, **options):
        backend = backend or self.backend
        deadline = time.monotonic() + 5
        while True:
            response = backend.dispatch("moments.asset", {**scope, "asset_id": identifier, **options})
            if response["status"] != "loading":
                return response
            self.assertLess(time.monotonic(), deadline, response)
            time.sleep(0.01)

    def assert_code(self, code, method, params):
        with self.assertRaises(BackendError) as raised:
            self.backend.dispatch(method, params)
        self.assertEqual(raised.exception.code, code)

    def test_no_preview_discovery_connection_or_read_is_implicit(self):
        self.assertTrue(self.backend.describe()["features"]["moments_reader"]["on_demand"])
        self.assertFalse(self.backend.status()["moments_preview"]["ready"])
        request = {"account_id": self.identifier, "source_generation": 0, "album_id": "unknown"}
        self.assert_code("not_connected", "moments.prepare_album", request)
        self.wait_job(self.backend.connect({"account_id": self.identifier, "pid": 7613}))
        request["source_generation"] = self.backend.status()["source_generation"]
        self.assert_code("preview_not_ready", "moments.prepare_album", request)
        self.assertIsNone(self.backend._engine)
        self.discover.assert_not_called()
        self.key_scan.assert_not_called()
        self.export.assert_not_called()
        self.network.assert_not_called()

    def test_prepare_and_read_do_not_change_settings_or_create_exports(self):
        self.read()
        before = json.loads(json.dumps(self.backend.settings))
        scope, album = self.prepare()
        page = self.backend.dispatch("moments.posts", scope)
        self.assertEqual(page["total"], album["post_count"])
        self.assertEqual(self.backend.settings, before)
        self.assertFalse((self.root / "state" / "exports").exists())
        self.export.assert_not_called()
        self.network.assert_not_called()

    def catalog_scope(self, album_id=None):
        catalog = self.backend.dispatch("list", {"domain": "moments"})
        row = next(item for item in catalog["items"] if album_id is None or item["id"] == album_id)
        scope = {key: catalog[key] for key in ("account_id", "source_generation", "preview_revision")}
        return {**scope, "album_id": row["id"]}, row, catalog

    def test_catalog_exposes_authoritative_revision_and_additive_avatar_metadata(self):
        self.assertTrue(self.backend.describe()["features"]["moments_reader"]["catalog_avatars"])
        self.assertIsNone(self.backend.dispatch("list", {"domain": "moments"})["preview_revision"])
        self.read([(1, "selected_account", post_xml()),
                   (2, "unselected_account", post_xml(username="unselected_account"))])
        scope, row, catalog = self.catalog_scope()
        self.assertEqual(scope["preview_revision"], self.backend.status()["moments_preview"]["preview_revision"])
        self.assertEqual(row["avatar"], self.backend._records["moments"][row["id"]]["avatar_path"])
        self.assertIsInstance(row["avatar"], str)
        self.assertEqual(row["moments_avatar"], {"status": "pending", "asset_id": row["avatar_asset_id"], "reason": ""})
        self.assertRegex(row["avatar_asset_id"], r"^moments-avatar:[a-f0-9]{64}$")
        self.assertNotIn(str(self.root), json.dumps(row["moments_avatar"]))
        filtered = self.backend.dispatch("list", {"domain": "moments", "query": row["title"], "offset": 0, "limit": 1})
        self.assertEqual(filtered["preview_revision"], catalog["preview_revision"])
        self.assertEqual(len(filtered["items"]), 1)
        row["moments_avatar"]["asset_id"] = "client-mutated"
        self.assertNotEqual(self.catalog_scope(row["id"])[1]["moments_avatar"]["asset_id"], "client-mutated")
        self.backend.disconnect()
        retired = self.backend.dispatch("list", {"domain": "moments"})
        self.assertIsNone(retired["preview_revision"])
        self.assertEqual(retired["items"], [])

    def test_unopened_catalog_avatar_uses_pinned_png_without_preparing_posts_or_promoting_remote(self):
        self.read([(1, "selected_account", post_xml(media=2))])
        scope, row, _ = self.catalog_scope()
        value = self.backend._moments_revision
        self.backend._engine.disconnect()
        before = copy.deepcopy(self.backend.settings)
        with mock.patch.object(self.backend, "_prepare_moments_album", side_effect=AssertionError("no implicit prepare")) as prepare:
            result = self.asset(scope, row["avatar_asset_id"], allow_remote=True)
        prepare.assert_not_called()
        self.assertEqual(result["status"], "available")
        self.assertEqual(result["asset"]["source"], "local_avatar")
        self.assertFalse(result["can_load_remote"])
        self.assertFalse(value.assets[row["avatar_asset_id"]].allow_remote)
        raw = base64.b64decode(result["text"].split(",", 1)[1])
        self.assertTrue(raw.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertEqual(hashlib.sha256(raw).hexdigest(), result["asset"]["sha256"])
        self.assertLessEqual(max(result["asset"]["width"], result["asset"]["height"]), 256)
        self.assertEqual(value.prepared, {})
        with closing(sqlite3.connect(value.database)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM posts").fetchone()[0], 0)
        self.assert_code("preview_not_ready", "moments.posts", scope)
        self.assert_code("preview_not_ready", "moments.asset", {**scope, "asset_id": "moments-thumb:" + "0" * 64})
        self.assertEqual(self.backend.settings, before)
        self.assertEqual(self.backend.status()["last_exports"], {})
        self.discover.assert_not_called()
        self.key_scan.assert_not_called()
        self.export.assert_not_called()
        self.network.assert_not_called()

    def test_preparing_posts_preserves_catalog_avatar_registration_pin_and_cached_asset(self):
        self.read([(1, "selected_account", post_xml(media=2))])
        scope, row, _ = self.catalog_scope()
        identifier = row["avatar_asset_id"]
        loaded = self.asset(scope, identifier)
        value = self.backend._moments_revision
        cached = value.assets[identifier]
        with closing(sqlite3.connect(value.database)) as connection:
            reference = connection.execute("SELECT reference FROM assets WHERE asset_id=?", (identifier,)).fetchone()[0]
        pinned = Path(json.loads(reference)["path"])
        before = pinned.stat().st_mtime_ns
        with mock.patch.object(moments, "_read_local", side_effect=AssertionError("prepare must not repin catalog avatar")):
            prepared_scope, album = self.prepare(scope["album_id"])
        self.assertEqual(prepared_scope, scope)
        self.assertEqual(album["avatar_asset_id"], identifier)
        self.assertIs(value.assets[identifier], cached)
        self.assertEqual(self.asset(scope, identifier), loaded)
        self.assertEqual(pinned.stat().st_mtime_ns, before)
        with closing(sqlite3.connect(value.database)) as connection:
            self.assertEqual(connection.execute("SELECT reference FROM assets WHERE asset_id=?", (identifier,)).fetchone()[0], reference)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM assets WHERE album_id=?", (scope["album_id"],)).fetchone()[0], 3)
        self.assertEqual(len(self.backend.dispatch("moments.posts", scope)["items"][0]["media"]), 2)
        self.network.assert_not_called()

    def test_catalog_missing_local_avatar_has_no_asset_registration_or_remote_promotion(self):
        self.read([(1, "missing-catalog-avatar", post_xml(username="missing-catalog-avatar"))])
        scope, row, _ = self.catalog_scope()
        self.assertEqual(row["moments_avatar"], {"status": "missing", "asset_id": None, "reason": "本机尚未取得头像。"})
        self.assertIsNone(row["avatar_asset_id"])
        self.assertNotIn("avatar", row)
        with closing(sqlite3.connect(self.backend._moments_revision.database)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM assets").fetchone()[0], 0)
        self.assert_code("preview_not_ready", "moments.asset", {**scope, "asset_id": "moments-avatar:" + "0" * 64, "allow_remote": True})
        self.assertEqual(self.backend._moments_revision.assets, {})
        self.network.assert_not_called()

    def test_unprepared_catalog_avatar_cache_hits_keep_strict_source_and_album_scope(self):
        self.read([(1, "selected_account", post_xml()),
                   (2, "unselected_account", post_xml(username="unselected_account"))])
        scope, row, catalog = self.catalog_scope()
        identifier = row["avatar_asset_id"]
        self.assertEqual(self.asset(scope, identifier)["status"], "available")
        request = {**scope, "asset_id": identifier}
        for name in ("account_id", "source_generation", "preview_revision", "album_id"):
            incomplete = dict(request)
            del incomplete[name]
            self.assert_code("invalid_params", "moments.asset", incomplete)
        for generation in (True, 3.0, "3", -1):
            self.assert_code("invalid_params", "moments.asset", {**request, "source_generation": generation})
        for name, value, code in (("account_id", "other-account", "stale_account"),
                                 ("source_generation", scope["source_generation"] + 1, "stale_source"),
                                 ("preview_revision", "retired-revision", "stale_preview"),
                                 ("album_id", "unknown-album", "album_not_found")):
            self.assert_code(code, "moments.asset", {**request, name: value})
        other = next(item for item in catalog["items"] if item["id"] != row["id"])
        self.assert_code("preview_not_ready", "moments.asset", {**request, "album_id": other["id"]})
        for invalid in ({"allow_remote": 1}, {"retry": 0}, {"limit": 65537}, {"offset": -1}):
            self.assert_code("invalid_params", "moments.asset", {**request, **invalid})
        self.wait_job(self.backend.start_job({"domain": "moments", "action": "read"}))
        self.assert_code("stale_preview", "moments.asset", request)
        current, new_row, _ = self.catalog_scope(row["id"])
        self.assertNotEqual(current["preview_revision"], scope["preview_revision"])
        self.assertNotEqual(new_row["avatar_asset_id"], identifier)
        self.assertEqual(self.asset(current, new_row["avatar_asset_id"])["status"], "available")
        self.network.assert_not_called()

    def test_failed_refresh_keeps_unopened_catalog_revision_and_pinned_avatar(self):
        self.read()
        scope, row, old_catalog = self.catalog_scope()
        with mock.patch.object(self.backend, "_pin_moments_source", side_effect=BackendError("synthetic_pin_failure", "合成准备失败")):
            failed = self.wait_job(self.backend.start_job({"domain": "moments", "action": "read"}), succeed=False)
        self.assertEqual(failed["state"], "failed")
        self.assertEqual(self.backend.dispatch("list", {"domain": "moments"}), old_catalog)
        self.backend._engine.disconnect()
        self.assertEqual(self.asset(scope, row["avatar_asset_id"])["status"], "available")
        self.assertEqual(self.backend._moments_revision.prepared, {})
        self.network.assert_not_called()

    def test_demo_catalog_has_five_real_local_avatar_pngs_before_opening_any_album(self):
        backend = DesktopBackend(demo=True, data_dir=self.root / "demo-catalog")
        self.addCleanup(backend.shutdown)
        for request in (backend.connect({"account_id": "demo-personal"}),):
            backend._thread.join(5)
            self.assertEqual(backend.get_job({"job_id": request["id"]})["state"], "succeeded")
        read = backend.start_job({"domain": "moments", "action": "read"})
        backend._thread.join(5)
        self.assertEqual(backend.get_job({"job_id": read["id"]})["state"], "succeeded")
        catalog = backend.dispatch("list", {"domain": "moments"})
        self.assertEqual(len(catalog["items"]), 5)
        self.assertEqual(catalog["preview_revision"], backend.status()["moments_preview"]["preview_revision"])
        for row in catalog["items"]:
            scope = {key: catalog[key] for key in ("account_id", "source_generation", "preview_revision")}
            result = self.asset({**scope, "album_id": row["id"]}, row["avatar_asset_id"], backend=backend, allow_remote=True)
            self.assertEqual(row["moments_avatar"]["asset_id"], result["asset_id"])
            self.assertEqual(result["status"], "available")
            self.assertEqual(result["asset"]["source"], "local_avatar")
            self.assertEqual((result["asset"]["width"], result["asset"]["height"]), (256, 256))
            self.assertTrue(result["asset"]["synthetic"])
            self.assertFalse(result["can_load_remote"])
            raw = base64.b64decode(result["text"].split(",", 1)[1])
            self.assertTrue(raw.startswith(b"\x89PNG\r\n\x1a\n"))
            self.assertEqual(hashlib.sha256(raw).hexdigest(), result["asset"]["sha256"])
            self.assertEqual(len(raw), result["asset"]["byte_length"])
        self.assertEqual(backend._moments_revision.prepared, {})
        with closing(sqlite3.connect(backend._moments_revision.database)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM posts").fetchone()[0], 0)
        self.assertEqual(backend.status()["last_exports"], {})
        self.network.assert_not_called()

    def test_ordinary_counts_and_media_exclude_cover_records(self):
        self.read([(1, "selected_account", post_xml(media=2)), (2, "selected_account", post_xml(identifier="cover", kind=7, media=4))])
        scope, album = self.prepare()
        page = self.backend.dispatch("moments.posts", scope)
        self.assertEqual(album["post_count"], page["total"])
        self.assertEqual(page["total"], 1)
        self.assertEqual(album["media_count"], 2)

    def test_duplicate_xml_ids_and_same_second_have_distinct_stable_post_keys(self):
        self.read([(3, "selected_account", post_xml(identifier="same", timestamp=1000)),
                   (1, "selected_account", post_xml(identifier="same", timestamp=1000)),
                   (2, "selected_account", post_xml(identifier="unknown", timestamp=0))])
        scope, _ = self.prepare()
        result, cursor = [], None
        for _ in range(3):
            page = self.backend.dispatch("moments.posts", {**scope, "limit": 1, **({"cursor": cursor} if cursor else {})})
            result.extend(page["items"])
            cursor = page["next_cursor"]
        self.assertIsNone(cursor)
        self.assertEqual(len({entry["post_id"] for entry in result}), 3)
        self.assertEqual([entry["timestamp"] for entry in result], [1000, 1000, 0])
        repeated = self.backend.dispatch("moments.posts", {**scope, "limit": 1})
        self.assertEqual(repeated["items"][0]["post_id"], result[0]["post_id"])

    def test_duplicate_tid_without_a_primary_key_does_not_abort_an_album(self):
        self.rows([(1, "selected_account", post_xml(text="合成甲")), (1, "selected_account", post_xml(text="合成乙"))], duplicate_tid=True)
        self.read()
        scope, _ = self.prepare()
        page = self.backend.dispatch("moments.posts", scope)
        self.assertEqual(page["total"], 2)
        self.assertEqual(len({entry["post_id"] for entry in page["items"]}), 2)
        self.assertEqual({entry["text"] for entry in page["items"]}, {"合成甲", "合成乙"})

    def test_malformed_and_other_xml_authors_are_isolated(self):
        self.read([(1, "selected_account", post_xml()), (2, "selected_account", b"<malformed"),
                   (3, "selected_account", post_xml(username="unselected_account"))])
        scope, album = self.prepare()
        self.assertEqual(self.backend.dispatch("moments.posts", scope)["total"], 1)
        self.assertEqual(album["omitted_records"], 2)

    def test_projection_retains_literal_user_text_and_omits_protocol_keys_urls_deleted_interactions(self):
        self.read([(1, "selected_account", post_xml(text="<script>用户自己的文字</script>", thumb="https://mmbiz.qpic.cn/SYNTHETIC_THUMB"))])
        scope, _ = self.prepare()
        page = self.backend.dispatch("moments.posts", scope)
        item = page["items"][0]
        self.assertEqual(item["text"], "<script>用户自己的文字</script>")
        self.assertEqual(item["likes_total"], 2)
        self.assertEqual(item["comments_total"], 2)
        text = json.dumps(page)
        for sensitive in ("_media", "private-source-seed", "private-thumb-seed", "private-original-token", "private-thumb-token", "PRIVATE_ORIGINAL", "SYNTHETIC_THUMB", "deleted-private-comment", "TimelineObject"):
            self.assertNotIn(sensitive, text)
        self.assertEqual(item["shared_link"], "https://example.com/synthetic-article")
        self.assertTrue(item["media"][0]["can_load_remote"])

    def test_page_byte_budget_preserves_complete_pagination_and_truncation_counts(self):
        payload = post_xml(text="合成" * 8000, likes=60, comments=40, media=12)
        self.read([(index, "selected_account", payload) for index in range(1, 21)])
        scope, _ = self.prepare()
        items, cursor, pages = [], None, 0
        while True:
            page = self.backend.dispatch("moments.posts", {**scope, "limit": 50, **({"cursor": cursor} if cursor else {})})
            self.assertLessEqual(moments._wire_size(page), moments.MAX_PAGE_BYTES)
            items.extend(page["items"])
            pages += 1
            cursor = page["next_cursor"]
            if cursor is None:
                break
        self.assertGreater(pages, 1)
        self.assertEqual(len(items), 20)
        self.assertEqual(len({item["post_id"] for item in items}), 20)
        self.assertTrue(items[0]["text_truncated"])
        self.assertEqual(items[0]["text_total_chars"], 16000)
        self.assertEqual(len(items[0]["media"]), 9)
        self.assertEqual(items[0]["media_total"], 12)
        self.assertEqual(items[0]["likes_total"], 60)
        self.assertTrue(items[0]["likes_truncated"])
        self.assertTrue(items[0]["comments_truncated"])

    def test_empty_ordinary_album_is_a_ready_empty_preview(self):
        self.read([(1, "selected_account", post_xml(kind=7))])
        scope, album = self.prepare()
        page = self.backend.dispatch("moments.posts", scope)
        self.assertEqual(album["post_count"], page["total"])
        self.assertEqual(page["items"], [])
        self.assertIsNone(page["next_cursor"])
        self.assertIsNone(album["first_time"])

    def test_source_generation_and_revision_are_required_and_not_coerced(self):
        self.read()
        scope, _ = self.prepare()
        for name in ("account_id", "source_generation", "preview_revision", "album_id"):
            params = dict(scope)
            del params[name]
            self.assert_code("invalid_params", "moments.posts", params)
        for generation in (True, 3.0, "3", -1):
            self.assert_code("invalid_params", "moments.posts", {**scope, "source_generation": generation})
        self.assert_code("stale_source", "moments.posts", {**scope, "source_generation": scope["source_generation"] + 1})
        self.assert_code("stale_preview", "moments.posts", {**scope, "preview_revision": "old-revision"})
        self.assert_code("stale_account", "moments.posts", {**scope, "account_id": "another-account"})

    def test_cursors_cannot_cross_albums_revisions_or_limits(self):
        rows = self.read([(1, "selected_account", post_xml()), (2, "selected_account", post_xml(identifier="second")),
                          (3, "unselected_account", post_xml(username="unselected_account"))])
        scope, _ = self.prepare(next(row["id"] for row in rows if row["counts"]["posts"] == 2))
        cursor = self.backend.dispatch("moments.posts", {**scope, "limit": 1})["next_cursor"]
        self.assert_code("invalid_cursor", "moments.posts", {**scope, "limit": 2, "cursor": cursor})
        other, _ = self.prepare(next(row["id"] for row in rows if row["counts"]["posts"] == 1))
        self.assert_code("invalid_cursor", "moments.posts", {**other, "limit": 1, "cursor": cursor})
        self.assert_code("invalid_cursor", "moments.posts", {**scope, "limit": 1, "cursor": cursor[:-1] + ("A" if cursor[-1] != "A" else "B")})

    def test_reader_advertises_search_dates_months_and_anchor_capabilities(self):
        feature = self.backend.describe()["features"]["moments_reader"]
        for name in ("search", "date_range", "months", "anchor_navigation"):
            self.assertIs(feature[name], True)
        self.assertIn("moments.months", feature["methods"])
        self.read()
        scope, _, _ = self.catalog_scope()
        self.assert_code("preview_not_ready", "moments.months", scope)

    def test_search_reads_complete_album_and_full_text_beyond_preview_truncation(self):
        rows = [(index, "selected_account", post_xml(identifier=str(index), timestamp=1720000000 - index * 86400,
                    text="合成普通正文" if index != 25 else "合成" * 6500 + "尾部唯一关键词 Straße", media=0, likes=0, comments=0))
                for index in range(30)]
        self.read(rows)
        scope, album = self.prepare()
        first = self.backend.dispatch("moments.posts", scope)
        self.assertEqual(len(first["items"]), 20)
        self.assertFalse(any("尾部唯一关键词" in post["text"] for post in first["items"]))
        found = self.backend.dispatch("moments.posts", {**scope, "query": "  尾部唯一关键词 STRASSE  "})
        self.assertEqual(found["query"], "尾部唯一关键词 STRASSE")
        self.assertEqual((found["total"], found["post_count"]), (1, album["post_count"]))
        self.assertEqual(found["items"][0]["timestamp"], 1720000000 - 25 * 86400)
        self.assertTrue(found["items"][0]["text_truncated"])
        self.assertNotIn("尾部唯一关键词", found["items"][0]["text"])
        self.assertIsNone(found["next_cursor"])

    def test_search_treats_sql_wildcards_and_quotes_as_literal_body_text(self):
        self.read([(1, "selected_account", post_xml(text="进度 100%_完成 \\ '合成'", media=0)),
                   (2, "selected_account", post_xml(text="进度 100XYZ完成", media=0))])
        scope, _ = self.prepare()
        for query in ("%_", "\\", "'合成'"):
            page = self.backend.dispatch("moments.posts", {**scope, "query": query})
            self.assertEqual(page["total"], 1, query)
            self.assertIn(query, page["items"][0]["text"])
        self.assertEqual(self.backend.dispatch("moments.posts", {**scope, "query": "' OR 1=1 --"})["total"], 0)

    def test_search_covers_body_only_and_does_not_search_comments_or_protocol_fields(self):
        self.read()
        scope, _ = self.prepare()
        for query in ("合成评论正文", "private-source-seed", "合成分享标题"):
            self.assertEqual(self.backend.dispatch("moments.posts", {**scope, "query": query})["items"], [])
        empty = self.backend.dispatch("moments.posts", {**scope, "query": "完全不匹配"})
        self.assertEqual((empty["total"], empty["post_count"]), (0, 1))
        self.assertIsNone(empty["next_cursor"])
        self.assertIsNone(empty["previous_cursor"])

    def test_date_range_uses_inclusive_utc8_days_and_excludes_unknown_times(self):
        stamps = [int(dt.datetime.fromisoformat(value).timestamp()) for value in (
            "2024-02-28T15:59:59+00:00", "2024-02-28T16:00:00+00:00",
            "2024-02-29T15:59:59+00:00", "2024-02-29T16:00:00+00:00")]
        self.read([(index + 1, "selected_account", post_xml(identifier=str(index), timestamp=stamp,
                    text="合成命中" if index in (1, 2) else "合成其他", media=0))
                   for index, stamp in enumerate([*stamps, 0])])
        scope, _ = self.prepare()
        day = self.backend.dispatch("moments.posts", {**scope, "date_from": "2024-02-29", "date_to": "2024-02-29"})
        self.assertEqual([post["timestamp"] for post in day["items"]], [stamps[2], stamps[1]])
        self.assertEqual((day["total"], day["post_count"], day["date_from"], day["date_to"]),
                         (2, 5, "2024-02-29", "2024-02-29"))
        matching = self.backend.dispatch("moments.posts", {**scope, "query": "命中", "date_to": "2024-02-29"})
        self.assertEqual(matching["total"], 2)
        self.assertEqual(self.backend.dispatch("moments.posts", {**scope, "date_from": "2024-03-01"})["total"], 1)
        self.assertEqual(self.backend.dispatch("moments.posts", {**scope, "date_to": "2024-02-28"})["total"], 1)
        cleared = self.backend.dispatch("moments.posts", {**scope, "date_from": None, "date_to": None})
        self.assertEqual(cleared["total"], 5)
        self.assertEqual(cleared["items"][-1]["timestamp"], 0)

    def test_filter_types_unicode_length_and_calendar_dates_are_strictly_validated(self):
        self.read()
        scope, _ = self.prepare()
        for query in (None, True, 1, [], "x" * (moments.MAX_QUERY_CHARS + 1), "\ud800"):
            self.assert_code("invalid_params", "moments.posts", {**scope, "query": query})
        for name in ("date_from", "date_to"):
            for value in (True, 20240229, [], "", "2024-2-29", "2023-02-29", "2024-04-31", "0000-01-01", "2024-02-29 "):
                self.assert_code("invalid_params", "moments.posts", {**scope, name: value})
        self.assert_code("invalid_params", "moments.posts", {**scope, "date_from": "2024-03-01", "date_to": "2024-02-29"})
        empty = self.backend.dispatch("moments.posts", {**scope, "date_from": "0001-01-01", "date_to": "9999-12-31", "query": " "})
        self.assertEqual(empty["query"], "")
        self.assertEqual(empty["total"], 1)

    def test_signed_cursors_bind_normalized_query_and_each_date_condition(self):
        self.read([(index, "selected_account", post_xml(identifier=str(index), text="合成 Shared", media=0)) for index in range(4)])
        scope, _ = self.prepare()
        filters = {"query": "Shared", "date_from": "2024-07-01", "date_to": "2024-07-31", "limit": 1}
        first = self.backend.dispatch("moments.posts", {**scope, **filters})
        self.assertIsNotNone(first["next_cursor"])
        request = {**scope, **filters, "cursor": first["next_cursor"]}
        for change in ({"query": "shared"}, {"query": ""}, {"date_from": "2024-07-02"}, {"date_to": None}):
            self.assert_code("invalid_cursor", "moments.posts", {**request, **change})
        second = self.backend.dispatch("moments.posts", {**request, "query": " Shared "})
        self.assertEqual(second["items"][0]["record_index"], 1)
        unfiltered = self.backend.dispatch("moments.posts", {**scope, "limit": 1})
        self.assert_code("invalid_cursor", "moments.posts", {**scope, "limit": 1, "query": "Shared", "cursor": unfiltered["next_cursor"]})

    def test_month_directory_has_real_gaps_and_full_known_unknown_counts(self):
        stamps = [int(dt.datetime.fromisoformat(value).timestamp()) for value in (
            "2023-12-31T16:00:00+00:00", "2024-01-15T00:00:00+00:00", "2024-03-31T16:00:00+00:00")]
        self.read([(index + 1, "selected_account", post_xml(identifier=str(index), timestamp=stamp, media=0))
                   for index, stamp in enumerate([*stamps, 0])]
                  + [(99, "selected_account", post_xml(kind=7, timestamp=stamps[2]))])
        scope, _ = self.prepare()
        months = self.backend.dispatch("moments.months", scope)
        self.assertEqual(months["items"], [{"month": "2024-04", "post_count": 1}, {"month": "2024-01", "post_count": 2}])
        self.assertEqual((months["post_count"], months["unknown_time_count"], months["first_date"], months["last_date"]),
                         (4, 1, "2024-01-01", "2024-04-01"))
        self.assertIs(months["months_complete"], True)
        self.assertEqual(months["timezone"], "UTC+08:00")
        self.assertLessEqual(moments._wire_size(months), moments.MAX_PAGE_BYTES)
        self.network.assert_not_called()
        self.export.assert_not_called()

    def test_month_directory_reports_truncation_without_faking_complete_coverage(self):
        stamps = [int(dt.datetime.fromisoformat(value).timestamp()) for value in (
            "2024-01-01T00:00:00+08:00", "2024-03-01T00:00:00+08:00", "2024-06-01T00:00:00+08:00")]
        self.read([(index + 1, "selected_account", post_xml(identifier=str(index), timestamp=stamp, media=0))
                   for index, stamp in enumerate(stamps)])
        scope, _ = self.prepare()
        with mock.patch.object(moments, "MAX_MONTH_ITEMS", 2):
            months = self.backend.dispatch("moments.months", scope)
        self.assertEqual(months["items"], [{"month": "2024-06", "post_count": 1}, {"month": "2024-03", "post_count": 1}])
        self.assertIs(months["months_complete"], False)
        self.assertEqual((months["post_count"], months["first_date"], months["last_date"]), (3, "2024-01-01", "2024-06-01"))

    def test_month_directory_is_empty_for_an_ordinary_empty_album(self):
        self.read([(1, "selected_account", post_xml(kind=7))])
        scope, _ = self.prepare()
        months = self.backend.dispatch("moments.months", scope)
        self.assertEqual(months["items"], [])
        self.assertEqual((months["post_count"], months["unknown_time_count"]), (0, 0))
        self.assertIsNone(months["first_date"])
        self.assertIsNone(months["last_date"])

    def test_month_directory_requires_every_binding_and_rejects_stale_sources(self):
        self.read()
        scope, _ = self.prepare()
        for name in ("account_id", "source_generation", "preview_revision", "album_id"):
            request = dict(scope)
            del request[name]
            self.assert_code("invalid_params", "moments.months", request)
        for name, change, code in (("account_id", "another-account", "stale_account"),
                                   ("source_generation", scope["source_generation"] + 1, "stale_source"),
                                   ("preview_revision", "old-revision", "stale_preview"),
                                   ("album_id", "unknown-album", "album_not_found")):
            self.assert_code(code, "moments.months", {**scope, name: change})

    def test_anchor_reads_exact_post_and_reverse_pages_fill_the_entire_timeline(self):
        self.read([(index, "selected_account", post_xml(identifier=str(index), timestamp=1720000000 - index,
                    text=f"合成动态 {index}", media=0, likes=0, comments=0)) for index in range(45)])
        scope, _ = self.prepare()
        entire = self.backend.dispatch("moments.posts", {**scope, "limit": 50})["items"]
        anchor = entire[25]["post_id"]
        restored = self.backend.dispatch("moments.posts", {**scope, "limit": 20, "anchor_id": anchor})
        self.assertEqual(restored["anchor_id"], anchor)
        self.assertEqual(restored["items"][0]["post_id"], anchor)
        self.assertEqual(restored["items"][0]["record_index"], 25)
        self.assertIsNone(restored["next_cursor"])
        items = restored["items"]
        cursor = restored["previous_cursor"]
        while cursor:
            previous = self.backend.dispatch("moments.posts", {**scope, "limit": 20, "cursor": cursor})
            self.assertEqual([post["record_index"] for post in previous["items"]], sorted(post["record_index"] for post in previous["items"]))
            items = [*previous["items"], *items]
            cursor = previous["previous_cursor"]
        self.assertEqual([post["post_id"] for post in items], [post["post_id"] for post in entire])

    def test_anchor_keeps_filters_and_rejects_missing_or_out_of_range_posts(self):
        self.read([(1, "selected_account", post_xml(text="合成甲", timestamp=1720000000, media=0)),
                   (2, "selected_account", post_xml(text="合成乙", timestamp=0, media=0))])
        scope, _ = self.prepare()
        all_posts = self.backend.dispatch("moments.posts", scope)["items"]
        first, unknown = (post["post_id"] for post in all_posts)
        page = self.backend.dispatch("moments.posts", {**scope, "anchor_id": unknown})
        self.assertEqual(page["items"][0]["timestamp"], 0)
        self.assertIsNotNone(page["previous_cursor"])
        for request in ({"anchor_id": first, "query": "乙"}, {"anchor_id": unknown, "date_from": "2024-01-01"},
                        {"anchor_id": "moments-post:" + "0" * 64}):
            self.assert_code("post_not_found", "moments.posts", {**scope, **request})
        for anchor in (True, 1, [], "", "x" * 257):
            self.assert_code("invalid_params", "moments.posts", {**scope, "anchor_id": anchor})
        cursor = self.backend.dispatch("moments.posts", {**scope, "limit": 1})["next_cursor"]
        self.assert_code("invalid_params", "moments.posts", {**scope, "limit": 1, "cursor": cursor, "anchor_id": first})

    def test_reverse_cursor_binds_filters_and_has_no_gaps_under_page_byte_budget(self):
        self.read([(index, "selected_account", post_xml(identifier=str(index), timestamp=1720000000 - index,
                    text="合成" * 8000, media=0, likes=0, comments=0)) for index in range(8)])
        scope, _ = self.prepare()
        entire = self.backend.dispatch("moments.posts", {**scope, "limit": 50})["items"]
        anchor = entire[4]["post_id"]
        with mock.patch.object(moments, "MAX_PAGE_BYTES", 70000):
            restored = self.backend.dispatch("moments.posts", {**scope, "limit": 50, "query": "合成", "anchor_id": anchor})
            self.assertEqual(restored["items"][0]["post_id"], anchor)
            self.assertEqual(len(restored["items"]), 1)
            self.assert_code("invalid_cursor", "moments.posts", {**scope, "limit": 50, "cursor": restored["previous_cursor"]})
            items = restored["items"]
            cursor = restored["previous_cursor"]
            while cursor:
                page = self.backend.dispatch("moments.posts", {**scope, "limit": 50, "query": "合成", "cursor": cursor})
                self.assertLessEqual(moments._wire_size(page), moments.MAX_PAGE_BYTES)
                items = [*page["items"], *items]
                cursor = page["previous_cursor"]
            cursor = restored["next_cursor"]
            while cursor:
                page = self.backend.dispatch("moments.posts", {**scope, "limit": 50, "query": "合成", "cursor": cursor})
                self.assertLessEqual(moments._wire_size(page), moments.MAX_PAGE_BYTES)
                items.extend(page["items"])
                cursor = page["next_cursor"]
        self.assertEqual([post["post_id"] for post in items], [post["post_id"] for post in entire])

    def test_search_dates_months_and_position_reading_do_not_change_exports_or_settings(self):
        self.read([(1, "selected_account", post_xml())])
        scope, _ = self.prepare()
        before = copy.deepcopy(self.backend.settings)
        page = self.backend.dispatch("moments.posts", {**scope, "query": "合成", "date_from": "2024-01-01"})
        self.backend.dispatch("moments.months", scope)
        self.backend.dispatch("moments.posts", {**scope, "query": "合成", "date_from": "2024-01-01", "anchor_id": page["items"][0]["post_id"]})
        self.assertEqual(self.backend.settings, before)
        self.assertEqual(self.backend.status()["last_exports"], {})
        self.assertFalse((self.root / "state" / "exports").exists())
        self.export.assert_not_called()
        self.network.assert_not_called()

    def test_failed_refresh_preserves_the_entire_pinned_old_source(self):
        self.read()
        scope, album = self.prepare()
        old = self.backend.dispatch("moments.posts", scope)
        with mock.patch.object(self.backend, "_pin_moments_source", side_effect=BackendError("synthetic_pin_failure", "合成准备失败")):
            failed = self.wait_job(self.backend.start_job({"domain": "moments", "action": "read"}), succeed=False)
        self.assertEqual(failed["state"], "failed")
        self.assertEqual(self.backend.status()["moments_preview"]["preview_revision"], scope["preview_revision"])
        self.assertEqual(self.backend.dispatch("moments.posts", scope), old)
        self.assertEqual(self.asset(scope, album["avatar_asset_id"])["status"], "available")

    def test_successful_refresh_retires_old_posts_assets_and_cursors(self):
        self.read()
        scope, album = self.prepare()
        self.wait_job(self.backend.start_job({"domain": "moments", "action": "read"}))
        self.assert_code("stale_preview", "moments.posts", scope)
        self.assert_code("stale_preview", "moments.asset", {**scope, "asset_id": album["avatar_asset_id"]})
        current, _ = self.prepare()
        self.assertNotEqual(current["preview_revision"], scope["preview_revision"])

    def test_cached_author_avatar_survives_engine_cleanup_and_is_verified_png(self):
        self.read()
        scope, album = self.prepare()
        self.backend._engine.disconnect()
        result = self.asset(scope, album["avatar_asset_id"])
        self.assertEqual(result["status"], "available")
        raw = base64.b64decode(result["text"].split(",", 1)[1])
        self.assertEqual(hashlib.sha256(raw).hexdigest(), result["asset"]["sha256"])
        self.assertEqual(len(raw), result["asset"]["byte_length"])
        self.assertLessEqual(max(result["asset"]["width"], result["asset"]["height"]), 256)
        self.assertEqual(result["asset"]["source"], "local_avatar")

    def test_unprepared_albums_can_be_prepared_from_the_pin_after_engine_cleanup(self):
        rows = self.read([(1, "selected_account", post_xml()), (2, "unselected_account", post_xml(username="unselected_account"))])
        self.backend._engine.disconnect()
        for row in rows:
            scope, _ = self.prepare(row["id"])
            self.assertEqual(self.backend.dispatch("moments.posts", scope)["total"], 1)

    def test_source_account_cache_requires_declared_thumb_content_hash(self):
        png = image_bytes()
        checksum = hashlib.md5(png).hexdigest()
        cache = self.account / "cache"
        cache.mkdir()
        (cache / (checksum + ".png")).write_bytes(png)
        self.read([(1, "selected_account", post_xml(thumb="https://mmbiz.qpic.cn/SYNTHETIC_THUMB", checksum=checksum))])
        scope, _ = self.prepare()
        asset_id = self.backend.dispatch("moments.posts", scope)["items"][0]["media"][0]["asset_id"]
        loaded = self.asset(scope, asset_id)
        self.assertEqual(loaded["status"], "available")
        self.assertEqual(loaded["asset"]["source"], "local_cache")
        (cache / (checksum + ".png")).write_bytes(image_bytes(color="red"))
        self.wait_job(self.backend.start_job({"domain": "moments", "action": "read"}))
        scope, _ = self.prepare()
        asset_id = self.backend.dispatch("moments.posts", scope)["items"][0]["media"][0]["asset_id"]
        self.assertEqual(self.asset(scope, asset_id)["status"], "missing")
        self.network.assert_not_called()

    def saved_album(self, payload, path="media/image.png", owner=None):
        directory = self.root / "saved-album"
        (directory / "media").mkdir(parents=True)
        png = image_bytes()
        (directory / "media" / "image.png").write_bytes(png)
        marker = {"account_id": owner or self.identifier, "domain": "moments", "demo": False, "layout": "single_album"}
        (directory / ".desktop-product.json").write_text(json.dumps(marker), encoding="utf-8")
        post = moments.parse_post(1, payload)
        post.pop("_media")
        post["media"] = [{"status": "saved", "path": path, "size": len(png), "sha256": hashlib.sha256(png).hexdigest()}]
        (directory / "manifest.json").write_text(json.dumps({"profile_username": "selected_account", "posts": [post]}), encoding="utf-8")
        self.backend.settings.setdefault("last_exports", {})[f"{self.account}|moments"] = {"output": str(directory)}
        return directory

    def test_validated_saved_album_resources_are_reused_without_network(self):
        payload = post_xml()
        self.saved_album(payload)
        self.read([(1, "selected_account", payload)])
        scope, _ = self.prepare()
        identifier = self.backend.dispatch("moments.posts", scope)["items"][0]["media"][0]["asset_id"]
        result = self.asset(scope, identifier)
        self.assertEqual(result["status"], "available")
        self.assertEqual(result["asset"]["source"], "saved_archive")
        self.assertNotIn(str(self.root), json.dumps(result))
        self.network.assert_not_called()

    def test_changed_saved_asset_hash_cannot_reach_the_renderer(self):
        payload = post_xml()
        saved = self.saved_album(payload)
        self.read([(1, "selected_account", payload)])
        scope, _ = self.prepare()
        (saved / "media" / "image.png").write_bytes(image_bytes(color="red"))
        identifier = self.backend.dispatch("moments.posts", scope)["items"][0]["media"][0]["asset_id"]
        result = self.asset(scope, identifier)
        self.assertEqual(result["status"], "missing")
        self.assertIsNone(result["asset"])
        self.assertEqual(result["text"], "")

    def test_saved_asset_escape_or_other_account_is_not_read(self):
        payload = post_xml()
        saved = self.saved_album(payload, path="media/../../private.png", owner="another-account")
        self.read([(1, "selected_account", payload)])
        scope, _ = self.prepare()
        identifier = self.backend.dispatch("moments.posts", scope)["items"][0]["media"][0]["asset_id"]
        self.assertEqual(self.asset(scope, identifier)["status"], "missing")
        self.assert_code("asset_not_found", "moments.asset", {**scope, "asset_id": "../../private.png"})
        self.assertTrue(saved.exists())
        self.network.assert_not_called()

    def test_remote_permission_and_asset_offsets_are_strict(self):
        self.read()
        scope, album = self.prepare()
        args = {**scope, "asset_id": album["avatar_asset_id"]}
        for name, value in (("allow_remote", 1), ("retry", "false"), ("offset", True), ("limit", 0), ("limit", 65537)):
            self.assert_code("invalid_params", "moments.asset", {**args, name: value})
        loaded = self.asset(scope, album["avatar_asset_id"])
        self.assert_code("invalid_params", "moments.asset", {**args, "offset": loaded["total_chars"] + 1})
        self.network.assert_not_called()

    def test_avatar_asset_fragments_have_consistent_scope_metadata_and_digest(self):
        self.read()
        scope, album = self.prepare()
        first = self.asset(scope, album["avatar_asset_id"], limit=17)
        text, offset = first["text"], first["next_offset"]
        while offset is not None:
            chunk = self.backend.dispatch("moments.asset", {**scope, "asset_id": album["avatar_asset_id"], "offset": offset, "limit": 17})
            self.assertEqual(chunk["offset"], offset)
            self.assertEqual(chunk["asset"], first["asset"])
            self.assertEqual(chunk["preview_revision"], scope["preview_revision"])
            text += chunk["text"]
            offset = chunk["next_offset"]
        self.assertEqual(len(text), first["total_chars"])
        data = base64.b64decode(text.split(",", 1)[1])
        self.assertEqual(hashlib.sha256(data).hexdigest(), first["asset"]["sha256"])

    def remote_scope(self):
        self.read([(1, "selected_account", post_xml(thumb="https://mmbiz.qpic.cn/SYNTHETIC_THUMB"))])
        scope, _ = self.prepare()
        return scope, self.backend.dispatch("moments.posts", scope)["items"][0]["media"][0]["asset_id"]

    def test_explicit_remote_load_uses_only_registered_thumb_and_later_local_calls_reuse_it(self):
        scope, identifier = self.remote_scope()
        self.assertEqual(self.asset(scope, identifier)["status"], "missing")
        self.network.assert_not_called()
        requests = []
        opener = mock.Mock()
        def opened(request, timeout):
            requests.append((request.full_url, timeout))
            return Response(image_bytes())
        opener.open.side_effect = opened
        with mock.patch.object(moments, "build_opener", return_value=opener):
            result = self.asset(scope, identifier, allow_remote=True)
            cached = self.asset(scope, identifier, allow_remote=False)
        self.assertEqual(result["status"], "available")
        self.assertEqual(result["asset"]["source"], "remote_thumbnail")
        self.assertEqual(cached, result)
        self.assertEqual(len(requests), 1)
        self.assertIn("/SYNTHETIC_THUMB", requests[0][0])
        self.assertNotIn("PRIVATE_ORIGINAL", requests[0][0])
        self.assertLessEqual(requests[0][1], 5)
        self.assertNotIn("private-thumb-token", json.dumps(result))

    def test_remote_final_redirect_target_is_checked_before_reading_bytes(self):
        scope, identifier = self.remote_scope()
        response = Response(image_bytes(), url="https://example.com/forbidden")
        opener = mock.Mock()
        opener.open.return_value = response
        with mock.patch.object(moments, "build_opener", return_value=opener):
            result = self.asset(scope, identifier, allow_remote=True)
        self.assertEqual(result["status"], "error")
        self.assertEqual(response.reads, 0)
        self.assertIsNone(result["asset"])

    def test_remote_headers_and_streaming_limits_both_stop_oversized_images(self):
        cancel = moments._AssetCancel(threading.Event(), time.monotonic() + 15)
        media = {"thumb": "https://mmbiz.qpic.cn/SYNTHETIC_THUMB", "thumb_attributes": {}}
        for header in (moments.MAX_IMAGE_BYTES + 1, "invalid"):
            response = Response(b"small", length=header)
            opener = mock.Mock()
            opener.open.return_value = response
            with mock.patch.object(moments, "build_opener", return_value=opener), self.assertRaises(BackendError):
                self.backend._download_moments_thumb(media, cancel)
            self.assertEqual(response.reads, 0)
        response = Response(b"x" * 129)
        opener.open.return_value = response
        with mock.patch.object(moments, "build_opener", return_value=opener), mock.patch.object(moments, "MAX_IMAGE_BYTES", 128), self.assertRaises(BackendError):
            self.backend._download_moments_thumb(media, cancel)

    def test_remote_timeout_or_cancel_does_not_open_a_new_request(self):
        media = {"thumb": "https://mmbiz.qpic.cn/SYNTHETIC_THUMB", "thumb_attributes": {}}
        stopped = threading.Event()
        for cancel in (moments._AssetCancel(stopped, time.monotonic() - 1), moments._AssetCancel(stopped)):
            if cancel.deadline is None:
                stopped.set()
            with self.assertRaises(SnapshotCancelled):
                self.backend._download_moments_thumb(media, cancel)
        self.network.assert_not_called()

    def test_every_redirect_rejects_non_https_userinfo_ports_and_unknown_hosts(self):
        for target in ("http://mmbiz.qpic.cn/image", "https://u:p@mmbiz.qpic.cn/image", "https://@mmbiz.qpic.cn/image", "https://mmbiz.qpic.cn:8443/image",
                       "https://qpic.cn.example.com/image", "https://127.0.0.1/image", "file:///private.png"):
            handler = moments._ThumbnailRedirects()
            with self.assertRaises(BackendError):
                handler.redirect_request(Request("https://mmbiz.qpic.cn/start"), None, 302, "redirect", {}, target)
        handler = moments._ThumbnailRedirects()
        for _ in range(3):
            handler.redirect_request(Request("https://mmbiz.qpic.cn/start"), None, 302, "redirect", {}, "https://safe.qpic.cn/image")
        with self.assertRaises(BackendError):
            handler.redirect_request(Request("https://mmbiz.qpic.cn/start"), None, 302, "redirect", {}, "https://safe.qpic.cn/image")

    def test_image_decode_rejects_broken_images_and_oversized_dimensions(self):
        for payload in (b"not an image", image_bytes((8193, 1))):
            with self.assertRaises(BackendError):
                moments._png(payload, 1280, None)

    def test_source_retirement_cancels_held_asset_and_preserves_control_responsiveness(self):
        scope, identifier = self.remote_scope()
        entered = threading.Event()
        def opener_factory(handler):
            class HeldResponse(Response):
                def read1(self, length):
                    entered.set()
                    if not handler.cancel.stopped.wait(3):
                        raise AssertionError("source cancellation did not reach thumbnail worker")
                    return b""
            opener = mock.Mock()
            opener.open.return_value = HeldResponse(b"")
            return opener
        with mock.patch.object(moments, "build_opener", side_effect=opener_factory) as opened:
            initial = self.backend.dispatch("moments.asset", {**scope, "asset_id": identifier, "allow_remote": True})
            self.assertEqual(initial["status"], "loading")
            self.assertTrue(entered.wait(2))
            for _ in range(3):
                duplicate = self.backend.dispatch("moments.asset", {**scope, "asset_id": identifier, "allow_remote": True})
                self.assertEqual(duplicate["status"], "loading")
            before = time.monotonic()
            self.assertTrue(self.backend.status()["connected"])
            self.assertLess(time.monotonic() - before, 0.5)
            before = time.monotonic()
            self.backend.disconnect()
            self.assertLess(time.monotonic() - before, 1)
            self.assertEqual(opened.call_count, 1)
        self.assert_code("not_connected", "moments.asset", {**scope, "asset_id": identifier})

    def test_unknown_files_in_preview_directory_are_preserved(self):
        self.read()
        directory = self.backend._moments_revision.root
        unknown = directory / "keep-user-file.txt"
        unknown.write_text("synthetic user file", encoding="utf-8")
        with self.assertRaises(BackendError):
            self.backend.shutdown()
        self.assertEqual(unknown.read_text(encoding="utf-8"), "synthetic user file")

    def test_prepare_job_can_be_cancelled_without_blocking_status_or_publishing_partial_rows(self):
        self.read([(index, "selected_account", post_xml(identifier=str(index))) for index in range(1, 4)])
        status = self.backend.status()
        params = {key: status[key] for key in ("account_id", "source_generation")}
        params["album_id"] = self.backend.list_items({"domain": "moments"})["items"][0]["id"]
        entered = threading.Event()
        parse = moments.parse_post
        def held(tid, content):
            entered.set()
            if not self.backend._cancel.wait(3):
                raise AssertionError("prepare cancellation did not reach the worker")
            return parse(tid, content)
        with mock.patch.object(moments, "parse_post", side_effect=held):
            response = self.backend.dispatch("moments.prepare_album", params)
            self.assertFalse(response["ready"])
            self.assertTrue(entered.wait(2))
            before = time.monotonic()
            self.assertTrue(self.backend.status()["busy"])
            self.backend.cancel({"job_id": response["job"]["id"]})
            self.assertLess(time.monotonic() - before, 0.5)
            completed = self.wait_job(response["job"], succeed=False)
            self.assertEqual(completed["state"], "cancelled")
        scope = {**params, "preview_revision": response["preview_revision"]}
        self.assert_code("preview_not_ready", "moments.posts", scope)
        ready, _ = self.prepare(params["album_id"])
        self.assertEqual(self.backend.dispatch("moments.posts", ready)["total"], 3)

    def test_asset_queue_deduplicates_and_refuses_more_than_eight_unfinished_requests(self):
        self.read([(index, "selected_account", post_xml(identifier=str(index), thumb="https://mmbiz.qpic.cn/SYNTHETIC_THUMB")) for index in range(1, 10)])
        scope, _ = self.prepare()
        identifiers = [entry["media"][0]["asset_id"] for entry in self.backend.dispatch("moments.posts", scope)["items"]]
        entered = threading.Event()
        def opener_factory(handler):
            class HeldResponse(Response):
                def read1(self, length):
                    entered.set()
                    handler.cancel.stopped.wait(3)
                    return b""
            opener = mock.Mock()
            opener.open.return_value = HeldResponse(b"")
            return opener
        with mock.patch.object(moments, "build_opener", side_effect=opener_factory) as opened:
            first = self.backend.dispatch("moments.asset", {**scope, "asset_id": identifiers[0], "allow_remote": True})
            self.assertTrue(first["queued"])
            self.assertTrue(entered.wait(2))
            for _ in range(3):
                self.assertTrue(self.backend.dispatch("moments.asset", {**scope, "asset_id": identifiers[0], "allow_remote": True})["queued"])
            for identifier in identifiers[1:8]:
                self.assertTrue(self.backend.dispatch("moments.asset", {**scope, "asset_id": identifier, "allow_remote": True})["queued"])
            refused = self.backend.dispatch("moments.asset", {**scope, "asset_id": identifiers[8], "allow_remote": True})
            self.assertFalse(refused["queued"])
            self.backend.disconnect()
            self.assertEqual(opened.call_count, 1)

    def test_demo_provides_real_pngs_pagination_and_explicit_simulated_remote_loading(self):
        backend = DesktopBackend(demo=True, data_dir=self.root / "demo")
        self.addCleanup(backend.shutdown)
        for job in (backend.connect({"account_id": "demo-personal"}),):
            backend._thread.join(5)
            self.assertEqual(backend.get_job({"job_id": job["id"]})["state"], "succeeded")
        job = backend.start_job({"domain": "moments", "action": "read"})
        backend._thread.join(5)
        self.assertEqual(backend.get_job({"job_id": job["id"]})["state"], "succeeded")
        rows = backend.list_items({"domain": "moments"})["items"]
        params = {key: backend.status()[key] for key in ("account_id", "source_generation")}
        params["album_id"] = rows[4]["id"]
        prepared = backend.dispatch("moments.prepare_album", params)
        backend._thread.join(5)
        ready = backend.dispatch("moments.prepare_album", params)
        scope = {**params, "preview_revision": ready["preview_revision"]}
        page = backend.dispatch("moments.posts", scope)
        self.assertEqual(page["total"], rows[4]["counts"]["posts"])
        self.assertEqual(page["total"], 40)
        self.assertEqual(len(page["items"]), 20)
        self.assertIsNotNone(page["next_cursor"])
        self.assertEqual(ready["album"]["media_count"], 81)
        self.assertEqual(page["items"][0]["likes_total"], 60)
        self.assertEqual(page["items"][0]["comments_total"], 40)
        self.assertEqual(len(page["items"][1]["media"]), 3)
        for index, allow_remote in ((0, False), (1, False), (1, True)):
            args = {**scope, "asset_id": page["items"][0]["media"][index]["asset_id"], "allow_remote": allow_remote}
            deadline = time.monotonic() + 3
            while True:
                result = backend.dispatch("moments.asset", args)
                if result["status"] != "loading":
                    break
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.01)
            if index == 1 and not allow_remote:
                self.assertEqual(result["status"], "missing")
            else:
                self.assertEqual(result["status"], "available")
                self.assertGreaterEqual(result["asset"]["width"], 640)
                self.assertGreaterEqual(result["asset"]["height"], 420)
                self.assertTrue(result["asset"]["synthetic"])
        self.network.assert_not_called()

    def test_existing_video_resource_does_not_block_explicit_thumbnail_loading(self):
        xml = ET.fromstring(post_xml(thumb="https://mmbiz.qpic.cn/SYNTHETIC_THUMB"))
        xml.find(".//media/type").text = "6"
        payload = ET.tostring(xml, encoding="utf-8")
        saved = self.saved_album(payload)
        video = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 128
        (saved / "media" / "video.mp4").write_bytes(video)
        manifest_path = saved / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["posts"][0]["media"][0].update(path="media/video.mp4", size=len(video), sha256=hashlib.sha256(video).hexdigest())
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        self.read([(1, "selected_account", payload)])
        scope, _ = self.prepare()
        media = self.backend.dispatch("moments.posts", scope)["items"][0]["media"][0]
        self.assertEqual(media["type"], "video")
        self.assertEqual(self.asset(scope, media["asset_id"])["status"], "missing")
        opener = mock.Mock()
        opener.open.return_value = Response(image_bytes())
        with mock.patch.object(moments, "build_opener", return_value=opener):
            loaded = self.asset(scope, media["asset_id"], allow_remote=True)
        self.assertEqual(loaded["status"], "available")
        self.assertEqual(loaded["asset"]["source"], "remote_thumbnail")

    def test_display_png_does_not_copy_source_exif_metadata(self):
        source = Image.new("RGB", (30, 20), "green")
        exif = Image.Exif()
        exif[0x010E] = "synthetic-private-note"
        stream = io.BytesIO()
        source.save(stream, format="PNG", exif=exif)
        encoded, _, _ = moments._png(stream.getvalue(), 1280, None)
        with Image.open(io.BytesIO(encoded)) as displayed:
            self.assertEqual(dict(displayed.getexif()), {})
        self.assertNotIn(b"synthetic-private-note", encoded)

    def test_trickling_remote_read_uses_remaining_deadline_for_each_socket_wait(self):
        clock = {"now": 0.0, "reads": 0}
        class Trickle(Response):
            def read1(self, length):
                clock["reads"] += 1
                clock["now"] = 2.9 if clock["reads"] == 1 else 3.1
                return b"a" if clock["reads"] == 1 else b""
        response = Trickle(b"")
        response.fp = mock.Mock()
        opener = mock.Mock()
        opener.open.return_value = response
        cancel = moments._AssetCancel(threading.Event(), 3.0)
        media = {"thumb": "https://mmbiz.qpic.cn/SYNTHETIC_THUMB", "thumb_attributes": {}}
        with mock.patch.object(moments, "build_opener", return_value=opener), mock.patch.object(moments.time, "monotonic", side_effect=lambda: clock["now"]):
            with self.assertRaises(SnapshotCancelled):
                self.backend._download_moments_thumb(media, cancel)
        self.assertTrue(any(call.args[0] <= 0.11 for call in response.fp.raw._sock.settimeout.call_args_list))


if __name__ == "__main__":
    unittest.main()
