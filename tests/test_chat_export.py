r"""Offline chat-export QA on synthetic message shards; no Weixin, no network."""
from __future__ import annotations

import base64
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
import sqlite3
import sys
import threading
import unittest
from unittest import mock
from pathlib import Path

from compression import zstd as _stdlib_zstd


def _zstd_compress(data: bytes, *, write_content_size: bool = True) -> bytes:
    """使用 Python 3.14 标准库生成普通或无长度头 Zstd 帧。"""
    if write_content_size:
        return _stdlib_zstd.compress(data)
    compressor = _stdlib_zstd.ZstdCompressor()
    return compressor.compress(data) + compressor.flush()

APP_DIR = Path(__file__).resolve().parents[1]
TEST_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(APP_DIR))
sys.path.insert(0, str(APP_DIR / "backend"))
sys.path.insert(0, str(TEST_DIR))

import chat_export as chat  # noqa: E402
from sns_snapshot import SnapshotCancelled  # noqa: E402
from test_contact_export import make_contact_db, make_head_db, png_bytes  # noqa: E402
import test_engine as fixtures  # noqa: E402

MSG_COLUMNS = ("local_id INTEGER PRIMARY KEY AUTOINCREMENT, server_id INTEGER, local_type INTEGER,"
               " sort_seq INTEGER, real_sender_id INTEGER, create_time INTEGER, status INTEGER,"
               " upload_status INTEGER, download_status INTEGER, server_seq INTEGER,"
               " origin_source INTEGER, source TEXT, message_content, compress_content TEXT,"
               " packed_info_data BLOB, WCDB_CT_message_content INTEGER DEFAULT NULL,"
               " WCDB_CT_source INTEGER DEFAULT NULL")


def make_shard(path: Path, names, conversations):
    """names: rowid order for senders; conversations: {username: [message tuples]}."""
    connection = sqlite3.connect(path)
    try:
        connection.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INTEGER)")
        for offset, name in enumerate(names, 1):
            connection.execute("INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(?,?,1)",
                               (offset, name))
        for username, messages in conversations.items():
            table = f"Msg_{hashlib.md5(username.encode('utf-8')).hexdigest()}"
            connection.execute(f'CREATE TABLE "{table}" ({MSG_COLUMNS})')
            for server_id, local_type, sort_seq, sender, create_time, content, marker in messages:
                connection.execute(
                    f'INSERT INTO "{table}"(server_id, local_type, sort_seq, real_sender_id,'
                    " create_time, message_content, WCDB_CT_message_content)"
                    " VALUES(?,?,?,?,?,?,?)",
                    (server_id, local_type, sort_seq, names.index(sender) + 1,
                     create_time, content, marker))
        connection.commit()
    finally:
        connection.close()


class ChatDiscoveryTests(unittest.TestCase):
    def test_message_shards_exclude_fts_and_resource_siblings(self):
        with fixtures.temp_workspace() as temporary:
            storage = Path(temporary) / "message"
            storage.mkdir()
            for name in ("message_0.db", "message_10.db", "message_fts.db",
                         "message_resource.db", "message_revoke.db"):
                (storage / name).write_bytes(b"\0" * 16)
            self.assertEqual([item.name for item in chat.message_shards(storage)],
                             ["message_0.db", "message_10.db"])

    def test_conversations_merge_across_shards(self):
        with fixtures.temp_workspace() as temporary:
            shard_one = Path(temporary) / "message_0.db"
            shard_two = Path(temporary) / "message_1.db"
            make_shard(shard_one, ["peer_a", "me"],
                       {"peer_a": [(11, 1, 1, "peer_a", 1613720921, "one", 0),
                                   (12, 1, 2, "me", 1613720999, "two", 0)]})
            make_shard(shard_two, ["peer_a", "peer_b", "me"],
                       {"peer_a": [(13, 1, 3, "peer_a", 1614000000, "three", 0)],
                        "peer_b": [(21, 1, 1, "peer_b", 1613900000, "four", 0)]})
            conversations = chat.discover_conversations([shard_one, shard_two])
            by_name = {item["username"]: item for item in conversations}
            self.assertEqual(by_name["peer_a"]["message_count"], 3)
            self.assertEqual(len(by_name["peer_a"]["shards"]), 2)
            self.assertEqual(by_name["peer_a"]["first_time"], 1613720921)
            self.assertEqual(by_name["peer_a"]["last_time"], 1614000000)
            self.assertEqual([item["username"] for item in conversations],
                             ["peer_a", "peer_b"], "sorted by latest message")

    def test_group_conversations_flagged_by_suffix(self):
        with fixtures.temp_workspace() as temporary:
            shard = Path(temporary) / "message_0.db"
            make_shard(shard, ["12345@chatroom", "me"],
                       {"12345@chatroom": [(31, 1, 1, "me", 1613720921, "hello", 0)]})
            conversations = chat.discover_conversations([shard])
            self.assertTrue(conversations[0]["is_group"])


