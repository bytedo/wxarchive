"""Offline chat-archive QA on synthetic sources; no Weixin, no network."""
from __future__ import annotations

import hashlib
import io
import json
import os
import unittest
from unittest import mock
from contextlib import contextmanager
from html.parser import HTMLParser
from pathlib import Path
import re
import sys
import zipfile

from PIL import Image

APP_DIR = Path(__file__).resolve().parents[1]
TEST_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(APP_DIR))
sys.path.insert(0, str(APP_DIR / "backend"))
sys.path.insert(0, str(TEST_DIR))

import chat_archive as archive  # noqa: E402
from test_chat_export import make_shard  # noqa: E402
from test_contact_export import make_head_db, png_bytes  # noqa: E402

EXPORTED_AT = "2026-11-07T09:00:00+08:00"


def asset(color="blue"):
    image = png_bytes(color)
    return {"id": "avatar-sha256:" + hashlib.sha256(image).hexdigest(),
            "mime_type": "image/png", "data_uri": "data:image/png;base64," + __import__("base64").b64encode(image).decode("ascii"),
            "sha256": hashlib.sha256(image).hexdigest(), "width": 48, "height": 48, "byte_length": len(image),
            "source": "local_head_image_cache", "source_update_time_raw": 1, "source_update_time_unit": "unknown",
            "observed_at": "2026-11-07T09:00:00+08:00", "historical": False, "synthetic": False,
            "transform": "PNG derived display asset, max 256px"}


def person(username, display_name, self_username=None, color=None):
    avatar = {"status": "available", "asset_id": asset(color)["id"], "source": "local_head_image_cache",
              "observed_at": "2026-11-07T09:00:00+08:00", "historical": False, "reason": "来自本机缓存"}
    if color is None:
        avatar = {"status": "missing", "asset_id": None, "source": "local_head_image_cache",
                  "observed_at": "2026-11-07T09:00:00+08:00", "historical": False, "reason": "本机缓存缺失"}
    return {"source_username": username, "display_name": display_name, "nickname": display_name,
            "remark": "", "alias": "", "is_self": None if self_username is None else username == self_username,
            "group_display_name": None, "field_status": {}, "avatar": avatar,
            "profile_source": "contact", "observed_at": "2026-11-07T09:00:00+08:00", "synthetic": True}


def source(username="peer_a", *, records=None, title="合成会话", is_group=False, count=None, self_username="me", **extra):
    records = records if records is not None else [(11, 1, 1, username, 1613720921, "第一条消息", 0),
                                                   (12, 1, 2, self_username, 1613720950, "回复", 0)]
    conversation = {"id": "chat:" + hashlib.sha256(username.encode()).hexdigest()[:24], "username": username,
                    "title": title, "display_name": title, "is_group": is_group, "kind": "group" if is_group else "direct",
                    "message_count": len(records) if count is None else count, "first_time": records[0][4],
                    "last_time": records[-1][4], "decode_errors": 0}
    people = [person(username, title), person(self_username, "我", self_username, "blue")]
    assets = {asset["id"]: asset for asset in (asset("red"), asset("blue"))}
    source_value = {"conversation": conversation, "participants": people, "assets": assets,
                    "conversation_profile": {"is_group": is_group, "group": None,
                                             "participants_scope": "record_senders_and_peer" if not is_group else "record_senders_and_account"},
                    "account_profile": people[-1]}
    source_value.update(extra)

    def iter_messages(cancel=None):
        for index, (server_id, local_type, sort_seq, sender, create_time, content, marker) in enumerate(records):
            base_type = local_type & 0xFFFFFFFF
            record = {"server_id": str(server_id), "sort_seq": str(sort_seq), "local_type": str(local_type),
                      "base_type": base_type, "kind": "文本", "sender_username": sender, "sender": sender,
                      "time": create_time, "content": content, "summary": content, "parse_status": "ok"}
            yield {"message_id": str(server_id) or "local-" + str(index), "record_index": index, "record": record}
    source_value["iter_messages"] = iter_messages
    return source_value


