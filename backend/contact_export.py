"""Export the address book and group directory from the decrypted contact DB.

Full-archive milestone M2: a static address-book page plus a group directory,
shared content-addressed avatars under <archive root>/assets/avatars, and the
display index (remark over nickname) that chat pages use to replace raw
usernames. extra_buffer protobuf fields are only counted this milestone, so
per-contact labels stay deferred with the label list exported as metadata.
Works on decrypted snapshot paths, so it is testable without Weixin. Contact
identities are written only to the requested output directory, never logged.
"""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import sqlite3
import sys
from pathlib import Path

from avatar_cache import save_avatars
from sns_snapshot import check_cancel

import page_assets
_SEARCH_PLACEHOLDER = "搜索名称或微信号"


def _connect(snapshot: Path):
    return sqlite3.connect(Path(snapshot).resolve().as_uri() + "?mode=ro&immutable=1", uri=True)


def mask_name(username: str) -> str:
    """Stable anonymous label for identities without a cached nickname/remark;
    HTML pages never show raw usernames."""
    return f"用户 {hashlib.md5(username.encode('utf-8')).hexdigest()[:4]}"


def display_index(contact_snapshot, cancel=None) -> dict:
    """username → 备注优先于昵称; chat pages never need the full contact rows."""
    result = {}
    connection = _connect(contact_snapshot)
    try:
        for username, remark, nick_name in connection.execute(
                "SELECT username, remark, nick_name FROM contact"
                " WHERE delete_flag = 0 AND username != ''"):
            result[username] = remark or nick_name or mask_name(username)
    finally:
        connection.close()
    check_cancel(cancel)
    return result


def load_contacts(contact_snapshot, cancel=None) -> dict:
    """Resolve the address book, group directory and member relations."""
    result = {"contacts": [], "officials": [], "groups": [], "labels": [],
              "extra_buffer_count": 0, "orphan_members": 0}
    connection = _connect(contact_snapshot)
    try:
        info = {}
        ids = {}
        for row in connection.execute(
                "SELECT id, username, alias, remark, nick_name, delete_flag,"
                " is_in_chat_room, (extra_buffer IS NOT NULL AND length(extra_buffer) > 0)"
                " FROM contact WHERE username != ''"):
            row_id, username, alias, remark, nick_name, delete_flag, in_room, has_extra = row
            result["extra_buffer_count"] += 1 if has_extra else 0
            if delete_flag:
                continue
            entry = {"username": username, "nickname": nick_name or "", "remark": remark or "",
                     "alias": alias or "", "is_group": username.endswith("@chatroom"),
                     "is_official": username.startswith("gh_"),
                     "is_member": bool(in_room),
                     "display_name": remark or nick_name or mask_name(username)}
            info[username] = entry
            ids[row_id] = username
        rooms = {}
        for room_id, room_user, owner in connection.execute(
                "SELECT id, username, owner FROM chat_room"):
            rooms[room_id] = {"username": room_user, "owner": owner or "", "members": []}
        for room_id, member_id in connection.execute(
                "SELECT room_id, member_id FROM chatroom_member"):
            room = rooms.get(room_id)
            if room is None:
                continue
            username = ids.get(member_id)
            if username is None:
                result["orphan_members"] += 1  # Left the address book; keep the seat silent.
                continue
            room["members"].append(info.get(username, {"username": username,
                                                       "display_name": username}))
        result["contacts"] = sorted(
            (entry for entry in info.values() if not entry["is_group"] and not entry["is_official"]),
            key=lambda entry: entry["display_name"])
        result["officials"] = sorted(
            (entry for entry in info.values() if entry["is_official"]),
            key=lambda entry: entry["display_name"])
        result["groups"] = sorted(
            ({"username": room["username"],
              "name": info.get(room["username"], {}).get("display_name")
                      or mask_name(room["username"]),
              "owner": room["owner"], "member_count": len(room["members"]),
              "members": room["members"]} for room in rooms.values()),
            key=lambda group: group["name"])
        result["labels"] = [{"id": label_id, "name": name} for label_id, name in
                            connection.execute(
                                "SELECT label_id_, label_name_ FROM contact_label ORDER BY sort_order_")]
    finally:
        connection.close()
    check_cancel(cancel)
    return result


