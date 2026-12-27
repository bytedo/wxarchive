r"""Offline contact-export QA on synthetic contact databases; no Weixin."""
from __future__ import annotations

import io
import json
import sqlite3
import sys
import unittest
from pathlib import Path

from PIL import Image

APP_DIR = Path(__file__).resolve().parents[1]
TEST_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(APP_DIR))
sys.path.insert(0, str(APP_DIR / "backend"))
sys.path.insert(0, str(TEST_DIR))

import contact_export as contacts  # noqa: E402
import test_engine as fixtures  # noqa: E402


def make_contact_db(path: Path, people=(), rooms=(), memberships=(), labels=()):
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            "CREATE TABLE contact(id INTEGER PRIMARY KEY, username TEXT, local_type INTEGER,"
            " alias TEXT, encrypt_username TEXT, flag INTEGER, delete_flag INTEGER,"
            " verify_flag INTEGER, remark TEXT, remark_quan_pin TEXT,"
            " remark_pin_yin_initial TEXT, nick_name TEXT, pin_yin_initial TEXT,"
            " quan_pin TEXT, big_head_url TEXT, small_head_url TEXT, head_img_md5 TEXT,"
            " chat_room_notify INTEGER, is_in_chat_room INTEGER, description TEXT,"
            " extra_buffer BLOB, chat_room_type INTEGER)")
        connection.execute("CREATE TABLE chat_room(id INTEGER PRIMARY KEY, username TEXT,"
                           " owner TEXT, ext_buffer BLOB)")
        connection.execute("CREATE TABLE chatroom_member(room_id INTEGER, member_id INTEGER,"
                           " CONSTRAINT room_member UNIQUE(room_id, member_id))")
        connection.execute("CREATE TABLE contact_label(label_id_ INTEGER PRIMARY KEY,"
                           " label_name_ TEXT, sort_order_ INTEGER)")
        for person in people:
            connection.execute(
                "INSERT INTO contact(id, username, alias, remark, nick_name, delete_flag,"
                " is_in_chat_room, extra_buffer) VALUES(?,?,?,?,?,?,?,?)", person)
        for room in rooms:
            connection.execute("INSERT INTO chat_room(id, username, owner) VALUES(?,?,?)", room)
        for membership in memberships:
            connection.execute("INSERT INTO chatroom_member(room_id, member_id) VALUES(?,?)",
                               membership)
        for label in labels:
            connection.execute("INSERT INTO contact_label VALUES(?,?,?)", label)
        connection.commit()
    finally:
        connection.close()


def png_bytes(color="blue"):
    stream = io.BytesIO()
    Image.new("RGB", (48, 48), color).save(stream, "PNG")
    return stream.getvalue()


def make_head_db(path: Path, avatars):
    connection = sqlite3.connect(path)
    try:
        connection.execute("CREATE TABLE head_image(username TEXT PRIMARY KEY, md5 TEXT,"
                           " image_buffer BLOB, update_time INTEGER)")
        for username, blob in avatars:
            connection.execute("INSERT INTO head_image VALUES(?,?,?,?)",
                               (username, "md5", blob, 1))
        connection.commit()
    finally:
        connection.close()