class ChatMessageTests(unittest.TestCase):
    def test_messages_ordered_deduplicated_and_zstd_decoded(self):
        packed = _zstd_compress("打包的消息".encode("utf-8"))
        with fixtures.temp_workspace() as temporary:
            shard_one = Path(temporary) / "message_0.db"
            shard_two = Path(temporary) / "message_1.db"
            make_shard(shard_one, ["peer_a", "me"],
                       {"peer_a": [(11, 1, 1, "peer_a", 1613720921, "你好", 0),
                                   (13, 1, 3, "me", 1613720999, packed, 4)]})
            make_shard(shard_two, ["peer_a", "me"],
                       {"peer_a": [(12, 1, 2, "me", 1613720950, "第二 shard", 0),
                                   (13, 1, 9, "me", 1613720999, packed, 4)]})
            messages = chat.load_messages([shard_one, shard_two], "peer_a")
            self.assertEqual([item["sort_seq"] for item in messages], [1, 2, 3])
            self.assertEqual([item["content"] for item in messages],
                             ["你好", "第二 shard", "打包的消息"])
            self.assertEqual(messages[0]["sender"], "peer_a")
            self.assertEqual(messages[1]["sender"], "me")

    def test_sender_rowids_resolved_within_each_shard(self):
        with fixtures.temp_workspace() as temporary:
            shard_one = Path(temporary) / "message_0.db"
            shard_two = Path(temporary) / "message_1.db"
            # rowid 1 is a different person in each shard; a global mapping
            # would mistranslate one of the two messages.
            make_shard(shard_one, ["peer_a", "me"],
                       {"peer_a": [(11, 1, 1, "peer_a", 1, "from peer", 0)]})
            make_shard(shard_two, ["someone_else", "peer_a"],
                       {"peer_a": [(12, 1, 2, "someone_else", 2, "from groupmate", 0)]})
            messages = chat.load_messages([shard_one, shard_two], "peer_a")
            self.assertEqual([item["sender"] for item in messages], ["peer_a", "someone_else"])

    def test_infer_self_aggregates_usernames_across_shards(self):
        with fixtures.temp_workspace() as temporary:
            shard_one = Path(temporary) / "message_0.db"
            shard_two = Path(temporary) / "message_1.db"
            make_shard(shard_one, ["peer_a", "me"],
                       {"peer_a": [(11, 1, 1, "me", 1, "a", 0),
                                   (12, 1, 2, "me", 2, "b", 0),
                                   (13, 1, 3, "peer_a", 3, "c", 0)]})
            make_shard(shard_two, ["peer_b", "me"],
                       {"peer_b": [(21, 1, 1, "me", 4, "d", 0),
                                   (22, 1, 2, "peer_b", 5, "e", 0)]})
            self.assertEqual(chat._infer_self([shard_one, shard_two]), "me")

    def test_type_dispatch_and_appmsg_title(self):
        appmsg = "<msg><appmsg><title>分享的文章</title></appmsg></msg>"
        merged = (2000 << 32) | 49
        with fixtures.temp_workspace() as temporary:
            shard = Path(temporary) / "message_0.db"
            make_shard(shard, ["peer_a", "me"],
                       {"peer_a": [(41, 3, 1, "peer_a", 1, "", 0),
                                   (42, 34, 2, "peer_a", 2, "", 0),
                                   (43, 49, 3, "peer_a", 3, appmsg, 0),
                                   (44, merged, 4, "peer_a", 4, appmsg, 0),
                                   (45, 999, 5, "peer_a", 5, "raw", 0),
                                   (46, 10000, 6, "me", 6, "你撤回了一条消息", 0)]})
            messages = chat.load_messages([shard], "peer_a")
            self.assertEqual([item["kind"] for item in messages],
                             ["图片", "语音", "链接/文件", "链接/文件(子类型 2000)",
                              "未知类型 999", "系统"])
            self.assertEqual(messages[2]["summary"], "[链接/文件] 分享的文章")
            self.assertEqual(messages[4]["summary"], "[未知类型 999] raw",
                             "unknown types keep the raw body with a marker")
            self.assertEqual(messages[5]["summary"], "你撤回了一条消息")

    def test_appmsg_survives_bare_ampersand_and_reports_subtype(self):
        quoted = "<msg><appmsg><type>57</type><title>A & B 的讨论</title></appmsg></msg>"
        with fixtures.temp_workspace() as temporary:
            shard = Path(temporary) / "message_0.db"
            make_shard(shard, ["peer_a", "me"],
                       {"peer_a": [(51, 49, 1, "peer_a", 1, quoted, 0)]})
            messages = chat.load_messages([shard], "peer_a")
            self.assertEqual(messages[0]["summary"], "[引用] A & B 的讨论")

    def test_appmsg_survives_bare_angle_bracket_in_title(self):
        quoted = ("<msg><appmsg><type>57</type>"
                  "<title>引用内容 A < B 与 C > D</title></appmsg></msg>")
        with fixtures.temp_workspace() as temporary:
            shard = Path(temporary) / "message_0.db"
            make_shard(shard, ["peer_a", "me"],
                       {"peer_a": [(51, 49, 1, "peer_a", 1, quoted, 0)]})
            messages = chat.load_messages([shard], "peer_a")
            self.assertEqual(messages[0]["summary"], "[引用] 引用内容 A < B 与 C > D")

    def test_packed_type49_still_renders_card_summary(self):
        quoted = "<msg><appmsg><type>57</type><title>引用的一条消息</title></appmsg></msg>"
        merged = (2000 << 32) | 49
        with fixtures.temp_workspace() as temporary:
            shard = Path(temporary) / "message_0.db"
            make_shard(shard, ["peer_a", "me"],
                       {"peer_a": [(61, merged, 1, "peer_a", 1, quoted, 0)]})
            messages = chat.load_messages([shard], "peer_a")
            self.assertEqual(messages[0]["kind"], "链接/文件(子类型 2000)")
            self.assertEqual(messages[0]["summary"], "[引用] 引用的一条消息")

    def test_call_types_and_packed_types_have_readable_labels_and_summaries(self):
        connected = ('<voipmsg type="VoIPBubbleMsg"><VoIPBubbleMsg><msg>通话时长 00:08</msg>'
                     '<duration>0</duration><roomid>900000001</roomid></VoIPBubbleMsg></voipmsg>')
        declined = '<voip><msg>对方已拒绝</msg><identity>private-identity</identity></voip>'
        packed_type = (7 << 32) | 50
        with fixtures.temp_workspace() as temporary:
            shard = Path(temporary) / "message_0.db"
            make_shard(shard, ["peer_a"], {"peer_a": [
                (11, 50, 1, "peer_a", 1700000000, connected, 0),
                (12, 64, 2, "peer_a", 1700000001, declined, 0),
                (13, packed_type, 3, "peer_a", 1700000002, connected, 0)]})
            before = shard.read_bytes()
            messages = chat.load_messages([shard], "peer_a")
            self.assertEqual([row["base_type"] for row in messages], [50, 64, 50])
            self.assertEqual([row["kind"] for row in messages], ["通话", "通话", "通话(子类型 7)"])
            self.assertEqual([row["summary"] for row in messages], ["通话时长 00:08", "对方已拒绝", "通话时长 00:08"])
            self.assertEqual([row["content"] for row in messages], [connected, declined, connected])
            self.assertEqual(messages[0]["content_fields"]["duration_ms"], 8000)
            self.assertEqual(shard.read_bytes(), before)

    def test_decode_errors_preserve_position_and_original_recovery_bytes(self):
        valid = _zstd_compress("正确解压 🌿".encode("utf-8"), write_content_size=False)
        invalid = chat.ZSTD_MAGIC + b"not-a-frame\xff\x00"
        truncated = valid[:-2]
        invalid_utf8 = b"\xff\xfeprivate-content"
        with fixtures.temp_workspace() as temporary:
            shard = Path(temporary) / "message_0.db"
            make_shard(shard, ["peer_a"], {"peer_a": [
                (1, 1, 1, "peer_a", 1, "之前的消息", 0),
                (2, 1, 2, "peer_a", 2, invalid, 4),
                (3, 1, 3, "peer_a", 3, truncated, 4),
                (4, 1, 4, "peer_a", 4, invalid_utf8, 0),
                (5, 1, 5, "peer_a", 5, 123, 0),
                (6, 1, 6, "peer_a", 6, valid, 4),
                (7, 1, 7, "peer_a", 7, None, 0),
                (8, 1, 8, "peer_a", 8, "之后的消息", 0),
            ]})
            stdout, stderr = io.StringIO(), io.StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                messages = chat.load_messages([shard], "peer_a")
            self.assertEqual([item["server_id"] for item in messages], list(range(1, 9)))
            self.assertEqual([item["sort_seq"] for item in messages], list(range(1, 9)))
            self.assertEqual([item["parse_status"] for item in messages],
                             ["ok", "error", "error", "error", "error", "ok", "ok", "ok"])
            for index, source_bytes in ((1, invalid), (2, truncated), (3, invalid_utf8), (4, b"123")):
                error = messages[index]
                self.assertEqual(error["content"], "")
                self.assertEqual(error["parse_error"], "内容解码失败")
                self.assertEqual(error["summary"], "[不可解析] 内容解码失败")
                self.assertEqual(base64.b64decode(error["raw_content_b64"]), source_bytes)
            self.assertEqual(messages[5]["content"], "正确解压 🌿")
            self.assertEqual(messages[6]["content"], "")
            self.assertNotIn("parse_error", messages[6])
            self.assertEqual(messages[-1]["content"], "之后的消息")
            self.assertEqual(stdout.getvalue(), "")
            self.assertEqual(stderr.getvalue(), "")

    def test_cancellation_and_unexpected_decoder_errors_are_not_swallowed(self):
        with fixtures.temp_workspace() as temporary:
            shard = Path(temporary) / "message_0.db"
            make_shard(shard, ["peer_a"], {"peer_a": [
                (1, 1, 1, "peer_a", 1, "第一条", 0),
                (2, 1, 2, "peer_a", 2, "第二条", 0),
            ]})
            cancel = threading.Event()
            original = chat._message_text

            def decode_and_cancel(raw, marker):
                text = original(raw, marker)
                cancel.set()
                return text

            with mock.patch.object(chat, "_message_text", side_effect=decode_and_cancel) as decode:
                with self.assertRaises(SnapshotCancelled):
                    chat.load_messages([shard], "peer_a", cancel)
                self.assertEqual(decode.call_count, 1)
            with mock.patch.object(chat, "_message_text", side_effect=RuntimeError("synthetic decoder fault")):
                with self.assertRaisesRegex(RuntimeError, "synthetic decoder fault"):
                    chat.load_messages([shard], "peer_a")