def _avatar_tag(avatars: dict, username: str, fallback: str, prefix: str) -> str:
    escape = html.escape
    entry = avatars.get(username)
    if entry and entry.get("path"):
        return ('<img class="avatar" src="'
                f'{escape(prefix, quote=True)}assets/{escape(entry["path"], quote=True)}" alt="">')
    return (f'<span class="avatar placeholder">'
            f'{escape((fallback or "?")[:1])}</span>')


def _row(entry, avatars, prefix, chat_links) -> str:
    escape = html.escape
    username = entry["username"]
    avatar = _avatar_tag(avatars, username, entry["display_name"], prefix)
    sub = escape(entry["alias"]) if entry["alias"] else ""
    name = escape(entry["display_name"])
    inner = f"{avatar}<span class=\"name\">{name}</span>"
    if sub:
        inner += f'<span class="sub">微信号 {sub}</span>'
    link = chat_links.get(username) if chat_links else None
    if link:
        return f'<a class="row" data-filter href="{escape(prefix + link, quote=True)}">{inner}</a>'
    return f'<div class="row" data-filter>{inner}</div>'


def _render_address_book(out_dir: Path, data: dict, avatars: dict, chat_links):
    prefix = "../"
    friends = "".join(_row(entry, avatars, prefix, chat_links) for entry in data["contacts"]
                      if not entry["is_official"])
    officials = "".join(_row(entry, avatars, prefix, chat_links) for entry in data["officials"])
    groups = "".join(_row({"username": group["username"], "display_name": group["name"],
                           "alias": f"{group['member_count']} 名成员"},
                          avatars, prefix, chat_links) for group in data["groups"])
    friend_count = len(data["contacts"])
    official_count = len(data["officials"])
    sections = []
    if data["groups"]:
        sections.append(f"<section><h2 class='divide'>群聊 · {len(data['groups'])}</h2>{groups}</section>")
    if friends:
        sections.append(f"<section><h2 class='divide'>联系人 · {friend_count}</h2>{friends}</section>")
    if officials:
        sections.append(f"<section><h2 class='divide'>公众号 · {official_count}</h2>{officials}</section>")
    if not sections:
        sections.append("<div class='empty'>没有可显示的联系人</div>")
    body = (page_assets.report_notes(
                f"联系人 {friend_count} · 公众号 {official_count} · 群聊 {len(data['groups'])}",
                "头像来自本机最近缓存；页面标签只显示备注/昵称，未缓存身份显示首字占位")
            + page_assets.search_toolbar(_SEARCH_PLACEHOLDER)
            + "".join(sections))
    document = page_assets.page("联系人", body, current="contacts", root=out_dir.parent,
                                prefix="../", scripts=page_assets.list_scripts())
    out_dir.joinpath("index.html").write_text(document, encoding="utf-8")


def _render_groups(out_dir: Path, data: dict, avatars: dict, chat_links):
    prefix = "../"
    escape = html.escape
    sections = []
    for group in data["groups"]:
        avatar = _avatar_tag(avatars, group["username"], group["name"], prefix)
        link = chat_links.get(group["username"]) if chat_links else None
        title = (f'<a href="{escape(prefix + link, quote=True)}">{escape(group["name"])}</a>'
                 if link else escape(group["name"]))
        owner = next((member for member in group["members"]
                      if member["username"] == group["owner"]), None)
        owner_note = f" · 群主 {escape(owner['display_name'])}" if owner else ""
        members = "".join(
            f'<a class="member" href="{escape(prefix + chat_links[member["username"]], quote=True)}">'
            f'{escape(member["display_name"])}</a>'
            if chat_links and member["username"] in chat_links
            else f'<span class="member">{escape(member["display_name"])}</span>'
            for member in group["members"])
        sections.append(f'<div class="group" data-filter>{avatar}<h3>{title}</h3>'
                        f'<span class="sub">{group["member_count"]} 名成员{owner_note}</span>'
                        f'<div class="members">{members}</div></div>')
    sections.insert(0, page_assets.search_toolbar(_SEARCH_PLACEHOLDER))
    if len(sections) == 1:
        sections.append("<div class='empty'>没有可显示的群聊</div>")
    document = page_assets.page(
        "群目录", "".join(sections), current="contacts", root=out_dir.parent,
        prefix="../", scripts=page_assets.list_scripts(),
        header_extra="<a href='index.html'>← 联系人</a>")
    out_dir.joinpath("groups.html").write_text(document, encoding="utf-8")