class ContactDisplayTests(unittest.TestCase):
    def test_display_resolution_grouping_and_members(self):
        with fixtures.temp_workspace() as temporary:
            db = Path(temporary) / "contact.db"
            make_contact_db(
                db,
                people=[(1, "wxid_a", "alias_a", "备注甲", "昵称甲", 0, 0, b"proto"),
                        (2, "wxid_b", "", "", "乙", 0, 0, None),
                        (3, "gh_test", "", "", "某公众号", 0, 0, None),
                        (4, "999@chatroom", "", "", "家族群", 0, 1, None),
                        (5, "wxid_gone", "", "", "已删除", 1, 0, None)],
                rooms=[(10, "999@chatroom", "wxid_a")],
                memberships=[(10, 1), (10, 2), (10, 999)],
                labels=[(1, "家人", 1)])
            data = contacts.load_contacts(db)
            self.assertEqual([entry["username"] for entry in data["contacts"]],
                             ["wxid_b", "wxid_a"], "group/official/deleted stay out")
            by_name = {entry["username"]: entry for entry in data["contacts"]}
            self.assertEqual(by_name["wxid_a"]["display_name"], "备注甲")
            self.assertEqual(by_name["wxid_a"]["alias"], "alias_a")
            group = data["groups"][0]
            self.assertEqual(group["name"], "家族群")
            self.assertEqual(group["owner"], "wxid_a")
            self.assertEqual([member["display_name"] for member in group["members"]],
                             ["备注甲", "乙"])
            self.assertEqual(data["orphan_members"], 1)
            self.assertEqual(data["extra_buffer_count"], 1)
            self.assertEqual(data["labels"], [{"id": 1, "name": "家人"}])

    def test_display_index_prefers_remark_and_skips_deleted(self):
        with fixtures.temp_workspace() as temporary:
            db = Path(temporary) / "contact.db"
            make_contact_db(db, people=[(1, "wxid_a", "", "备注甲", "昵称甲", 0, 0, None),
                                        (2, "wxid_b", "", "", "乙", 0, 0, None),
                                        (3, "wxid_gone", "", "旧备注", "已删除", 1, 0, None)])
            index = contacts.display_index(db)
            self.assertEqual(index["wxid_a"], "备注甲")
            self.assertEqual(index["wxid_b"], "乙")
            self.assertNotIn("wxid_gone", index)

    def test_room_without_contact_row_renders_anonymous_name(self):
        with fixtures.temp_workspace() as temporary:
            db = Path(temporary) / "contact.db"
            make_contact_db(db, rooms=[(10, "12345@chatroom", "")],
                            memberships=[(10, 999)])
            root = Path(temporary) / "archive"
            contacts.export_contacts(db, None, root / "联系人")
            pages = ((root / "联系人" / "index.html").read_text(encoding="utf-8")
                     + (root / "联系人" / "groups.html").read_text(encoding="utf-8"))
            self.assertNotIn("12345@chatroom", pages)
            self.assertRegex(pages, r"用户 [0-9a-f]{4}")


class ContactExportTests(unittest.TestCase):
    def test_export_renders_pages_manifest_avatars_and_cross_links(self):
        with fixtures.temp_workspace() as temporary:
            root = Path(temporary) / "archive"
            db = root / "db" / "contact.db"
            db.parent.mkdir(parents=True)
            make_contact_db(db, people=[(1, "wxid_a", "alias_a", "备注甲", "昵称甲", 0, 0, None),
                                        (2, "999@chatroom", "", "", "家族群", 0, 1, None),
                                        (3, "gh_test", "", "", "某公众号", 0, 0, None),
                                        (4, "wxid_plain", "", "", "", 0, 0, None)],
                            rooms=[(10, "999@chatroom", "wxid_a")],
                            memberships=[(10, 1)])
            head = root / "db" / "head_image.db"
            make_head_db(head, [("wxid_a", png_bytes()), ("999@chatroom", png_bytes("red"))])
            chat_links = {"999@chatroom": "聊天/conversations/abc/index.html"}
            report = contacts.export_contacts(db, head, root / "联系人", chat_links=chat_links)
            self.assertEqual((report["contacts"], report["groups"], report["officials"]), (2, 1, 1))
            index = (root / "联系人" / "index.html").read_text(encoding="utf-8")
            self.assertIn("备注甲", index)
            self.assertIn("搜索名称或微信号", index, "address book offers inline search")
            self.assertIn("data-filter", index)
            self.assertIn("某公众号", index)
            self.assertIn("公众号 · 1", index)
            self.assertNotIn("wxid_a", index, "usernames never reach the HTML")
            self.assertNotIn("wxid_plain", index)
            self.assertRegex(index, r"用户 [0-9a-f]{4}", "nameless contacts render anonymously")
            self.assertGreater(index.find("<script>"), index.find("data-filter"),
                               "search script must run after the rows exist")
            self.assertIn("../聊天/conversations/abc/index.html", index)
            self.assertIn("../assets/avatars/", index)
            groups_page = (root / "联系人" / "groups.html").read_text(encoding="utf-8")
            self.assertIn("家族群", groups_page)
            self.assertIn("data-filter", groups_page, "group cards are searchable")
            self.assertGreater(groups_page.find("<script>"), groups_page.find("data-filter"),
                               "search script must run after the cards exist")
            self.assertIn("../聊天/conversations/abc/index.html", groups_page)
            self.assertIn("备注甲", groups_page)
            manifest = json.loads((root / "联系人" / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["format_version"], 2)
            self.assertEqual(len(list((root / "assets" / "avatars").glob("*.png"))), 2)


if __name__ == "__main__":
    unittest.main()