class ChatExportTests(unittest.TestCase):
    def test_markdown_export_writes_manifest_and_conversation_logs(self):
        with fixtures.temp_workspace() as temporary:
            shard = Path(temporary) / "message_0.db"
            make_shard(shard, ["peer_a", "me"],
                       {"peer_a": [(11, 1, 1, "peer_a", 1613720921, "你好", 0),
                                   (12, 3, 2, "me", 1613720999, "", 0)],
                        "me": [(21, 1, 1, "me", 1613720800, "note to self", 0)]})
            out = Path(temporary) / "export"
            report = chat.export_markdown([shard], out)
            self.assertEqual(report["conversations"], 2)
            self.assertEqual(report["messages"], 3)
            manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["domain"], "chat")
            peer_a = next(item for item in manifest["conversations"]
                          if item["username"] == "peer_a")
            log = (out / peer_a["dir"] / "messages.md").read_text(encoding="utf-8")
            self.assertRegex(log, r"用户 [0-9a-f]{4}（文本）：你好",
                             "markdown labels stay anonymous without a cached name")
            self.assertIn("[图片]", log)
            self.assertNotIn("（空消息）", log.split("图片")[1])

    def test_export_can_filter_one_conversation(self):
        with fixtures.temp_workspace() as temporary:
            shard = Path(temporary) / "message_0.db"
            make_shard(shard, ["peer_a", "peer_b", "me"],
                       {"peer_a": [(11, 1, 1, "peer_a", 1, "one", 0)],
                        "peer_b": [(21, 1, 1, "peer_b", 2, "two", 0)]})
            out = Path(temporary) / "export"
            report = chat.export_markdown([shard], out, username="peer_a")
            self.assertEqual(report["conversations"], 1)
            manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual([item["username"] for item in manifest["conversations"]], ["peer_a"])

    def test_export_can_filter_selected_conversations(self):
        with fixtures.temp_workspace() as temporary:
            shard = Path(temporary) / "message_0.db"
            make_shard(shard, ["peer_a", "peer_b", "peer_c", "me"],
                       {"peer_a": [(11, 1, 1, "peer_a", 1, "one", 0)],
                        "peer_b": [(21, 1, 1, "peer_b", 2, "two", 0)],
                        "peer_c": [(31, 1, 1, "peer_c", 3, "three", 0)]})
            out = Path(temporary) / "markdown"
            report = chat.export_markdown([shard], out, usernames=["peer_a", "peer_c"])
            self.assertEqual(report["conversations"], 2)
            manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(sorted(item["username"] for item in manifest["conversations"]),
                             ["peer_a", "peer_c"])
            html_out = Path(temporary) / "html"
            report = chat.export_html([shard], html_out, usernames=["peer_b"])
            self.assertEqual(report["conversations"], 1)
            pages = list((html_out / "conversations").rglob("pages/*.html"))
            self.assertEqual(len(pages), 1)
            self.assertIn("two", pages[0].read_text(encoding="utf-8"))

    def test_selective_reexport_merges_previous_manifest(self):
        with fixtures.temp_workspace() as temporary:
            shard = Path(temporary) / "message_0.db"
            make_shard(shard, ["peer_a", "peer_b"],
                       {"peer_a": [(11, 1, 1, "peer_a", 1, "one", 0)],
                        "peer_b": [(21, 1, 1, "peer_b", 2, "two", 0)]})
            out = Path(temporary) / "export"
            full = chat.export_markdown([shard], out)
            self.assertEqual(full["conversations"], 2)
            newer = Path(temporary) / "message_1.db"
            make_shard(newer, ["peer_a", "me"],
                       {"peer_a": [(31, 1, 1, "me", 3, "reply", 0)]})
            report = chat.export_markdown([shard, newer], out, usernames=["peer_a"])
            self.assertEqual(report["conversations"], 2,
                             "子集重导后清单应仍覆盖全部会话")
            manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
            by_name = {item["username"]: item for item in manifest["conversations"]}
            self.assertEqual(by_name["peer_a"]["message_count"], 2,
                             "重导会话的清单条目应反映新消息")
            self.assertEqual(by_name["peer_b"]["message_count"], 1,
                             "未涉及的旧条目应保留")
            kept_log = (out / by_name["peer_b"]["dir"] / "messages.md").read_text(encoding="utf-8")
            self.assertIn("two", kept_log)

    def test_stale_and_corrupt_previous_manifest_falls_back_cleanly(self):
        with fixtures.temp_workspace() as temporary:
            shard = Path(temporary) / "message_0.db"
            make_shard(shard, ["peer_a", "peer_b"],
                       {"peer_a": [(11, 1, 1, "peer_a", 1, "one", 0)],
                        "peer_b": [(21, 1, 1, "peer_b", 2, "two", 0)]})
            out = Path(temporary) / "export"
            chat.export_markdown([shard], out)
            stale_entry_dir = out / "conversations" / hashlib.md5(b"peer_b").hexdigest()
            self.assertTrue(stale_entry_dir.is_dir())
            (out / "manifest.json").write_text("{broken", encoding="utf-8")
            report = chat.export_markdown([shard], out)
            self.assertEqual(report["conversations"], 2, "损坏清单按全新导出处理")

            chat.export_markdown([shard], out)
            stale_manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
            stale_entry = next(item for item in stale_manifest["conversations"]
                               if item["username"] == "peer_b")
            (out / stale_entry["dir"]).rename(out / "conversations" / ("0" * 32))
            report = chat.export_markdown([shard], out, username="peer_a")
            self.assertEqual(report["conversations"], 1,
                             "目录已丢失的旧条目不得留在清单里")

    def test_json_export_keeps_full_text_and_labels(self):
        with fixtures.temp_workspace() as temporary:
            shard = Path(temporary) / "message_0.db"
            make_shard(shard, ["peer_a", "me"],
                       {"peer_a": [(11, 1, 1, "peer_a", 1613720921, "你好", 0),
                                   (12, 3, 2, "me", 1613720999, "", 0)]})
            out = Path(temporary) / "export"
            seen = []
            report = chat.export_json([shard], out, usernames=["peer_a"],
                                      progress=lambda done, total: seen.append((done, total)))
            self.assertEqual(report["conversations"], 1)
            self.assertEqual(report["messages"], 2)
            self.assertEqual(seen, [(1, 1)])
            manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["render"], "json")
            conversation = json.loads((out / manifest["conversations"][0]["dir"] /
                                       "messages.json").read_text(encoding="utf-8"))
            self.assertEqual(conversation["username"], "peer_a")
            kinds = [message["kind"] for message in conversation["messages"]]
            self.assertEqual(kinds, ["文本", "图片"])
            self.assertEqual(conversation["messages"][0]["content"], "你好")
            self.assertEqual(conversation["messages"][0]["sender_username"], "peer_a")


