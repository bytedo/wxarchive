"""Exact, bounded quote navigation against synthetic cache and backend data."""
from __future__ import annotations

from contextlib import closing
import datetime as dt
import hashlib
import html
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))
sys.path.insert(0, str(APP / "backend"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from chat_cache import CacheError, ChatCache
from chat_quote_navigation import (
    MAX_QUOTE_RECORD_CHARS, MAX_QUOTE_XML_CHARS, MAX_QUOTE_XML_DEPTH,
    MAX_QUOTE_XML_NODES, quote_identities,
)
from test_chat_export import make_shard


def quote(server_id, *, title="合成回复", content="相同正文", root="msg"):
    app = ("<appmsg><type>57</type><title>" + title + "</title><refermsg>"
           "<type>1</type><content><![CDATA[" + content + "]]></content>"
           "<svrid>" + str(server_id) + "</svrid></refermsg></appmsg>")
    return "<msg>" + app + "</msg>" if root == "msg" else app


def source_record(content, **extra):
    return {"base_type": 49, "content": content, "parse_status": "ok",
            "sender_username": "peer", **extra}


class QuoteIdentityTests(unittest.TestCase):
    def identities(self, content, **extra):
        return quote_identities(source_record(content), **extra)[0]

    def test_exact_direct_reference_ignores_body_ids_and_repeated_text(self):
        body = "<appmsg><refermsg><svrid>999</svrid></refermsg></appmsg>相同正文"
        self.assertEqual(self.identities(quote(102, content=body)), ("102",))
        self.assertEqual(self.identities(quote(102, root="appmsg")), ("102",))

    def test_one_or_two_escaped_envelopes_keep_exact_id(self):
        content = quote(102, title="A &amp; B", content="A < B & C")
        for layers in (1, 2):
            escaped = content
            for _ in range(layers):
                escaped = html.escape(escaped, quote=False)
            with self.subTest(layers=layers):
                self.assertEqual(self.identities(escaped), ("102",))
        self.assertFalse(self.identities(html.escape(html.escape(html.escape(content)))))

    def test_group_prefix_uses_exact_source_sender_evidence(self):
        for newline in ("\n", "\r\n"):
            content = "peer:" + newline + quote(102)
            self.assertEqual(self.identities(content, conversation_username="group@chatroom"), ("102",))
            self.assertFalse(self.identities(content, conversation_username="peer"))
        self.assertFalse(self.identities("other:\n" + quote(102), conversation_username="group@chatroom"))

    def test_plain_text_and_other_message_types_are_unsupported(self):
        for base_type in (1, 3, 10000, None):
            self.assertFalse(quote_identities(source_record(quote(102), base_type=base_type))[0])
        self.assertFalse(self.identities("plain text mentioning 102"))
        self.assertFalse(quote_identities(source_record(quote(102), parse_status="error"))[0])

    def test_reference_requires_unique_direct_scalar_quote_subtype(self):
        original = quote(102)
        for replacement in ("<type>5</type>", "<type>19</type>", "<type>6</type>", "",
                            "<type>57</type><type>5</type>", "<type>5</type><type>57</type>",
                            "<type>57</type><type>57</type>", "<type><value>57</value></type>",
                            "<metadata><type>57</type></metadata>", "<type>+57</type>", "<type>057</type>"):
            with self.subTest(replacement=replacement):
                content = original.replace("<type>57</type>", replacement, 1)
                keys, reason = quote_identities(source_record(content))
                self.assertFalse(keys, "a refermsg field must not turn another app subtype into a navigable quote")
                self.assertTrue(reason)
                self.assertNotIn("<", reason)
        self.assertEqual(self.identities(original.replace("<type>57</type>", "<type> \n57\t </type>", 1)), ("102",))
        self.assertEqual(self.identities(original.replace("<type>57</type>", "<type><![CDATA[57]]></type>", 1)), ("102",))

    def test_missing_invalid_zero_and_out_of_range_ids_are_unsupported(self):
        ids = ("", "0", "-0", "+102", "1.02", "1e2", "abc", "１２３", "102 other",
               str(2 ** 64), str(-(2 ** 63) - 1), "1" * 100)
        for value in ids:
            with self.subTest(value=value):
                keys, reason = quote_identities(source_record(quote(value)))
                self.assertFalse(keys)
                self.assertTrue(reason)
                self.assertNotIn("<", reason)
        self.assertFalse(self.identities(quote(102).replace("<svrid>102</svrid>", "")))

    def test_signed_unsigned_and_leading_zero_identities_are_exact(self):
        self.assertEqual(self.identities(quote(" 000102 ")), ("102",))
        self.assertEqual(self.identities(quote(2 ** 64 - 1)), (str(2 ** 64 - 1), "-1"))
        self.assertEqual(self.identities(quote(-1)), ("-1", str(2 ** 64 - 1)))
        self.assertEqual(self.identities(quote(-(2 ** 63))), (str(-(2 ** 63)), str(2 ** 63)))
        self.assertEqual(self.identities(quote(2 ** 63 - 1)), (str(2 ** 63 - 1),))

    def test_ambiguous_and_nested_protocol_fields_are_unsupported(self):
        payloads = (
            quote(102).replace("</refermsg>", "<svrid>103</svrid></refermsg>"),
            quote(102).replace("<svrid>102</svrid>", "<svrid><value>102</value></svrid>"),
            quote(102).replace("</appmsg>", "<refermsg><svrid>103</svrid></refermsg></appmsg>"),
            "<msg>" + quote(102, root="appmsg") * 2 + "</msg>",
            "<msg><recorditem>" + quote(102, root="appmsg") + "</recorditem></msg>",
            "<other>" + quote(102) + "</other>",
            "<msg><appmsg><type>19</type><recorditem>" + quote(102) + "</recorditem></appmsg></msg>",
            quote(102) + quote(103),
        )
        for content in payloads:
            with self.subTest(content=content):
                self.assertFalse(self.identities(content))

    def test_xml_declaration_and_msgsource_trailer_are_supported(self):
        self.assertEqual(self.identities('\ufeff<?xml version="1.0" encoding="UTF-8"?>\n' + quote(102)), ("102",))
        self.assertEqual(self.identities(quote(102) + "<msgsource><signature>synthetic</signature></msgsource>"), ("102",))
        self.assertFalse(self.identities(quote(102) + "<other/>"))
        self.assertFalse(self.identities(quote(102) + "trailing body text"))

    def test_malformed_entities_external_declarations_and_bombs_are_rejected(self):
        payloads = (
            quote(102)[:-5],
            '<!DOCTYPE msg SYSTEM "file:///private-local-secret">' + quote(102),
            '<!DOCTYPE msg [<!ENTITY secret SYSTEM "https://invalid.example/private">]>' + quote("&secret;"),
            '<!DOCTYPE msg [<!ENTITY a "102"><!ENTITY b "&a;&a;">]>' + quote("&b;"),
            '<!ENTITY a "102">' + quote(102),
            quote("&unknown;"), quote("&#0;"),
        )
        for content in payloads:
            with self.subTest(content=content):
                self.assertFalse(self.identities(content))
                self.assertFalse(self.identities(html.escape(content)))

    def test_declarations_inside_literal_quote_text_remain_literal(self):
        self.assertEqual(self.identities(quote(102, content='<!DOCTYPE user-code [<!ENTITY code "body">]>')), ("102",))
        self.assertEqual(self.identities("<!-- <!DOCTYPE code> -->" + quote(102)), ("102",))

    def test_xml_size_node_and_depth_limits_fail_without_partial_targets(self):
        payloads = (
            quote(102, title="a" * MAX_QUOTE_XML_CHARS),
            quote(102).replace("</refermsg>", "<x/>" * MAX_QUOTE_XML_NODES + "</refermsg>"),
            quote(102).replace("</refermsg>", "<x>" * MAX_QUOTE_XML_DEPTH + "</x>" * MAX_QUOTE_XML_DEPTH + "</refermsg>"),
        )
        for content in payloads:
            with self.subTest(chars=len(content)):
                self.assertFalse(self.identities(content))


class QuoteCacheTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="chat-quote-synthetic-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        shard = self.root / "message_0.db"
        stamp = 1794009600
        make_shard(shard, ["peer", "other"], {
            "peer": [(101, 1, 1, "peer", stamp, "相同正文", 0),
                     (102, 1, 2, "peer", stamp + 1, "相同正文", 0),
                     (103, 1, 3, "peer", None, "未知时间正文", 0),
                     (-1, 1, 4, "peer", stamp + 2, "64位原消息", 0),
                     (201, 49, 5, "peer", stamp + 3, quote(102), 0),
                     (202, 49, 6, "peer", stamp + 4, quote(999), 0),
                     (203, 49, 7, "peer", stamp + 5, quote(103), 0),
                     (204, 49, 8, "peer", stamp + 6, quote(2 ** 64 - 1), 0),
                     (205, 1, 9, "peer", stamp + 7, quote(102), 0),
                     (206, 49, 10, "peer", stamp + 8, quote(206), 0)],
            "other": [(999, 1, 1, "other", stamp, "相同正文", 0),
                      (301, 49, 2, "other", stamp + 1, quote(101), 0)],
        })
        self.cache = ChatCache.build(self.root / "records.sqlite", [shard], account_id="synthetic",
                                     source_generation=7, revision="quote-revision",
                                     read_at="2026-11-28T00:00:00+08:00", names={})
        self.conversations = {row["username"]: row["id"] for row in self.cache.list_conversations()}
        self.peer, self.other = self.conversations["peer"], self.conversations["other"]
        self.entries = {int(item["record"]["server_id"]): item for item in self.cache.messages(self.peer)["items"]}

    def locate(self, server_id):
        return self.cache.locate(self.peer, source_message_id=self.entries[server_id]["message_id"])

    def test_exact_target_binding_date_and_public_response(self):
        result = self.locate(201)
        self.assertEqual(result, {"account_id": "synthetic", "source_generation": 7,
                                  "cache_revision": "quote-revision", "conversation_id": self.peer,
                                  "source_message_id": self.entries[201]["message_id"], "status": "available",
                                  "message_id": self.entries[102]["message_id"], "record_index": 1,
                                  "target_date": "2026-11-07", "reason": ""})
        self.assertNotEqual(result["message_id"], self.entries[101]["message_id"])
        encoded = json.dumps(result, ensure_ascii=False)
        self.assertNotIn("svrid", encoded)
        self.assertNotIn("相同正文", encoded)
        self.assertNotIn("<", encoded)
        self.assertNotIn('"server_id"', encoded)

    def test_missing_target_does_not_resolve_same_id_from_other_conversation(self):
        result = self.locate(202)
        self.assertEqual(result["status"], "missing")
        for key in ("message_id", "record_index", "target_date"):
            self.assertIsNone(result[key])
        self.assertTrue(result["reason"])

    def test_unknown_time_is_available_with_null_date(self):
        result = self.locate(203)
        self.assertEqual(result["status"], "available")
        self.assertEqual(result["message_id"], self.entries[103]["message_id"])
        self.assertIsNone(result["target_date"])

    def test_unsigned_protocol_id_resolves_exact_signed_sqlite_identity(self):
        result = self.locate(204)
        self.assertEqual(result["status"], "available")
        self.assertEqual(result["message_id"], self.entries[-1]["message_id"])

    def test_nonquote_and_self_reference_are_unsupported(self):
        for server_id in (101, 205, 206):
            with self.subTest(server_id=server_id):
                result = self.locate(server_id)
                self.assertEqual(result["status"], "unsupported")
                self.assertIsNone(result["message_id"])

    def test_raw_nonquote_subtype_cannot_be_overridden_by_derived_quote_card(self):
        record = {**self.entries[201]["record"]}
        self.assertEqual(record["content_fields"]["kind"], "quote")
        record["content"] = record["content"].replace("<type>57</type>", "<type>5</type>", 1)
        with closing(sqlite3.connect(self.cache.path)) as connection:
            connection.execute("UPDATE messages SET record=? WHERE conversation_id=? AND message_id=?",
                               (json.dumps(record), self.peer, self.entries[201]["message_id"]))
            connection.commit()
        before = self.cache.path.read_bytes()
        result = self.locate(201)
        self.assertEqual(result["status"], "unsupported")
        self.assertIsNone(result["message_id"])
        self.assertIsNone(result["record_index"])
        self.assertIsNone(result["target_date"])
        self.assertEqual(self.cache.path.read_bytes(), before)

    def test_source_missing_foreign_and_invalid_keep_cache_errors(self):
        foreign = self.cache.messages(self.other)["items"][1]["message_id"]
        for source in (foreign, "message:not-found"):
            with self.assertRaises(CacheError) as caught:
                self.cache.locate(self.peer, source_message_id=source)
            self.assertEqual(caught.exception.code, "message_not_found")
        for source in ("", 1, "a" * 257):
            with self.assertRaises(CacheError) as caught:
                self.cache.locate(self.peer, source_message_id=source)
            self.assertEqual(caught.exception.code, "invalid_params")

    def test_three_locate_modes_are_mutually_exclusive_and_legacy_shapes_unchanged(self):
        message_id = self.entries[201]["message_id"]
        for params in ({}, {"message_id": message_id, "date": "2026-11-07"},
                       {"message_id": message_id, "source_message_id": message_id},
                       {"date": "2026-11-07", "source_message_id": message_id},
                       {"message_id": message_id, "date": "2026-11-07", "source_message_id": message_id}):
            with self.assertRaises(CacheError) as caught:
                self.cache.locate(self.peer, **params)
            self.assertEqual(caught.exception.code, "invalid_params")
        old = self.cache.locate(self.peer, message_id=message_id)
        self.assertEqual(set(old), {"account_id", "source_generation", "cache_revision", "conversation_id", "message_id", "record_index"})
        day = self.cache.locate(self.peer, date="2026-11-07")
        self.assertEqual(set(day), set(old) | {"date", "matches"})
        self.assertEqual(day["message_id"], self.entries[101]["message_id"])
        self.assertIsNone(self.cache.locate(self.peer, date="2025-01-01")["message_id"])

    def test_lookup_is_readonly_one_connection_and_uses_server_index(self):
        statements = []
        original_connect = self.cache._connect

        def connect():
            connection = original_connect()
            connection.set_trace_callback(statements.append)
            return connection

        before = hashlib.sha256(self.cache.path.read_bytes()).digest()
        with mock.patch.object(self.cache, "_connect", side_effect=connect) as connected, \
                mock.patch.object(self.cache, "_context_record", side_effect=AssertionError("do not derive display records")):
            self.assertEqual(self.locate(201)["status"], "available")
            connected.assert_called_once()
        target_sql = next(sql for sql in statements if "server_id IN" in sql)
        with closing(original_connect()) as connection:
            plan = [row[3] for row in connection.execute("EXPLAIN QUERY PLAN " + target_sql)]
        self.assertTrue(any("server_identity" in line for line in plan), plan)
        self.assertEqual(hashlib.sha256(self.cache.path.read_bytes()).digest(), before)

    def test_oversized_cache_record_is_not_materialized_or_json_decoded(self):
        with closing(sqlite3.connect(self.cache.path)) as connection:
            connection.execute("UPDATE messages SET record=? WHERE conversation_id=? AND message_id=?",
                               ("x" * (MAX_QUOTE_RECORD_CHARS + 1), self.peer, self.entries[201]["message_id"]))
            connection.commit()
        with mock.patch("chat_cache.json.loads", side_effect=AssertionError("oversized JSON must not decode")):
            result = self.locate(201)
        self.assertEqual(result["status"], "unsupported")
        self.assertIsNone(result["message_id"])

    def test_conflicting_signed_and_unsigned_cache_records_are_not_guessed(self):
        with closing(sqlite3.connect(self.cache.path)) as connection:
            connection.execute("UPDATE messages SET server_id=? WHERE conversation_id=? AND message_id=?",
                               (str(2 ** 64 - 1), self.peer, self.entries[101]["message_id"]))
            connection.commit()
        self.assertEqual(self.locate(204)["status"], "unsupported")

    def test_older_content_derivation_cache_resolves_raw_envelope_without_migration(self):
        with closing(sqlite3.connect(self.cache.path)) as connection:
            metadata = {**self.cache.metadata, "content_derivation_version": 2}
            connection.execute("UPDATE metadata SET value=? WHERE name='cache'", (json.dumps(metadata),))
            connection.commit()
        self.cache = ChatCache(self.cache.path)
        before = self.cache.path.read_bytes()
        self.assertEqual(self.locate(201)["status"], "available")
        self.assertEqual(self.cache.path.read_bytes(), before)


class QuoteDesktopTests(unittest.TestCase):
    def setUp(self):
        # Reuse the existing offline account fixture without inheriting its
        # unrelated test methods or connecting to a live WeChat process.
        from test_desktop_chat import DesktopChatTests
        self.fixture = DesktopChatTests("runTest")
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        digest = hashlib.md5(b"peer").hexdigest()
        with closing(sqlite3.connect(self.fixture.account / "db_storage" / "message" / "message_0.db")) as connection:
            for server_id, target in ((401, 11), (402, 21), (403, 12)):
                connection.execute(f'INSERT INTO "Msg_{digest}"(server_id,local_type,sort_seq,real_sender_id,create_time,message_content,WCDB_CT_message_content) VALUES(?,49,?,1,1794010000,?,0)',
                                   (server_id, server_id, quote(target)))
            connection.commit()
        self.fixture.prepare()
        self.entries = {int(item["record"]["server_id"] or 0): item
                        for item in self.fixture.rpc("chat.messages")["items"]}

    def test_backend_dispatch_available_missing_unknown_date_and_no_content_leak(self):
        found = self.fixture.rpc("chat.locate", source_message_id=self.entries[401]["message_id"])
        self.assertEqual(found["status"], "available")
        self.assertEqual(found["message_id"], self.entries[11]["message_id"])
        missing = self.fixture.rpc("chat.locate", source_message_id=self.entries[402]["message_id"])
        self.assertEqual(missing["status"], "missing")
        unknown = self.fixture.rpc("chat.locate", source_message_id=self.entries[403]["message_id"])
        self.assertEqual(unknown["status"], "available")
        self.assertIsNone(unknown["target_date"])
        self.assertNotIn("svrid", json.dumps(found))
        self.fixture.key_scan.assert_not_called()

    def test_backend_binding_and_conversation_guards_are_preserved(self):
        import desktop_backend as desktop
        with self.assertRaises(desktop.BackendError) as caught:
            self.fixture.backend.dispatch("chat.locate", {**self.fixture.params,
                "cache_revision": "stale", "conversation_id": self.fixture.peer["id"],
                "source_message_id": self.entries[401]["message_id"]})
        self.assertEqual(caught.exception.code, "stale_cache")
        with self.assertRaises(CacheError) as caught:
            self.fixture.rpc("chat.locate", self.fixture.group,
                             source_message_id=self.entries[401]["message_id"])
        self.assertEqual(caught.exception.code, "message_not_found")

    def test_backend_legacy_message_and_date_contracts_still_work(self):
        message_id = self.entries[11]["message_id"]
        found = self.fixture.rpc("chat.locate", message_id=message_id)
        self.assertEqual(found["message_id"], message_id)
        self.assertNotIn("status", found)
        day = self.fixture.rpc("chat.locate", date="2026-11-07")
        self.assertEqual(day["message_id"], message_id)
        self.assertNotIn("source_message_id", day)

    def test_backend_advertises_optional_quote_navigation_capability(self):
        feature = self.fixture.backend.describe()["features"]["chat_reader"]
        self.assertIs(feature.get("quote_navigation"), True)
        self.assertIn("chat.locate", feature["methods"])


class QuoteDemoTests(unittest.TestCase):
    def test_real_demo_sources_locate_first_message_and_group_cross_day(self):
        import desktop_backend as desktop
        from desktop_worker import _wait_for_job

        temporary = tempfile.TemporaryDirectory(prefix="chat-quote-demo-synthetic-")
        self.addCleanup(temporary.cleanup)
        backend = desktop.DesktopBackend(demo=True, data_dir=Path(temporary.name) / "state")
        self.addCleanup(backend.shutdown)
        connected = _wait_for_job(backend, backend.connect({"account_id": "demo-personal"}))
        self.assertEqual(connected["state"], "succeeded")
        binding = {name: connected["result"][name] for name in ("account_id", "source_generation")}
        prepared = _wait_for_job(backend, backend.dispatch("chat.prepare_cache", binding))
        self.assertEqual(prepared["state"], "succeeded")
        binding["cache_revision"] = prepared["result"]["cache_revision"]
        rows = backend.dispatch("chat.conversations", binding)["items"]
        self.assertEqual(len(rows), 3)
        groups_checked = 0
        for conversation in rows:
            with self.subTest(conversation=conversation["id"]):
                params = {**binding, "conversation_id": conversation["id"]}
                messages = backend.dispatch("chat.messages", params)["items"]
                self.assertEqual([item["record_index"] for item in messages], [0, 1, 2, 3])
                original, source = messages[0], messages[3]
                self.assertEqual(source["record"]["content_fields"]["kind"], "quote")
                # The intentionally different quote body demonstrates that
                # demo navigation uses the exact protocol identity, not text.
                self.assertNotEqual(source["record"]["content_fields"]["quote"]["content"],
                                    original["record"]["content_text"])
                located = backend.dispatch("chat.locate", {**params, "source_message_id": source["message_id"]})
                target_date = dt.datetime.fromtimestamp(original["record"]["time"],
                    dt.timezone(dt.timedelta(hours=8))).date().isoformat()
                self.assertEqual(located["status"], "available")
                self.assertEqual(located["source_message_id"], source["message_id"])
                self.assertEqual(located["message_id"], original["message_id"])
                self.assertEqual(located["record_index"], 0)
                self.assertEqual(located["target_date"], target_date)
                if conversation["is_group"]:
                    groups_checked += 1
                    quote_date = dt.datetime.fromtimestamp(source["record"]["time"],
                        dt.timezone(dt.timedelta(hours=8))).date().isoformat()
                    self.assertNotEqual(target_date, quote_date)
                    self.assertEqual((target_date, quote_date), ("2026-11-06", "2026-11-07"))
                    reading = backend.dispatch("chat.messages", {**params, "date": quote_date})
                    self.assertIn(source["message_id"], [item["message_id"] for item in reading["items"]])
                    self.assertNotIn(original["message_id"], [item["message_id"] for item in reading["items"]])
                    again = backend.dispatch("chat.locate", {**params, "source_message_id": source["message_id"]})
                    self.assertEqual(again, located)
                    context = backend.dispatch("chat.messages", {**params,
                        "anchor_id": located["message_id"], "direction": "backward"})
                    self.assertEqual(context["items"][-1]["record_index"], 0)
                    self.assertEqual(context["items"][-1]["message_id"], original["message_id"])
                    self.assertEqual(backend.dispatch("chat.messages", {**params, "date": quote_date})["items"],
                                     reading["items"])
        self.assertEqual(groups_checked, 1)


if __name__ == "__main__":
    unittest.main()