def export(temporary, sources, **kwargs):
    params = {"account": {"id": "account:test", "source_username": "me", "title": "演示账号", "synthetic": True},
              "cache": {"revision": "rev-1", "account_id": "account:test", "source_generation": 1,
                        "read_at": "2026-11-07T08:00:00+08:00", "synthetic": True},
              "exported_at": EXPORTED_AT}
    params.update(kwargs)
    return archive.export_conversations(Path(temporary) / "导出", sources, **params)


def messages_of(path):
    return json.loads(path.read_text(encoding="utf-8"))["messages"]


def remote_urls(path):
    text = path.read_text(encoding="utf-8")
    return re.findall(r'(?:src|href)="(https?://[^"]+)"', text)


class ArchiveNamingTests(unittest.TestCase):
    def test_safe_basename_and_conflicts(self):
        self.assertEqual(archive.safe_basename("会话:<A|B>", EXPORTED_AT), "会话__A_B__2026-11-07_09-00-00")
        self.assertEqual(archive.safe_basename("CON", EXPORTED_AT), "_CON_2026-11-07_09-00-00")
        self.assertEqual(archive.safe_basename("名字... ", EXPORTED_AT), "名字_2026-11-07_09-00-00")

    def test_invalid_export_time_and_formats(self):
        with archive.workspace() as temporary:
            with self.assertRaises(archive.ArchiveError):
                export(temporary, [source()], exported_at="2026-11-07T09:00:00")
            with self.assertRaises(archive.ArchiveError):
                export(temporary, [source()], formats=("html", "html"))


