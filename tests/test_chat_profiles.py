"""Snapshot-only profile and avatar regressions; no live account access."""
from __future__ import annotations

import base64
from contextlib import closing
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

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from chat_profiles import ProfileError, ProfileStore
from chat_profiles import AVATAR_CACHE_CAPACITY
from chat_profiles import ASSET_CACHE_CAPACITY
from sns_snapshot import SnapshotCancelled
from test_contact_export import make_contact_db, make_head_db, png_bytes


class ProfileStoreTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="chat-profiles-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.contact = self.root / "contact.db"
        self.avatars = self.root / "head_image.db"
        self.observed_at = "2026-11-07T12:30:00+08:00"
        make_contact_db(self.contact, people=[
            (1, "one", "alias-one", "设计同事", "晓楠", 0, 1, None),
            (2, "two", "", "读书会", "晓楠", 0, 1, None),
            (3, "me", "my-alias", "", "本人", 0, 0, None),
            (4, "old", "old-alias", "旧备注", "旧昵称", 1, 1, None),
            (5, "team@chatroom", "", "", "合成群", 0, 1, None),
            (6, "unrelated", "", "", "其他人", 0, 0, None),
        ], rooms=[(10, "team@chatroom", "one")],
            memberships=[(10, 1), (10, 2), (10, 4), (10, 99)])
        make_head_db(self.avatars, [("one", png_bytes("red")), ("me", png_bytes("blue")),
                                    ("unrelated", png_bytes("red"))])

    def store(self, **kwargs):
        return ProfileStore(self.contact, self.avatars, observed_at=self.observed_at, **kwargs)

    def test_same_names_keep_separate_fields_and_missing_avatar(self):
        store = self.store(self_username="me")
        first, second = store.profile("one"), store.profile("two")
        self.assertEqual(first["nickname"], second["nickname"])
        self.assertEqual(first["display_name"], "设计同事")
        self.assertEqual(second["display_name"], "读书会")
        self.assertEqual(first["alias"], "alias-one")
        self.assertIsNone(second["alias"])
        self.assertEqual(second["field_status"]["alias"], "not_set")
        self.assertEqual(first["avatar"]["status"], "available")
        self.assertEqual(second["avatar"]["status"], "missing")
        self.assertEqual(second["avatar"]["reason"], "not_cached")
        self.assertIsNone(second["avatar"]["asset_id"])
        self.assertFalse(first["is_self"])
        self.assertTrue(store.profile("me")["is_self"])

    def test_unknown_self_deleted_and_missing_profiles_are_distinct(self):
        store = self.store()
        self.assertIsNone(store.profile("me")["is_self"])
        self.assertEqual(store.profile("one")["field_status"]["is_self"], "unknown")
        deleted = store.profile("old")
        missing = store.profile("no-such-person")
        self.assertEqual(deleted["profile_source"]["status"], "deleted")
        self.assertEqual(deleted["nickname"], "旧昵称")
        self.assertEqual(store.names["old"], deleted["display_name"])
        self.assertEqual(missing["profile_source"]["status"], "missing")
        self.assertEqual(missing["field_status"]["nickname"], "missing")
        self.assertIsNone(missing["nickname"])
        self.assertIsNone(store.bundle(["one"], conversation_username="two", is_group=False)["account_profile"])

    def test_group_relations_do_not_expand_participant_scope(self):
        store = self.store(self_username="me", synthetic=True)
        bundle = store.bundle(["one", "one"], conversation_username="team@chatroom", is_group=True)
        self.assertEqual([person["source_username"] for person in bundle["participants"]], ["me", "one"])
        group = bundle["conversation_profile"]["group"]
        self.assertEqual(group["member_source_usernames"], ["old", "one", "two"])
        self.assertEqual(group["known_member_count"], 3)
        self.assertEqual(group["unresolved_member_count"], 1)
        self.assertEqual(group["deleted_member_source_usernames"], ["old"])
        self.assertEqual(group["owner_source_username"], "one")
        self.assertEqual(group["completeness"], "unknown")
        self.assertFalse(group["historical"])
        self.assertEqual(bundle["conversation_profile"]["avatar"]["status"], "missing")
        self.assertTrue(all(person["field_status"]["group_display_name"] == "not_parsed"
                            for person in bundle["participants"]))
        self.assertEqual(store.profile("one")["field_status"]["group_display_name"], "not_applicable")
        self.assertEqual(len(bundle["assets"]), 2)

    def test_direct_bundle_includes_peer_and_account_and_deduplicates_assets(self):
        store = self.store(self_username="me")
        store.avatar_asset("unrelated")
        bundle = store.bundle(["one", "one", ""], conversation_username="two", is_group=False)
        self.assertEqual({person["source_username"] for person in bundle["participants"]}, {"one", "two", "me"})
        self.assertIsNone(bundle["conversation_profile"]["group"])
        self.assertEqual(len(bundle["assets"]), 2)
        self.assertNotIn("unrelated", json.dumps(bundle, ensure_ascii=False))
        self.assertNotIn(str(self.root), json.dumps(bundle, ensure_ascii=False))
        pair = store.bundle(["one", "unrelated"], conversation_username="one", is_group=False)
        one_image = pair["assets"][store.profile("one")["avatar"]["asset_id"]]
        self.assertEqual({source["source_username"] for source in one_image["sources"]}, {"one", "unrelated"})
        unrelated_image = pair["assets"][store.profile("unrelated")["avatar"]["asset_id"]]
        self.assertIs(unrelated_image, one_image)
        self.assertEqual([source["source_username"] for source in store.avatar_asset("one")["sources"]], ["one"])
        self.assertEqual([source["source_username"] for source in store.avatar_asset("unrelated")["sources"]], ["unrelated"])
        self.assertEqual({source["source_username"] for source in one_image["sources"]}, {"one", "unrelated"})

    def test_image_derivative_preserves_alpha_and_hashes_original_and_output(self):
        stream = io.BytesIO()
        Image.new("RGBA", (512, 256), (100, 80, 40, 73)).save(stream, format="PNG")
        original = stream.getvalue()
        with closing(sqlite3.connect(self.avatars)) as connection:
            connection.execute("UPDATE head_image SET image_buffer=?, update_time=? WHERE username='one'",
                               (original, "unconfirmed-unit"))
            connection.commit()
        store = self.store()
        asset = store.avatar_asset("one")
        decoded = base64.b64decode(asset["data_uri"].split(",", 1)[1], validate=True)
        self.assertEqual(hashlib.sha256(decoded).hexdigest(), asset["sha256"])
        self.assertEqual(len(decoded), asset["byte_length"])
        self.assertEqual((asset["width"], asset["height"]), (256, 128))
        self.assertEqual(asset["sources"][0]["sha256"], hashlib.sha256(original).hexdigest())
        self.assertEqual(asset["sources"][0]["source_update_time_raw"], "unconfirmed-unit")
        self.assertEqual(asset["sources"][0]["source_update_time_unit"], "unknown")
        self.assertEqual(store.profile("one")["avatar"]["source_update_time_raw"], "unconfirmed-unit")
        self.assertEqual(asset["transform"]["kind"], "display_derivative")
        with Image.open(io.BytesIO(decoded)) as image:
            self.assertEqual(image.mode, "RGBA")
            self.assertEqual(image.getpixel((0, 0))[3], 73)

    def test_avatar_failures_are_not_silently_missing(self):
        stream = io.BytesIO()
        Image.new("RGB", (4097, 1)).save(stream, format="PNG")
        with closing(sqlite3.connect(self.avatars)) as connection:
            connection.executemany("INSERT INTO head_image VALUES(?,?,?,?)", [
                ("empty", "", b"", 2), ("bad", "", b"not an image", 3),
                ("text", "", "image text", 4), ("huge", "", b"x" * 5_000_001, 5),
                ("wide", "", stream.getvalue(), 6)])
            connection.commit()
        store = self.store()
        reasons = {"empty": "empty_image", "bad": "image_decode_failed", "text": "invalid_storage",
                   "huge": "image_too_large", "wide": "dimensions_too_large"}
        for username, reason in reasons.items():
            with self.subTest(username=username):
                avatar = store.profile(username)["avatar"]
                self.assertEqual(avatar["status"], "invalid")
                self.assertEqual(avatar["reason"], reason)
                self.assertIsNone(store.avatar_asset(username))

    def test_source_missing_unavailable_and_malformed_are_distinct(self):
        missing = ProfileStore(None, None, observed_at=self.observed_at)
        self.assertEqual(missing.profile("one")["avatar"]["reason"], "source_missing")
        blocked = ProfileStore(self.contact, self.avatars, observed_at=self.observed_at,
                               source_status={"contact": {"status": "unavailable", "reason": "private path"},
                                              "head_image": "unavailable"})
        self.assertEqual(blocked.names, {})
        self.assertEqual(blocked.profile("one")["avatar"]["reason"], "source_unavailable")
        self.assertNotIn("private path", json.dumps(blocked.profile("one")))
        bad = self.root / "bad.db"
        bad.write_bytes(b"not sqlite")
        malformed = ProfileStore(bad, bad, observed_at=self.observed_at)
        self.assertEqual(malformed.profile("one")["profile_source"]["status"], "unavailable")
        self.assertEqual(malformed.profile("one")["avatar"]["status"], "unavailable")

    def test_partial_contact_schema_keeps_people_and_marks_group_unavailable(self):
        with closing(sqlite3.connect(self.contact)) as connection:
            connection.execute("DROP TABLE chatroom_member")
            connection.commit()
        store = self.store()
        self.assertEqual(store.profile("one")["nickname"], "晓楠")
        group = store.bundle(["one"], conversation_username="team@chatroom", is_group=True)["conversation_profile"]["group"]
        self.assertEqual(group["status"], "unavailable")
        self.assertIsNone(group["member_source_usernames"])
        self.assertIsNone(group["known_member_count"])
        self.assertIsNone(group["unresolved_member_count"])

    def test_invalid_contact_columns_clear_partial_information(self):
        with closing(sqlite3.connect(self.contact)) as connection:
            connection.execute("ALTER TABLE contact RENAME COLUMN alias TO unavailable_alias")
            connection.commit()
        store = self.store()
        self.assertEqual(store.names, {})
        self.assertEqual(store.profile("one")["profile_source"]["status"], "unavailable")
        self.assertEqual(store.profile("one")["avatar"]["status"], "available")

    def test_stats_count_identities_once_and_returns_are_defensive(self):
        store = self.store()
        result = store.stats(["one", "one", "two", "old"])
        self.assertEqual(result["identities"], 3)
        self.assertEqual(result["avatars"]["available"], 1)
        self.assertEqual(result["avatars"]["missing"], 2)
        self.assertEqual(result["profiles"]["deleted"], 1)
        profile = store.profile("one")
        profile["avatar"]["status"] = "changed"
        asset = store.avatar_asset("one")
        asset["sources"].clear()
        names = store.names
        names.clear()
        self.assertEqual(store.profile("one")["avatar"]["status"], "available")
        self.assertEqual(len(store.avatar_asset("one")["sources"]), 1)
        self.assertIn("one", store.names)

    def test_avatar_cache_capacity_evicts_and_bundles_stay_complete(self):
        streams = {}
        for index in range(3):
            stream = io.BytesIO()
            Image.new("RGB", (16, 16), (index, index, index)).save(stream, format="PNG")
            streams[f"friend_{index}"] = stream.getvalue()
        with closing(sqlite3.connect(self.avatars)) as connection:
            connection.executemany("INSERT INTO head_image VALUES(?,?,?,?)",
                                   [(username, "md5", blob, 7) for username, blob in streams.items()])
            connection.commit()
        store = self.store(avatar_cache_capacity=2, asset_cache_capacity=2)
        for username in streams:
            self.assertEqual(store.profile(username)["avatar"]["status"], "available")
        for username in streams:
            self.assertEqual(store.avatar_asset(username)["id"],
                             store.profile(username)["avatar"]["asset_id"])
        bundle = store.bundle(list(streams), conversation_username="me", is_group=False)
        self.assertEqual(len(bundle["participants"]), 4)
        self.assertEqual(len(bundle["assets"]), 4)
        for person in bundle["participants"]:
            asset = bundle["assets"][person["avatar"]["asset_id"]]
            self.assertIn(person["source_username"],
                          [source["source_username"] for source in asset["sources"]])
        self.assertGreaterEqual(bundle["avatar_cache"]["identity_count"], 3)
        self.assertGreater(bundle["avatar_cache"]["evicted_identity_count"], 0)
        self.assertLessEqual(len(store._avatars), 2)
        self.assertLessEqual(len(store._assets), 2)

    def test_large_group_with_shared_and_unique_avatars_stays_complete_after_evictions(self):
        streams = {}
        for index in range(5):
            stream = io.BytesIO()
            Image.new("RGB", (12, 12), (index, index, index)).save(stream, format="PNG")
            streams[f"member_{index}"] = stream.getvalue()
        shared = png_bytes((200, 200, 200))
        for index in range(5, 10):
            streams[f"shared_{index}"] = shared
        with closing(sqlite3.connect(self.avatars)) as connection:
            connection.executemany("INSERT INTO head_image VALUES(?,?,?,?)",
                                   [(username, "md5", blob, 8) for username, blob in streams.items()])
            connection.commit()
        store = self.store(avatar_cache_capacity=2, asset_cache_capacity=2, self_username="me")
        before = {username: store.profile(username)["avatar"]["asset_id"] for username in streams}
        self.assertEqual(len(set(before.values())), 6)
        after_access = {username: store.avatar_asset(username)["id"] for username in streams}
        self.assertEqual(after_access, before)
        bundle = store.bundle([*streams, "me"], conversation_username="team@chatroom", is_group=True)
        participants = {person["source_username"] for person in bundle["participants"]}
        self.assertTrue({*streams, "me"} <= participants)
        for username, asset_id in before.items():
            person = next(row for row in bundle["participants"] if row["source_username"] == username)
            asset = bundle["assets"][person["avatar"]["asset_id"]]
            self.assertEqual(person["avatar"]["asset_id"], asset_id)
            self.assertEqual(asset["id"], asset_id)
            self.assertIn(username, [source["source_username"] for source in asset["sources"]])
            decoded = base64.b64decode(asset["data_uri"].split(",", 1)[1], validate=True)
            self.assertEqual(hashlib.sha256(decoded).hexdigest(), asset["sha256"])
        self.assertEqual(len(bundle["assets"]), 7)
        self.assertLessEqual(len(store._avatars), 2)
        self.assertLessEqual(len(store._assets), 2)
        single = store.avatar_asset("member_0")
        self.assertEqual([source["source_username"] for source in single["sources"]], ["member_0"])
        shared_asset = store.avatar_asset("shared_5")
        self.assertEqual([source["source_username"] for source in shared_asset["sources"]], ["shared_5"])

    def test_asset_capacity_evicts_unique_images_and_rebuilds_from_snapshot(self):
        streams = {}
        for index in range(5):
            stream = io.BytesIO()
            Image.new("RGB", (10, 10), (index, index, index)).save(stream, format="PNG")
            streams[f"person_{index}"] = stream.getvalue()
        with closing(sqlite3.connect(self.avatars)) as connection:
            connection.executemany("INSERT INTO head_image VALUES(?,?,?,?)",
                                   [(username, "md5", blob, 9) for username, blob in streams.items()])
            connection.commit()
        store = self.store(asset_cache_capacity=2)
        for username in streams:
            store.profile(username)
        self.assertEqual(store._asset_image_count, 5)
        self.assertGreater(store._evicted_asset_image_count, 0)
        for username in streams:
            asset = store.avatar_asset(username)
            self.assertIsNotNone(asset)
            decoded = base64.b64decode(asset["data_uri"].split(",", 1)[1], validate=True)
            self.assertEqual(hashlib.sha256(decoded).hexdigest(), asset["sha256"])
            self.assertEqual(len(asset["sources"]), 1)
        self.assertLessEqual(len(store._assets), 2)

    def test_avatar_cache_rejects_invalid_capacity(self):
        for capacity in (0, -1, True, 1.5, "8"):
            with self.assertRaises(ProfileError):
                self.store(avatar_cache_capacity=capacity)
        store = self.store(avatar_cache_capacity=1)
        self.assertEqual(store.avatar_cache_capacity, 1)

    def test_group_owner_identity_status(self):
        with closing(sqlite3.connect(self.contact)) as connection:
            connection.execute("UPDATE chat_room SET owner=? WHERE username='team@chatroom'", ("x" * 4097,))
            connection.commit()
        store = self.store()
        group = store.bundle(["one"], conversation_username="team@chatroom", is_group=True)["conversation_profile"]["group"]
        self.assertIsNone(group["owner_source_username"])
        self.assertEqual(group["owner_identity_status"], "invalid")

    def test_shared_asset_scoped_access_keeps_bundle_provenance_intact(self):
        stream = io.BytesIO()
        Image.new("RGB", (14, 14), (90, 90, 90)).save(stream, format="PNG")
        shared = stream.getvalue()
        with closing(sqlite3.connect(self.avatars)) as connection:
            connection.executemany("INSERT INTO head_image VALUES(?,?,?,?)",
                                   [(f"peer_{index}", "md5", shared, 6) for index in range(20)])
            connection.commit()
        store = self.store(avatar_cache_capacity=2, asset_cache_capacity=2)
        bundle = store.bundle([f"peer_{index}" for index in range(20)],
                              conversation_username="me", is_group=True)
        shared_asset = bundle["assets"][store.profile("peer_0")["avatar"]["asset_id"]]
        self.assertEqual(len(shared_asset["sources"]), 20)
        for index in range(20):
            person = next(row for row in bundle["participants"] if row["source_username"] == f"peer_{index}")
            asset = bundle["assets"][person["avatar"]["asset_id"]]
            self.assertEqual(asset["id"], shared_asset["id"])
            self.assertIn(f"peer_{index}", [source["source_username"] for source in asset["sources"]])
            scoped = store.avatar_asset(f"peer_{index}")
            self.assertEqual([source["source_username"] for source in scoped["sources"]], [f"peer_{index}"])
        copied = store.avatar_asset("peer_0")
        copied["sources"].clear()
        again = store.avatar_asset("peer_0")
        self.assertEqual([source["source_username"] for source in again["sources"]], ["peer_0"])

    def test_lru_eviction_order_tracks_touches_for_avatars_and_assets(self):
        streams = {}
        for index in range(3):
            stream = io.BytesIO()
            Image.new("RGB", (11, 11), (index, index, index)).save(stream, format="PNG")
            streams[chr(ord("A") + index)] = stream.getvalue()
        with closing(sqlite3.connect(self.avatars)) as connection:
            connection.executemany("INSERT INTO head_image VALUES(?,?,?,?)",
                                   [(username, "md5", blob, 5) for username, blob in streams.items()])
            connection.commit()
        store = self.store(avatar_cache_capacity=2, asset_cache_capacity=2)
        for username in ("A", "B", "A", "C"):
            store.profile(username)
        self.assertEqual(["A", "C"], list(store._avatars))
        self.assertNotIn("B", store._avatars)
        for username in ("A", "B", "A", "C"):
            store.avatar_asset(username)
        self.assertEqual(["A", "C"], list(store._avatars))
        retained = {store.profile(username)["avatar"]["asset_id"] for username in ("A", "C")}
        self.assertEqual(set(store._assets), retained)
        self.assertGreaterEqual(store._avatar_identity_count, 3)
        self.assertGreaterEqual(store._evicted_avatar_identity_count, 1)
        self.assertGreaterEqual(store._asset_image_count, 3)
        self.assertGreaterEqual(store._evicted_asset_image_count, 1)

    def test_cancel_propagates_without_poisoning_avatar_cache(self):
        cancelled = threading.Event()
        cancelled.set()
        with self.assertRaises(SnapshotCancelled):
            self.store(cancel=cancelled)
        store = self.store()
        for operation in (lambda: store.profile("one", cancel=cancelled),
                          lambda: store.avatar_asset("one", cancel=cancelled),
                          lambda: store.stats(["one"], cancel=cancelled),
                          lambda: store.bundle(["one"], conversation_username="two", is_group=False, cancel=cancelled)):
            with self.assertRaises(SnapshotCancelled):
                operation()
        self.assertEqual(store.profile("one")["avatar"]["status"], "available")

    def test_snapshot_io_failures_use_safe_statuses_and_close_connections(self):
        store = self.store()
        with mock.patch("chat_profiles._connect", side_effect=sqlite3.OperationalError("secret database path")):
            profile = store.profile("one")
        self.assertEqual(profile["avatar"]["status"], "unavailable")
        self.assertNotIn("secret", json.dumps(profile))
        renamed = self.root / "renamed.db"
        self.contact.rename(renamed)
        self.avatars.rename(self.root / "moved.db")
        self.assertTrue(renamed.is_file())

    def test_invalid_requests_do_not_coerce_identity_or_status(self):
        store = self.store()
        for username in (None, 3, "", "x" * 4097):
            with self.assertRaises(ProfileError):
                store.profile(username)
        with self.assertRaises(ProfileError):
            self.store(source_status={"contact": "ready"})
        with self.assertRaises(ProfileError):
            store.bundle("one", conversation_username="two", is_group=False)
        with self.assertRaises(ProfileError):
            store.bundle([], conversation_username="two", is_group=1)
        with self.assertRaises(ProfileError):
            store.stats([0])
        with self.assertRaises(ProfileError):
            self.store(source_status={"contact": []})


if __name__ == "__main__":
    unittest.main()