class ChatRawRecordTests(unittest.TestCase):
    RENDERERS = (("html", chat.export_html), ("markdown", chat.export_markdown),
                 ("json", chat.export_json))

    def test_all_exports_add_clear_content_without_changing_protocol_source(self):
        notice = ('<sysmsg type="revokemsg"><revokemsg><newmsgid>protocol-only-999</newmsgid>'
                  '<replacemsg><![CDATA[小林撤回了一条消息\n🌿]]></replacemsg></revokemsg></sysmsg>')
        text = '第一行 A < B & C\n第二行\n<msgsource><atuserlist>protocol-only-peer</atuserlist></msgsource>'
        link = ('<msg><appmsg><type>5</type><title><![CDATA[可读标题 A & B]]></title>'
                '<des>完整介绍\n第二行</des><url>https://example.invalid/protocol-only-url</url>'
                '<appattach><aeskey>protocol-only-key</aeskey></appattach></appmsg></msg>')
        source_texts = [notice, text, link]
        expected = ['小林撤回了一条消息\n🌿', '第一行 A < B & C\n第二行',
                    '可读标题 A & B\n完整介绍\n第二行']
        with fixtures.temp_workspace() as temporary:
            root = Path(temporary)
            shard = root / "message_0.db"
            make_shard(shard, ["peer_a"], {"peer_a": [
                (1, 10002, 1, "peer_a", 1700000000, notice, 0),
                (2, 1, 2, "peer_a", 1700000001, text, 0),
                (3, 49, 3, "peer_a", 1700000002, link, 0)]})
            before = shard.read_bytes()
            for render, exporter in self.RENDERERS:
                with self.subTest(render=render):
                    output = root / render
                    exporter([shard], output)
                    manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
                    records = [json.loads(line) for line in
                               (output / manifest["conversations"][0]["data"]).read_text(encoding="utf-8").splitlines()]
                    self.assertEqual([row["content"] for row in records], source_texts)
                    self.assertEqual([row["content_text"] for row in records], expected)
                    self.assertTrue(all(row["content_format"] == "wechat_xml" for row in records))
                    self.assertTrue(all(row["content_parse_status"] == "ok" for row in records))
                    self.assertEqual(records[2]["content_fields"]["app_type"], 5)
                    self.assertEqual(records[2]["content_fields"]["url"], "https://example.invalid/protocol-only-url")
                    for record in records:
                        self.assertNotIn("protocol-only-", record["summary"])
                        self.assertNotIn("protocol-only-", record["content_text"])
                    if render == "html":
                        page = (output / manifest["conversations"][0]["dir"] / "index.html").read_text(encoding="utf-8")
                        self.assertIn("小林撤回了一条消息", page)
                        self.assertNotIn("&lt;sysmsg", page)
                        self.assertNotIn("&lt;msgsource", page)
                        self.assertNotIn("protocol-only-key", page)
                    elif render == "markdown":
                        page = (output / manifest["conversations"][0]["dir"] / "messages.md").read_text(encoding="utf-8")
                        self.assertNotIn("<sysmsg", page)
                        self.assertNotIn("<msgsource", page)
            self.assertEqual(shard.read_bytes(), before)

    def test_legacy_readable_derivation_keeps_authored_markup_and_raw_record(self):
        source = {"base_type": 1, "kind": "文本", "parse_status": "ok",
                  "content": '<b>用户代码</b> A < B & C\r\n🙂', "summary": "过时摘要"}
        before = dict(source)
        derived = chat.readable_record(source)
        self.assertEqual(source, before)
        self.assertEqual(derived["content"], source["content"])
        self.assertEqual(derived["content_text"], source["content"])
        self.assertEqual(derived["content_format"], "text")
        explicitly_empty = chat.readable_record({**source, "content_text": "", "content_format": "wechat_xml"})
        self.assertEqual(explicitly_empty["content_text"], "")
        self.assertEqual(explicitly_empty["summary"], "（空消息）")
        failed = chat.readable_record({**source, "parse_status": "error", "content_text": "过时的成功正文"})
        self.assertEqual(failed["content_text"], "[不可解析] 内容解码失败")
        self.assertEqual(failed["content_parse_status"], "unsupported")

    def test_legacy_voip_json_rederives_existing_raw_readable_fields_without_mutation(self):
        bubble = ('<voipmsg type="VoIPBubbleMsg"><VoIPBubbleMsg><msg>通话时长 00:08</msg>'
                  '<roomid>900000001</roomid><identity>private-identity</identity>'
                  '</VoIPBubbleMsg></voipmsg>')
        for base_type, group in ((50, False), (64, False), (50, True), (64, True)):
            with self.subTest(base_type=base_type, group=group):
                raw = "groupmate:\r\n" + bubble if group else bubble
                source = {"schema": 1, "message_id": "stable-message-id", "server_id": "9007199254740993",
                          "sort_seq": "1", "local_type": str(base_type), "base_type": base_type,
                          "kind": "未知类型 " + str(base_type), "parse_status": "ok", "content": raw,
                          "content_text": bubble, "content_format": "text", "content_parse_status": "unsupported",
                          "content_fields": {"group_sender_protocol_prefix": "groupmate"} if group else {},
                          "summary": raw, "sender_username": "groupmate" if group else "peer_a",
                          "conversation_username": "group@chatroom" if group else "peer_a"}
                before = json.dumps(source, ensure_ascii=False, sort_keys=True)
                derived = chat.readable_record(source)
                self.assertEqual(json.dumps(source, ensure_ascii=False, sort_keys=True), before)
                self.assertEqual(derived["content"], raw)
                self.assertEqual(derived["content_text"], "通话时长 00:08")
                self.assertEqual(derived["summary"], "通话时长 00:08")
                self.assertEqual(derived["kind"], "通话")
                self.assertEqual(derived["content_fields"]["kind"], "call")
                self.assertEqual(derived["content_fields"]["duration_ms"], 8000)
                self.assertEqual(derived["message_id"], source["message_id"])
                self.assertEqual(derived["server_id"], source["server_id"])
                if group:
                    self.assertEqual(derived["content_fields"]["group_sender_protocol_prefix"], "groupmate")
        legacy = {"local_type": str((7 << 32) | 50), "kind": "未知类型", "parse_status": "ok",
                  "content": bubble, "content_text": bubble, "content_fields": {}, "summary": bubble}
        derived = chat.readable_record(legacy)
        self.assertEqual(derived["content_text"], "通话时长 00:08")
        self.assertEqual(derived["kind"], "通话(子类型 7)")
        ordinary = {"base_type": 1, "kind": "文本", "parse_status": "ok", "content": bubble,
                    "content_text": bubble, "content_fields": {}, "summary": bubble}
        self.assertEqual(chat.readable_record(ordinary)["content_text"], bubble)

    def test_legacy_voip_render_and_raw_writer_use_clear_fields_and_preserve_source(self):
        source = ('<voipmsg type="VoIPBubbleMsg"><VoIPBubbleMsg><msg>通话时长 00:08</msg>'
                  '<roomid>900000001</roomid><identity>private-identity</identity>'
                  '</VoIPBubbleMsg></voipmsg>')
        message = {"server_id": 11, "sort_seq": 1, "local_type": 50, "base_type": 50,
                   "kind": "未知类型 50", "sender": "peer_a", "time": 1700000000,
                   "content": source, "content_text": source, "content_fields": {},
                   "content_format": "text", "content_parse_status": "unsupported",
                   "summary": source, "parse_status": "ok"}
        before = json.dumps(message, ensure_ascii=False, sort_keys=True)
        page = chat._bubble(message, "peer_a", None, False, contacts={})
        self.assertIn("通话时长 00:08", page)
        self.assertNotIn("未知类型", page)
        self.assertNotIn("900000001", page)
        self.assertNotIn("private-identity", page)
        record = chat._message_record(message, {})
        self.assertEqual(record["content"], source)
        self.assertEqual(record["content_text"], "通话时长 00:08")
        self.assertEqual(record["summary"], "通话时长 00:08")
        self.assertEqual(record["kind"], "通话")
        self.assertEqual(record["server_id"], "11")
        self.assertEqual(record["local_type"], "50")
        self.assertEqual(json.dumps(message, ensure_ascii=False, sort_keys=True), before)

    def test_current_readable_records_reuse_fields_without_reparsing_normal_messages(self):
        plain = "普通合成正文 A < B & C"
        authored = '<voip><msg>用户手写 XML</msg></voip>'
        current_call = {"kind": "call", "description": "通话时长 00:08", "duration_ms": 8000}
        records = (
            {"base_type": 1, "kind": "文本", "parse_status": "ok", "content": plain,
             "content_text": plain, "content_fields": {}},
            {"base_type": 1, "kind": "文本", "parse_status": "ok", "content": authored,
             "content_text": authored, "content_fields": {}},
            {"base_type": 50, "kind": "通话", "parse_status": "ok",
             "content": '<voip><msg>通话时长 00:08</msg></voip>',
             "content_text": "通话时长 00:08", "content_format": "wechat_xml", "content_fields": current_call},
        )
        with mock.patch.object(chat, "parse_message_content", side_effect=AssertionError("Existing readable fields must be reused")):
            for record in records:
                with self.subTest(base_type=record["base_type"], text=record["content_text"]):
                    self.assertEqual(chat.readable_record(record)["content_text"], record["content_text"])

    def test_all_exports_keep_voip_source_and_render_only_human_call_text(self):
        connected = ('<voipmsg type="VoIPBubbleMsg"><VoIPBubbleMsg><msg>通话时长 00:08</msg>'
                     '<roomid>900000001</roomid><identity>private-identity</identity>'
                     '</VoIPBubbleMsg></voipmsg>')
        declined = '<voip><msg>对方已拒绝</msg><roomkey>private-key</roomkey></voip>'
        authored = '<voip><msg>用户手写 XML</msg></voip>'
        with fixtures.temp_workspace() as temporary:
            root = Path(temporary)
            shard = root / "message_0.db"
            make_shard(shard, ["peer_a"], {"peer_a": [
                (11, 50, 1, "peer_a", 1700000000, connected, 0),
                (12, 64, 2, "peer_a", 1700000001, declined, 0),
                (13, 1, 3, "peer_a", 1700000002, authored, 0)]})
            before = shard.read_bytes()
            for render, exporter in self.RENDERERS:
                with self.subTest(render=render):
                    output = root / render
                    exporter([shard], output)
                    manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
                    folder = output / manifest["conversations"][0]["dir"]
                    records = [json.loads(line) for line in
                               (output / manifest["conversations"][0]["data"]).read_text(encoding="utf-8").splitlines()]
                    self.assertEqual([row["content"] for row in records], [connected, declined, authored])
                    self.assertEqual([row["content_text"] for row in records], ["通话时长 00:08", "对方已拒绝", authored])
                    self.assertEqual([row["kind"] for row in records], ["通话", "通话", "文本"])
                    if render in ("html", "markdown"):
                        page = (folder / ("index.html" if render == "html" else "messages.md")).read_text(encoding="utf-8")
                        self.assertIn("通话时长 00:08", page)
                        self.assertIn("对方已拒绝", page)
                        self.assertIn("用户手写 XML", page)
                        for private_value in ("900000001", "private-identity", "private-key", "未知类型"):
                            self.assertNotIn(private_value, page)
            self.assertEqual(shard.read_bytes(), before)

    def test_all_renders_keep_exact_text_safe_integer_strings_and_local_only_records(self):
        identifier = 9007199254740993
        packed_type = (2097153 << 32) | 49
        text = '中文 🌏 e\u0301\r\n第二行\n引号"与反斜线\\\t尾行'
        card = ('<msg><appmsg><type>57</type><title><![CDATA[引用 A & B]]></title>'
                '<private-field>raw-tech-field</private-field></appmsg></msg>')
        packed = _zstd_compress("无长度头的压缩消息".encode("utf-8"), write_content_size=False)
        with fixtures.temp_workspace() as temporary:
            root = Path(temporary)
            first, second = root / "message_0.db", root / "message_1.db"
            make_shard(first, ["peer_a", "me"], {"peer_a": [
                (identifier, 1, identifier, "peer_a", 1700000000, text, 0),
                (0, packed_type, identifier + 1, "me", 1700000001, card, 0),
                (None, 1, identifier + 2, "peer_a", None, "缺少服务器 ID", 0),
                (None, 1, identifier + 3, "peer_a", 1700000003, packed, 4),
            ]})
            make_shard(second, ["me", "peer_a"], {"peer_a": [
                (identifier, 1, identifier + 4, "peer_a", 1700000000, "分片迁移的重复副本", 0),
                (0, 1, identifier + 5, "peer_a", 1700000005, "另一个本地消息", 0),
            ]})
            contact = root / "contact.db"
            make_contact_db(contact, people=[
                (1, "peer_a", "", "备注甲", "昵称甲", 0, 0, None),
                (2, "me", "", "本人", "昵称乙", 0, 0, None),
            ])
            source_hashes = [hashlib.sha256(path.read_bytes()).digest() for path in (first, second, contact)]
            expected = None
            for name, export in self.RENDERERS:
                with self.subTest(render=name):
                    out = root / name
                    report = export([first, second], out, contact_snapshot=contact)
                    self.assertEqual(report["messages"], 5)
                    self.assertEqual(report["decode_errors"], 0)
                    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
                    self.assertEqual(manifest["format_version"], 1)
                    self.assertEqual(manifest["record_schema_version"], 1)
                    entry = manifest["conversations"][0]
                    self.assertEqual(entry["data"], entry["dir"] + "/messages.jsonl")
                    self.assertEqual(entry["decode_errors"], 0)
                    raw = (out / entry["data"]).read_bytes()
                    self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
                    self.assertEqual(len(raw.splitlines()), 5, "embedded line breaks must stay escaped inside each JSON record")
                    records = [json.loads(line) for line in raw.decode("utf-8").splitlines()]
                    self.assertEqual(records[0]["content"], text)
                    self.assertEqual(records[0]["sender_username"], "peer_a")
                    self.assertEqual(records[0]["sender"], "备注甲")
                    self.assertEqual(records[1]["content"], card, "raw XML must not be replaced by its readable card title")
                    self.assertEqual(records[1]["local_type"], str(packed_type))
                    self.assertEqual(records[1]["base_type"], 49)
                    self.assertEqual(records[3]["content"], "无长度头的压缩消息")
                    self.assertEqual([row["server_id"] for row in records], [str(identifier), "", "", "", ""])
                    self.assertEqual([row["sort_seq"] for row in records],
                                     [str(identifier + offset) for offset in (0, 1, 2, 3, 5)])
                    self.assertIsNone(records[2]["time"])
                    for row in records:
                        self.assertEqual(row["parse_status"], "ok")
                        self.assertNotIn("raw_content_b64", row)
                        self.assertNotIn("parse_error", row)
                    if expected is None:
                        expected = records
                    self.assertEqual(records, expected, "all presentation formats must share the same raw schema")
                    if name == "json":
                        payload = json.loads((out / entry["dir"] / "messages.json").read_text(encoding="utf-8"))
                        self.assertEqual(payload["record_schema_version"], 1)
                        self.assertEqual(payload["messages"], records)
            self.assertEqual([hashlib.sha256(path.read_bytes()).digest() for path in (first, second, contact)], source_hashes)

    def test_each_render_marks_decode_failures_and_exports_the_surrounding_messages(self):
        damaged = chat.ZSTD_MAGIC + b"synthetic-private-corrupt-payload\xff"
        with fixtures.temp_workspace() as temporary:
            root = Path(temporary)
            shard = root / "message_0.db"
            make_shard(shard, ["peer_a"], {"peer_a": [
                (1, 1, 1, "peer_a", 1700000000, "之前正常", 0),
                (2, 1, 2, "peer_a", 1700000001, damaged, 4),
                (3, 1, 3, "peer_a", 1700000002, "之后正常", 0),
            ]})
            for name, export in self.RENDERERS:
                with self.subTest(render=name):
                    out = root / name
                    stdout, stderr = io.StringIO(), io.StringIO()
                    with redirect_stdout(stdout), redirect_stderr(stderr):
                        report = export([shard], out)
                    self.assertEqual(report["messages"], 3)
                    self.assertEqual(report["decode_errors"], 1)
                    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
                    entry = manifest["conversations"][0]
                    self.assertEqual(entry["decode_errors"], 1)
                    records = [json.loads(line) for line in (out / entry["data"]).read_text(encoding="utf-8").splitlines()]
                    self.assertEqual([row["content"] for row in records], ["之前正常", "", "之后正常"])
                    self.assertEqual(records[1]["parse_status"], "error")
                    self.assertEqual(records[1]["parse_error"], "内容解码失败")
                    self.assertEqual(base64.b64decode(records[1]["raw_content_b64"]), damaged)
                    self.assertEqual(records[1]["raw_content_storage"], "blob")
                    self.assertEqual(stdout.getvalue(), "")
                    self.assertEqual(stderr.getvalue(), "")
                    page_name = {"html": "index.html", "markdown": "messages.md", "json": "messages.json"}[name]
                    document = (out / entry["dir"] / page_name).read_text(encoding="utf-8")
                    self.assertIn("之前正常", document)
                    self.assertIn("之后正常", document)
                    self.assertIn("不可解析", document)
                    self.assertNotIn("synthetic-private-corrupt-payload", document)
                    if name == "json":
                        self.assertEqual(json.loads(document)["messages"], records)
                    else:
                        self.assertNotIn(records[1]["raw_content_b64"], document)

    def test_selective_reexport_retains_unselected_raw_files_and_decode_counts(self):
        with fixtures.temp_workspace() as temporary:
            root = Path(temporary)
            first, second = root / "message_0.db", root / "message_1.db"
            make_shard(first, ["peer_a", "peer_b"], {
                "peer_a": [(1, 1, 1, "peer_a", 1, "首条", 0)],
                "peer_b": [(2, 1, 1, "peer_b", 2, chat.ZSTD_MAGIC + b"bad", 4)],
            })
            make_shard(second, ["peer_a"], {"peer_a": [(3, 1, 2, "peer_a", 3, "新消息", 0)]})
            for name, export in self.RENDERERS:
                with self.subTest(render=name):
                    out = root / name
                    export([first], out)
                    before = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
                    kept = next(row for row in before["conversations"] if row["username"] == "peer_b")
                    path = out / kept["data"]
                    original, modified = path.read_bytes(), path.stat().st_mtime_ns
                    report = export([first, second], out, usernames=["peer_a"])
                    after = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
                    entries = {entry["username"]: entry for entry in after["conversations"]}
                    self.assertEqual(report["messages"], 3)
                    self.assertEqual(report["decode_errors"], 1)
                    self.assertEqual(entries["peer_b"], kept)
                    self.assertEqual(path.read_bytes(), original)
                    self.assertEqual(path.stat().st_mtime_ns, modified)
                    updated = (out / entries["peer_a"]["data"]).read_text(encoding="utf-8").splitlines()
                    self.assertEqual([json.loads(line)["content"] for line in updated], ["首条", "新消息"])

    def test_atomic_raw_writer_preserves_previous_copy_on_cancel_or_io_failure(self):
        with fixtures.temp_workspace() as temporary:
            root = Path(temporary)
            shard = root / "message_0.db"
            make_shard(shard, ["peer_a"], {"peer_a": [
                (1, 1, 1, "peer_a", 1, "第一条", 0),
                (2, 1, 2, "peer_a", 2, "第二条", 0),
            ]})
            messages = chat.load_messages([shard], "peer_a")
            folder = root / "conversation"
            folder.mkdir()
            destination = folder / "messages.jsonl"
            previous = b'{"previous":"complete copy"}\n'
            destination.write_bytes(previous)
            cancel = threading.Event()
            original_record = chat._message_record

            def record_then_cancel(message, contacts):
                record = original_record(message, contacts)
                cancel.set()
                return record

            with mock.patch.object(chat, "_message_record", side_effect=record_then_cancel):
                with self.assertRaises(SnapshotCancelled):
                    chat._write_message_records(folder, messages, {}, cancel)
            self.assertEqual(destination.read_bytes(), previous)
            self.assertEqual(list(folder.glob(".messages-*.jsonl.tmp")), [])
            for operation in ("fsync", "replace"):
                with self.subTest(failing_operation=operation):
                    with mock.patch.object(chat.os, operation, side_effect=OSError("synthetic write failure")):
                        with self.assertRaises(OSError):
                            chat._write_message_records(folder, messages, {})
                    self.assertEqual(destination.read_bytes(), previous)
                    self.assertEqual(list(folder.glob(".messages-*.jsonl.tmp")), [])
            chat._write_message_records(folder, messages, {})
            records = [json.loads(line) for line in destination.read_text(encoding="utf-8").splitlines()]
            self.assertEqual([row["content"] for row in records], ["第一条", "第二条"])