class ArchivePublicationTests(unittest.TestCase):
    def directory_stage(self, root, *, state="prepared", token="b" * 32):
        stage = root / (archive.STAGE_PREFIX + token)
        product = stage / "payload"
        product.mkdir(parents=True)
        (product / "index.html").write_text("original staged content", encoding="utf-8")
        entry = {"format": "html", "stage": "index.html", "name": "index.html",
                 "byte_length": (product / "index.html").stat().st_size,
                 "sha256": archive._file_hash(product / "index.html")}
        journal = {"kind": "chat-conversation-export", "token": token, "state": state,
                   "layout": "directory", "name": "聊天记录_恢复_2026-11-07_09-00-00", "product": "payload", "files": [entry]}
        (product / archive.PRODUCT_MARKER).write_text(json.dumps({"kind": "chat-conversation-product",
            "token": token, "files": [entry]}), encoding="utf-8")
        (stage / archive.MARKER).write_text(json.dumps(journal), encoding="utf-8")
        return stage, product, root / journal["name"]

    def test_round_trip_files_share_frozen_metadata(self):
        with archive.workspace() as temporary:
            result = export(temporary, [source()])
            html_path = Path(result["html_path"])
            json_path = Path(result["json_path"])
            self.assertEqual(json_path.name, "messages.json")
            self.assertEqual(html_path.name, "index.html")
            self.assertEqual(json_path.parent, html_path.parent)
            self.assertEqual(json_path.parent.name, "聊天记录_合成会话_2026-11-07_09-00-00")
            self.assertEqual(result["path"], str(json_path.parent))
            self.assertEqual(result["groups"][0]["product_path"], str(json_path.parent))
            payload = json.loads(json_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["cache"]["revision"], "rev-1")
            self.assertEqual(len(payload["messages"]), 2)
            self.assertEqual(payload["exported_at"], "2026-11-07T09:00:00+08:00")
            self.assertEqual(payload["account"]["source_username"], "me")
            self.assertFalse(remote_urls(html_path))
            self.assertIn("resources/avatars/", html_path.read_text(encoding="utf-8"))
            self.assertEqual(result["counts"], {"conversations": 1, "messages": 2, "files": 2, "decode_errors": 0})
            self.assertEqual(result["resource_counts"]["avatars"], 2)

    def test_second_group_gets_suffix_without_overwrite(self):
        with archive.workspace() as temporary:
            export(temporary, [source()])
            second = export(temporary, [source()], exported_at=EXPORTED_AT)
            self.assertTrue(Path(second["files"][0]["path"]).parent.name.endswith("_02"))
            first = Path(temporary) / "导出" / "聊天记录_合成会话_2026-11-07_09-00-00" / "messages.json"
            self.assertTrue(first.is_file())

    def test_malformed_avatar_is_rejected_without_publication(self):
        broken = source()
        broken["assets"] = {key: {**value, "sha256": "0" * 64} for key, value in broken["assets"].items()}
        with archive.workspace() as temporary:
            with self.assertRaises(archive.ArchiveError):
                export(temporary, [broken])
            self.assertEqual([row for row in (Path(temporary) / "导出").iterdir() if not row.name.startswith(".")], [])

    def test_count_mismatch_is_rejected(self):
        broken = source(count=99)
        with archive.workspace() as temporary:
            with self.assertRaises(archive.ArchiveError):
                export(temporary, [broken])
            self.assertEqual([row for row in (Path(temporary) / "导出").iterdir() if not row.name.startswith(".")], [])

    def test_second_format_failure_rolls_back_first(self):
        calls = {"count": 0}
        original = archive._write_json

        def flaky_json(*args, **kwargs):
            calls["count"] += 1
            if calls["count"] == 1:
                raise OSError(28, "synthetic disk full")
            return original(*args, **kwargs)

        with archive.workspace() as temporary:
            with unittest.mock.patch.object(archive, "_write_json", flaky_json):
                with self.assertRaises(archive.ArchiveError):
                    export(temporary, [source()])
            self.assertEqual([row for row in (Path(temporary) / "导出").iterdir() if not row.name.startswith(".")], [])

    def test_batch_failure_keeps_published_groups_and_reports_partial(self):
        with archive.workspace() as temporary:
            result = export(temporary, [source(), source(username="peer_b", title="另一个")])
            broken = source(username="peer_c", title="损坏")
            broken["iter_messages"] = lambda cancel=None: (_ for _ in ()).throw(ValueError("synthetic"))
            partial = export(temporary, [source(username="peer_d", title="失败会话"), broken])
            self.assertTrue(partial["partial"])
            self.assertEqual(partial["counts"]["conversations"], 1)
            self.assertEqual(len(result["groups"]), 2)

    def test_cancellation_keeps_existing_files(self):
        event = archive.threading.Event()
        event.set()
        with archive.workspace() as temporary:
            export(temporary, [source()])
            result = export(temporary, [source(username="peer_b", title="新会话")], cancel=event)
            self.assertTrue(result["cancelled"])
            self.assertEqual(result["counts"]["conversations"], 0)
            self.assertTrue((Path(temporary) / "导出" / "聊天记录_合成会话_2026-11-07_09-00-00" / "index.html").is_file())

    def test_stage_recovery_cleans_prepared_directories(self):
        with archive.workspace() as temporary:
            root = Path(temporary) / "导出"
            stage = root / (".chat-export-stage-" + "a" * 32)
            stage.mkdir(parents=True)
            journal = {"kind": "chat-conversation-export", "token": "a" * 32, "state": "prepared",
                       "files": [{"format": "html", "stage": "archive.html", "name": "旧_2026-11-07_09-00-00.html"}]}
            (stage / archive.MARKER).write_text(json.dumps(journal), encoding="utf-8")
            (stage / "archive.html").write_text("staged", encoding="utf-8")
            export(temporary, [source()])
            self.assertFalse(stage.exists())
            self.assertFalse((root / "旧_2026-11-07_09-00-00.html").exists())

    def test_directory_publication_rejects_racing_empty_target_without_overwrite(self):
        original = archive._publish_directory
        with archive.workspace() as temporary:
            targets = []
            def race(staged, target):
                target.mkdir()
                targets.append(target)
                original(staged, target)
            with mock.patch.object(archive, "_publish_directory", race):
                with self.assertRaises(archive.ArchiveError):
                    export(temporary, [source()])
            self.assertTrue(targets[0].is_dir())
            self.assertEqual(list(targets[0].iterdir()), [])
            self.assertFalse(list((Path(temporary) / "导出").glob(archive.STAGE_PREFIX + "*")))

    def test_commit_marker_failure_rolls_back_whole_directory(self):
        original = archive._write_marker
        def fail_commit(stage, value):
            if value["state"] == "committed":
                raise OSError("synthetic journal failure")
            original(stage, value)
        with archive.workspace() as temporary:
            with mock.patch.object(archive, "_write_marker", fail_commit):
                with self.assertRaises(archive.ArchiveError):
                    export(temporary, [source()])
            self.assertEqual([path for path in (Path(temporary) / "导出").iterdir() if not path.name.startswith(".")], [])

    def test_committed_cleanup_failure_keeps_success_and_recovers_later(self):
        original = archive._cleanup_stage
        def fail_committed(root, stage, *, rollback):
            if not rollback:
                raise PermissionError("synthetic cleanup failure")
            original(root, stage, rollback=rollback)
        with archive.workspace() as temporary:
            with mock.patch.object(archive, "_cleanup_stage", fail_committed):
                result = export(temporary, [source()])
            first = Path(result["path"])
            before = {path.relative_to(first).as_posix(): path.read_bytes()
                      for path in first.rglob("*") if path.is_file()}
            self.assertTrue(list(first.parent.glob(archive.STAGE_PREFIX + "*")))
            export(temporary, [source(title="下一个")])
            self.assertEqual({path.relative_to(first).as_posix(): path.read_bytes()
                              for path in first.rglob("*") if path.is_file()}, before)
            self.assertFalse(list(first.parent.glob(archive.STAGE_PREFIX + "*")))

    def test_directory_recovery_rolls_back_prepared_and_keeps_committed(self):
        for state in ("prepared", "committed"):
            with self.subTest(state=state), archive.workspace() as temporary:
                root = Path(temporary) / "导出"
                stage, payload, destination = self.directory_stage(root, state=state)
                archive._publish_directory(payload, destination)
                export(temporary, [source()])
                self.assertFalse(stage.exists())
                self.assertEqual(destination.exists(), state == "committed")

    def test_directory_recovery_preserves_changed_product_and_journal(self):
        with archive.workspace() as temporary:
            root = Path(temporary) / "导出"
            stage, payload, destination = self.directory_stage(root)
            archive._publish_directory(payload, destination)
            (destination / "foreign.txt").write_text("preserve", encoding="utf-8")
            with self.assertRaises(archive.ArchiveError) as error:
                export(temporary, [source()])
            self.assertEqual(error.exception.code, "export_recovery_required")
            self.assertTrue(stage.exists())
            self.assertEqual((destination / "foreign.txt").read_text("utf-8"), "preserve")

    def test_legacy_recovery_removes_only_samefile_published_link(self):
        for foreign in (False, True):
            with self.subTest(foreign=foreign), archive.workspace() as temporary:
                root = Path(temporary) / "导出"
                stage = root / (archive.STAGE_PREFIX + "c" * 32)
                stage.mkdir(parents=True)
                staged = stage / "archive.html"
                staged.write_text("old stage", encoding="utf-8")
                target = root / "旧_2026-11-07_09-00-00.html"
                if foreign:
                    target.write_text("foreign", encoding="utf-8")
                else:
                    os.link(staged, target)
                journal = {"kind": "chat-conversation-export", "token": "c" * 32, "state": "prepared",
                           "files": [{"format": "html", "stage": "archive.html", "name": target.name}]}
                (stage / archive.MARKER).write_text(json.dumps(journal), encoding="utf-8")
                export(temporary, [source()])
                self.assertFalse(stage.exists())
                self.assertEqual(target.exists(), foreign)
                if foreign:
                    self.assertEqual(target.read_text("utf-8"), "foreign")

    def test_directory_casefold_collision_and_windows_title_length(self):
        with archive.workspace() as temporary:
            root = Path(temporary) / "导出"
            root.mkdir()
            initial = "聊天记录_" + archive.safe_basename("Peer", EXPORTED_AT)
            (root / initial.lower()).mkdir()
            result = export(temporary, [source(title="Peer")])
            self.assertTrue(Path(result["path"]).name.endswith("_02"))
            long_result = export(temporary, [source(title="😀" * 300 + "CON")])
            self.assertLess(len(Path(long_result["path"]).name.encode("utf-16-le")) // 2, 150)

    def test_formats_share_one_directory_and_cancel_keeps_completed_product(self):
        for formats in (("html",), ("json",), ("html", "json")):
            with self.subTest(formats=formats), archive.workspace() as temporary:
                event = archive.threading.Event()
                result = export(temporary, [source(), source(username="peer_b", title="未导出")], formats=formats,
                                cancel=event, progress=lambda *_: event.set())
                self.assertTrue(result["cancelled"])
                self.assertTrue(result["partial"])
                self.assertEqual(result["counts"]["conversations"], 1)
                product = Path(result["groups"][0]["path"])
                expected = {archive.PRODUCT_MARKER, "resources"} | {"index.html" if extension == "html" else "messages.json" for extension in formats}
                self.assertEqual({child.name for child in product.iterdir()}, expected)


class ArchiveContentTests(unittest.TestCase):
    def test_legacy_xml_export_keeps_source_in_json_and_only_readable_fields_in_html(self):
        notice = ('<sysmsg type="revokemsg"><revokemsg><newmsgid>protocol-secret-id</newmsgid>'
                  '<replacemsg><![CDATA[小林撤回了一条消息\n🌿]]></replacemsg></revokemsg></sysmsg>')
        quote = ('<msg><appmsg><type>57</type><title>同意这个方案</title><refermsg><type>1</type>'
                 '<displayname>小林</displayname><content><![CDATA[<b>用户代码</b> A < B & C\n🙂]]></content>'
                 '<svrid>protocol-secret-reference</svrid></refermsg></appmsg></msg>')
        ordinary = '普通正文 A < B & C\n<msgsource><atuserlist>protocol-secret-peer</atuserlist></msgsource>'
        original = [notice, quote, ordinary]
        expected = ['小林撤回了一条消息\n🌿', '同意这个方案\n引用 小林：<b>用户代码</b> A < B & C\n🙂',
                    '普通正文 A < B & C']
        value = source(records=[(101, 10002, 1, "peer_a", 1700000000, notice, 0),
                                (102, 49, 2, "me", 1700000001, quote, 0),
                                (103, 1, 3, "peer_a", 1700000002, ordinary, 0)])
        before = list(value["iter_messages"]())
        with archive.workspace() as temporary:
            result = export(temporary, [value])
            payload = json.loads(Path(result["json_path"]).read_text(encoding="utf-8"))
            self.assertEqual([row["content"] for row in payload["messages"]], original)
            self.assertEqual([row["content_text"] for row in payload["messages"]], expected)
            self.assertEqual([row["content_text"] for row in payload["display_messages"]], expected)
            self.assertTrue(all("content" not in row for row in payload["display_messages"]))
            self.assertEqual(payload["messages"][1]["content_fields"]["quote"],
                             {"sender": "小林", "type": 1, "content": '<b>用户代码</b> A < B & C\n🙂'})
            page = Path(result["html_path"]).read_text(encoding="utf-8")
            class Bubbles(HTMLParser):
                def __init__(self):
                    super().__init__()
                    self.values, self.current = [], None

                def handle_starttag(self, tag, attrs):
                    if tag == "div" and dict(attrs).get("class") == "bubble":
                        self.current = ""

                def handle_data(self, data):
                    if self.current is not None:
                        self.current += data

                def handle_endtag(self, tag):
                    if tag == "div" and self.current is not None:
                        self.values.append(self.current)
                        self.current = None
            bubbles = Bubbles()
            bubbles.feed(page)
            self.assertEqual(bubbles.values, [expected[0], "同意这个方案", expected[2]])
            self.assertIn('class="message-card quote-card"', page)
            self.assertIn('<p class="card-sender">小林</p>', page)
            self.assertIn('&lt;b&gt;用户代码&lt;/b&gt; A &lt; B &amp; C\n🙂', page)
            chunks = [entry for match in re.findall(r'<script type="application/json" class="message-chunk">(.*?)</script>', page, re.S)
                      for entry in json.loads(match)]
            self.assertEqual([entry["record"]["content_text"] for entry in chunks], expected)
            self.assertTrue(all("content" not in entry["record"] for entry in chunks))
            self.assertTrue(all("message_id" not in entry for entry in chunks))
            for secret in ("protocol-secret-id", "protocol-secret-reference", "protocol-secret-peer"):
                self.assertNotIn(secret, page)
            self.assertNotIn('class="raw"', page)
            self.assertIn("readable(record)", archive.SCRIPT)
            self.assertNotIn("plain?record.content", archive.SCRIPT)
            self.assertEqual(list(value["iter_messages"]()), before)

    def test_html_renders_chat_without_archive_or_profile_panels(self):
        with archive.workspace() as temporary:
            result = export(temporary, [source()])
            html_text = Path(result["html_path"]).read_text(encoding="utf-8")
            self.assertIn('class="message incoming"', html_text)
            self.assertIn('class="message outgoing"', html_text)
            self.assertNotIn("人物资料与记录说明", html_text)
            self.assertNotIn("缓存与导出信息", html_text)
            self.assertNotIn("原始记录", html_text)
            self.assertNotIn('href="messages.json"', html_text)
            self.assertNotIn('class="profile-details"', html_text)
            self.assertIn("谁是我", html_text)
            self.assertIn('id="display-settings"', html_text)
            payload = json.loads(Path(result["json_path"]).read_text("utf-8"))
            self.assertEqual(payload["display_messages"][1]["direction"], "outgoing")

    def test_html_payload_contains_only_presentation_people_and_media(self):
        value = source(records=[(11, 49, 1, "peer_a", 1613720921,
            '<msg><appmsg><type>5</type><title>阅读标题</title><aeskey>source-secret-key</aeskey></appmsg></msg>', 0)])
        value["participants"][0].update(alias="source-secret-alias", profile_source="private-source")
        value["conversation_profile"]["group"] = {"owner": "source-secret-owner"}
        with archive.workspace() as temporary:
            result = export(temporary, [value])
            page = Path(result["html_path"]).read_text("utf-8")
            metadata = json.loads(re.search(r'id="archive-metadata">(.*?)</script>', page, re.S).group(1))
            self.assertEqual(set(metadata), {"conversation", "participants", "preference_key", "self_id", "message_count"})
            self.assertEqual(set(metadata["participants"][0]), {"id", "display_name", "avatar_path"})
            self.assertEqual(metadata["participants"][0]["id"], "person-0")
            self.assertEqual(metadata["self_id"], "person-1")
            for secret in ("source-secret-key", "source-secret-alias", "private-source", "source-secret-owner", "peer_a"):
                self.assertNotIn(secret, page)
            self.assertIn("阅读标题", page)
            self.assertEqual(messages_of(Path(result["json_path"]))[0]["content"], list(value["iter_messages"]())[0]["record"]["content"])

    def test_unknown_direction_is_preserved_but_has_no_visible_badge(self):
        with archive.workspace() as temporary:
            anonymous = source(self_username="")
            anonymous["participants"] = [person("peer_a", "合成会话")]
            anonymous["account_profile"] = None
            anonymous_account = {"id": "account:test", "source_username": "", "title": "匿名", "synthetic": True}
            result = export(temporary, [anonymous], account=anonymous_account)
            html_text = Path(result["html_path"]).read_text(encoding="utf-8")
            self.assertIn("未知发送者", html_text)
            self.assertNotIn("方向未确认", html_text)
            self.assertNotIn('class="message unknown"', html_text)
            self.assertIn('class="message incoming"', html_text)
            self.assertNotIn('class="message outgoing"', html_text)
            metadata = json.loads(re.search(r'id="archive-metadata">(.*?)</script>', html_text, re.S).group(1))
            self.assertIsNone(metadata["self_id"])
            payload = json.loads(Path(result["json_path"]).read_text("utf-8"))
            self.assertTrue(all(item["direction"] == "unknown" for item in payload["display_messages"]))

    def test_ambiguous_or_unconfirmed_self_defaults_all_html_messages_left(self):
        for evidence in ((None, None), (True, True), (1, None), ("true", None)):
            with self.subTest(evidence=evidence), archive.workspace() as temporary:
                value = source()
                for participant, is_self in zip(value["participants"], evidence):
                    participant["is_self"] = is_self
                result = export(temporary, [value])
                page = Path(result["html_path"]).read_text("utf-8")
                metadata = json.loads(re.search(r'id="archive-metadata">(.*?)</script>', page, re.S).group(1))
                self.assertIsNone(metadata["self_id"])
                self.assertNotIn('class="message outgoing"', page)
                self.assertEqual(page.count('class="message incoming"'), 2)

    def test_confirmed_self_matches_local_identity_and_fallback_bubble_direction(self):
        with archive.workspace() as temporary:
            result = export(temporary, [source()])
            page = Path(result["html_path"]).read_text("utf-8")
            metadata = json.loads(re.search(r'id="archive-metadata">(.*?)</script>', page, re.S).group(1))
            self.assertEqual(metadata["self_id"], "person-1")
            self.assertIn('class="message incoming" data-record-index="0"', page)
            self.assertIn('class="message outgoing" data-record-index="1"', page)
            self.assertNotIn('"source_username"', page)

    def test_group_has_no_self_selector_and_no_right_aligned_default_bubbles(self):
        with archive.workspace() as temporary:
            result = export(temporary, [source(username="synthetic@chatroom", is_group=True)])
            page = Path(result["html_path"]).read_text("utf-8")
            self.assertNotIn('id="self-picker"', page)
            self.assertNotIn('id="self-select"', page)
            self.assertNotIn('class="message outgoing"', page)
            payload = json.loads(Path(result["json_path"]).read_text("utf-8"))
            self.assertEqual(payload["display_messages"][1]["direction"], "outgoing")

    def test_html_external_avatars_use_valid_resources_and_allow_local_csp_sources(self):
        with archive.workspace() as temporary:
            result = export(temporary, [source()])
            page = Path(result["html_path"]).read_text("utf-8")
            payload = json.loads(Path(result["json_path"]).read_text("utf-8"))
            self.assertTrue(payload["assets"])
            self.assertIn("img-src 'self' file: data:", page)
            self.assertIn("media-src 'self' file:", page)
            self.assertIn("2 条消息", page)
            self.assertNotIn("共 0 条消息", page)
            for exported in payload["assets"].values():
                self.assertNotIn("data_uri", exported)
                image_file = Path(result["path"]) / exported["path"]
                self.assertEqual(hashlib.sha256(image_file.read_bytes()).hexdigest(), exported["sha256"])
                self.assertTrue(archive._asset_source(exported["path"]))

    def test_html_only_does_not_link_a_missing_json_file(self):
        with archive.workspace() as temporary:
            result = export(temporary, [source()], formats=("html",))
            page = Path(result["html_path"]).read_text("utf-8")
            self.assertNotIn('href="messages.json"', page)
            self.assertFalse((Path(result["path"]) / "messages.json").exists())

    def test_quote_and_link_messages_do_not_show_missing_media_placeholders(self):
        with archive.workspace() as temporary:
            records = [(71, 49, 1, "me", 1613720921,
                        '<msg><appmsg><type>57</type><title>完整引用</title></appmsg></msg>', 0),
                       (72, 49, 2, "peer_a", 1613720950,
                        '<msg><appmsg><type>5</type><title>完整链接</title></appmsg></msg>', 0)]
            result = export(temporary, [source(records=records)])
            page = Path(result["html_path"]).read_text("utf-8")
            noscript = re.search(r"<noscript>(.*?)</noscript>", page, re.S).group(1)
            self.assertNotIn("媒体信息未导出", noscript)

    def test_participants_scope_is_preserved(self):
        with archive.workspace() as temporary:
            direct = export(temporary, [source()])["groups"][0]
            json_path = Path(direct["files"][1]["path"])
            self.assertEqual(json.loads(json_path.read_text(encoding="utf-8"))["conversation"]["participants_scope"],
                             "record_senders_and_peer")
            missing = source(username="peer_e", title="缺范围会话")
            del missing["conversation_profile"]["participants_scope"]
            fallback = export(temporary, [missing], exported_at="2026-11-07T09:00:03+08:00")["groups"][0]
            fallback_path = Path(fallback["files"][1]["path"])
            self.assertEqual(json.loads(fallback_path.read_text(encoding="utf-8"))["conversation"]["participants_scope"],
                             "record_senders_account_and_peer")
            group_fallback = source(username="124@chatroom", title="缺范围群", is_group=True)
            del group_fallback["conversation_profile"]["participants_scope"]
            group_result = export(temporary, [group_fallback], exported_at="2026-11-07T09:00:04+08:00")["groups"][0]
            group_path = Path(group_result["files"][1]["path"])
            self.assertEqual(json.loads(group_path.read_text(encoding="utf-8"))["conversation"]["participants_scope"],
                             "record_senders_and_account")
            broken = source(username="peer_f", title="坏范围")
            broken["conversation_profile"]["participants_scope"] = "record_senders_and_peer_extra"
            with self.assertRaises(archive.ArchiveError):
                export(temporary, [broken], exported_at="2026-11-07T09:00:05+08:00")
            group = export(temporary, [source(username="123@chatroom", title="合成群", is_group=True)],
                           exported_at="2026-11-07T09:00:02+08:00")["groups"][0]
            group_path = Path(group["files"][1]["path"])
            self.assertEqual(json.loads(group_path.read_text(encoding="utf-8"))["conversation"]["participants_scope"],
                             "record_senders_and_account")

    def test_missing_sender_profile_stays_unknown_when_self_known(self):
        with archive.workspace() as temporary:
            anonymous = source(records=[(31, 1, 1, "", 1613720960, "空发送者", 0)], self_username="me")
            anonymous["participants"] = [person("me", "我", "me", "blue")]
            result = export(temporary, [anonymous])
            payload = json.loads(Path(result["json_path"]).read_text(encoding="utf-8"))
            self.assertEqual(payload["display_messages"][0]["direction"], "unknown")
            self.assertEqual(payload["display_messages"][0]["avatar_asset_id"], None)

    def test_system_messages_render_as_system(self):
        with archive.workspace() as temporary:
            records = [(41, 10000, 1, "peer_a", 1613720921, "系统消息", 0)]
            result = export(temporary, [source(records=records)])
            html_text = Path(result["html_path"]).read_text(encoding="utf-8")
            self.assertIn('class="message system"', html_text)
            self.assertNotIn('class="message incoming"', html_text)

    def test_scripts_escape_markup(self):
        with archive.workspace() as temporary:
            hostile = source(records=[(13, 1, 1, "peer_a", 1613720960, "</script><img src=x onerror=alert(1)>", 0)])
            result = export(temporary, [hostile])
            html_text = Path(result["html_path"]).read_text(encoding="utf-8")
            self.assertNotIn("</script><img", html_text)
            self.assertIn("\\u003c/script\\u003e", html_text)

    def test_large_stream_uses_chunks_without_full_load(self):
        records = [(index + 100, 1, index + 1, "peer_a", 1613720921 + index, "批量消息 " + str(index), 0)
                   for index in range(archive.PAGE_SIZE + 7)]
        with archive.workspace() as temporary:
            result = export(temporary, [source(records=records)])
            html_text = Path(result["html_path"]).read_text(encoding="utf-8")
            self.assertEqual(html_text.count('class="message-chunk"'), 2)
            self.assertEqual(len(messages_of(Path(result["json_path"]))), len(records))


if __name__ == "__main__":
    unittest.main()