def export_contacts(contact_snapshot, avatar_db, out_dir: Path, cancel=None,
                    chat_links=None) -> dict:
    """Render 联系人/index.html + groups.html + manifest into the archive root."""
    out_dir = Path(out_dir)
    data = load_contacts(contact_snapshot, cancel)
    usernames = {entry["username"] for entry in data["contacts"]}
    usernames.update(entry["username"] for entry in data["officials"])
    usernames.update(group["username"] for group in data["groups"])
    usernames.update(group["owner"] for group in data["groups"] if group["owner"])
    for group in data["groups"]:
        usernames.update(member["username"] for member in group["members"])
    avatars = (save_avatars(avatar_db, usernames, out_dir.parent / "assets", cancel)
               if avatar_db else {})
    out_dir.mkdir(parents=True, exist_ok=True)
    _render_address_book(out_dir, data, avatars, chat_links)
    _render_groups(out_dir, data, avatars, chat_links)
    manifest = {
        "format_version": 2, "domain": "contacts", "render": "html",
        "sort_note": "按显示名 Unicode 顺序排列；拼音排序与联系人标签需解析 extra_buffer，后续里程碑补充",
        "avatar_note": "头像来自本机最近缓存，非历史头像；未缓存时显示首字占位",
        "labels": data["labels"],
        "extra_buffer_count": data["extra_buffer_count"],
        "orphan_members": data["orphan_members"],
        "contacts": [{**entry, "avatar": avatars.get(entry["username"], {}).get("path"),
                      "chat_page": (chat_links or {}).get(entry["username"])}
                     for entry in data["contacts"]],
        "officials": [{**entry, "avatar": avatars.get(entry["username"], {}).get("path")}
                      for entry in data["officials"]],
        "groups": [{**group, "members": [{**member,
                                          "avatar": avatars.get(member["username"], {}).get("path")}
                                         for member in group["members"]]}
                   for group in data["groups"]],
    }
    (out_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"contacts": len(data["contacts"]), "groups": len(data["groups"]),
            "officials": len(data["officials"]),
            "members": sum(group["member_count"] for group in data["groups"]),
            "avatars": len(avatars), "out_dir": str(out_dir)}


def main(argv=None):
    parser = argparse.ArgumentParser(description="导出通讯录与群目录（M2）")
    parser.add_argument("--account", type=Path, required=True, help="账号目录（含 db_storage）")
    parser.add_argument("--pid", type=int, help="微信主进程 PID；缺省自动检测")
    parser.add_argument("--out", type=Path, required=True, help="归档根目录（联系人写入 <out>/联系人）")
    parser.add_argument("--keep-snapshots", action="store_true", help="保留解密副本（默认用后即删）")
    args = parser.parse_args(argv)

    import engine
    from decrypt_service import DecryptService
    pid = args.pid if args.pid is not None else engine.MomentsEngine.detect_weixin()["pid"]
    storage = args.account / "db_storage"
    contact_db = storage / "contact" / "contact.db"
    avatar_db = storage / "head_image" / "head_image.db"
    if not contact_db.is_file():
        raise SystemExit(f"未找到联系人库：{contact_db}")
    service = DecryptService(pid)
    try:
        snapshot = service.open(contact_db)
        avatar_snapshot = service.open(avatar_db) if avatar_db.is_file() else None
        report = export_contacts(snapshot, avatar_snapshot, args.out / "联系人")
    finally:
        if not args.keep_snapshots:
            service.close()
    print(f"导出完成：{report['contacts']} 位联系人，{report['groups']} 个群 → {report['out_dir']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