class ChatHtmlTests(unittest.TestCase):
    def _shard(self, temporary: Path, name="message_0.db"):
        shard = Path(temporary) / name
        make_shard(shard, ["peer_a", "me"],
                   {"peer_a": [(11, 1, 1, "peer_a", 1613720921, "<script>alert(1)</script>", 0),
                               (12, 1, 2, "me", 1613720950, "我的回复", 0),
                               (13, 10000, 3, "me", 1613720999, "你撤回了一条消息", 0)]})
        return shard

    def test_html_pages_bubbles_and_escaping(self):
        with fixtures.temp_workspace() as temporary:
            shard = self._shard(temporary)
            out = Path(temporary) / "export"
            report = chat.export_html([shard], out, username="peer_a")
            self.assertEqual(report["pages"], 1)
            index = (out / "conversations" /
                     hashlib.md5(b"peer_a").hexdigest() / "index.html").read_text(encoding="utf-8")
            self.assertIn("会话列表", index)
            self.assertNotIn("<script>", index, "message bodies must be escaped")
            self.assertIn("&lt;script&gt;", index)
            self.assertIn('class="msg right"', index, "the most frequent sender renders on the right")
            self.assertIn('class="msg left"', index)
            self.assertIn('class="system"', index)
            self.assertNotIn(" · 文本<", index, "text bubbles skip the noisy kind label")

    def test_html_selective_reexport_merges_previous_manifest(self):
        with fixtures.temp_workspace() as temporary:
            shard = Path(temporary) / "message_0.db"
            make_shard(shard, ["peer_a", "peer_b"],
                       {"peer_a": [(11, 1, 1, "peer_a", 1613720921, "one", 0)],
                        "peer_b": [(21, 1, 1, "peer_b", 1613720950, "two", 0)]})
            out = Path(temporary) / "export"
            chat.export_html([shard], out)
            newer = Path(temporary) / "message_1.db"
            make_shard(newer, ["peer_a", "me"],
                       {"peer_a": [(31, 1, 1, "me", 1613720999, "reply", 0)]})
            report = chat.export_html([shard, newer], out, usernames=["peer_a"])
            self.assertEqual(report["conversations"], 2)
            manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
            by_name = {item["username"]: item for item in manifest["conversations"]}
            self.assertEqual(by_name["peer_a"]["message_count"], 2)
            self.assertEqual(by_name["peer_b"]["message_count"], 1, "旧条目保留")
            session_index = (out / "index.html").read_text(encoding="utf-8")
            self.assertIn(f"conversations/{hashlib.md5(b'peer_b').hexdigest()}/index.html",
                          session_index, "合并的旧会话仍出现在会话列表")
            kept_page = (out / by_name["peer_b"]["page"]).read_text(encoding="utf-8")
            self.assertIn("two", kept_page)

    def test_media_placeholders_show_size(self):
        image = ("<msg><img aeskey=\"k\" encryver=\"1\""
                 " cdnthumburl=\"3057thumbtoken\""
                 " cdnmidimgurl=\"3057midtoken\""
                 " cdnthumblength=\"4715\" length=\"1264640\" md5=\"abc\"/></msg>")
        video = ("<msg><videomsg aeskey=\"k\" cdnvideourl=\"3057videotoken\""
                 " length=\"262144\"/></msg>")
        merged = (6 << 32) | 49
        file_card = ("<msg><appmsg><type>6</type><title>报告.pdf</title>"
                     "<filemsg><totallen>1048576</totallen></filemsg>"
                     "</appmsg></msg>")
        with fixtures.temp_workspace() as temporary:
            shard = Path(temporary) / "message_0.db"
            make_shard(shard, ["peer_a", "me"],
                       {"peer_a": [(71, 3, 1, "peer_a", 1, image, 0),
                                   (72, 43, 2, "peer_a", 2, video, 0),
                                   (73, merged, 3, "peer_a", 3, file_card, 0)]})
            out = Path(temporary) / "export"
            chat.export_html([shard], out, username="peer_a")
            page = (out / "conversations" /
                    hashlib.md5(b"peer_a").hexdigest() / "index.html").read_text(encoding="utf-8")
            self.assertIn("[图片] · 1.2 MB", page, "full length wins over thumb length")
            self.assertIn("[视频] · 256.0 KB", page)
            self.assertIn("[文件] 报告.pdf · 1.0 MB", page)
            self.assertNotIn("3057thumbtoken", page, "cdn tokens stay out of the html")
            self.assertNotIn("3057videotoken", page)

    def test_oversized_month_splits_into_pages(self):
        with fixtures.temp_workspace() as temporary:
            shard = Path(temporary) / "message_0.db"
            messages = [(100 + index, 1, index + 1, "peer_a", 1613720921 + index, f"m{index}", 0)
                        for index in range(chat.MONTH_PAGE_LIMIT + 1)]
            make_shard(shard, ["peer_a", "me"], {"peer_a": messages})
            out = Path(temporary) / "export"
            report = chat.export_html([shard], out, username="peer_a")
            self.assertEqual(report["pages"], 2)
            folder = out / "conversations" / hashlib.md5(b"peer_a").hexdigest() / "pages"
            first = (folder / "2021-02-p1.html").read_text(encoding="utf-8")
            second = (folder / "2021-02-p2.html").read_text(encoding="utf-8")
            self.assertIn("下一页", first)
            self.assertIn("上一页", second)
            self.assertIn("第 1 / 2 页", first, "split pages show their position")

    def test_root_index_links_conversations(self):
        with fixtures.temp_workspace() as temporary:
            shard = self._shard(temporary)
            out = Path(temporary) / "export"
            chat.export_html([shard], out)
            root = (out / "index.html").read_text(encoding="utf-8")
            self.assertIn("聊天归档", root)
            self.assertIn("ul.sessions", root, "session rows render as cards")
            self.assertIn("搜索会话名称", root, "session list offers inline search")
            self.assertIn("<span class='name'>", root)
            self.assertRegex(root, r"用户 [0-9a-f]{4}")
            manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["render"], "html")
            self.assertIn("page", manifest["conversations"][0])


class ChatDisplayTests(unittest.TestCase):
    def test_display_names_avatars_and_link_hardening(self):
        appmsg = ("<msg><appmsg><type>5</type><title>一篇分享</title>"
                  "<url>https://example.com/a</url></appmsg></msg>")
        with fixtures.temp_workspace() as temporary:
            root = Path(temporary) / "archive"
            shard = root / "db" / "message_0.db"
            shard.parent.mkdir(parents=True)
            make_shard(shard, ["peer_a", "me"],
                       {"peer_a": [(11, 1, 1, "peer_a", 1613720921, "你好", 0),
                                   (12, 49, 2, "peer_a", 1613720950, appmsg, 0),
                                   (13, 1, 3, "me", 1613720999, "回复", 0)]})
            contact_db = root / "db" / "contact.db"
            make_contact_db(contact_db, people=[(1, "peer_a", "", "备注甲", "昵称甲", 0, 0, None)])
            head_db = root / "db" / "head_image.db"
            make_head_db(head_db, [("peer_a", png_bytes())])
            out = root / "聊天"
            report = chat.export_html([shard], out, contact_snapshot=contact_db,
                                      avatar_db=head_db)
            self.assertEqual(report["pages"], 1)
            digest = hashlib.md5(b"peer_a").hexdigest()
            month = (out / "conversations" / digest / "pages" / "2021-02.html").read_text(
                encoding="utf-8")
            self.assertIn("备注甲", month)
            self.assertNotIn("peer_a", month, "HTML shows display names, not usernames")
            self.assertIn('rel="noopener noreferrer"', month)
            self.assertIn('src="../../../../assets/avatars/', month)
            self.assertIn("href='../index.html'", month, "month pages link their conversation index")
            self.assertIn('class="avatar placeholder"', month, "senders without cache get initials")
            conversation = (out / "conversations" / digest / "index.html").read_text(
                encoding="utf-8")
            self.assertIn('src="../../../assets/avatars/', conversation)
            self.assertTrue((out.parent / "assets" / "avatars").is_dir())
            root_index = (out / "index.html").read_text(encoding="utf-8")
            self.assertIn("备注甲", root_index)
            manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["conversations"][0]["display_name"], "备注甲")


if __name__ == "__main__":
    unittest.main()
