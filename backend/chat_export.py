"""Extract chat conversations from decrypted message shards and export them.

Full-archive milestone M1 (text layer): conversation discovery across all
message shards via the md5(Name2Id.user_name) table mapping, message decoding
(zstd content unpacking, type dispatch, appmsg titles) and offline Markdown
export with a per-account manifest. Works on decrypted snapshot paths, so it
is testable without Weixin. Message bodies are written only to the requested
output directory and never logged.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import html
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

from wx_zstd import ZstdError as _ZstdError, decompress_zstd

from chat_content import parse_message_content
from chat_media_index import MAX_PACKED_BYTES, MediaIndexError, parse_packed_media
import page_assets
from sns_snapshot import check_cancel

ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
CONVERSATION_DIR = re.compile(r"conversations/[0-9a-f]{32}")

# appmsg <type> values seen in real traffic; unknown subtypes keep the number.
APPMSG_LABELS = {"5": "链接", "6": "文件", "57": "引用"}

# local_type low 32 bits → readable label; unknown values keep the raw number.
TYPE_LABELS = {1: "文本", 2: "图片", 3: "图片", 34: "语音", 42: "名片", 43: "视频", 62: "视频",
               47: "表情", 48: "位置", 49: "链接/文件", 50: "通话", 64: "通话", 10000: "系统", 10002: "系统"}
MONTH_PAGE_LIMIT = 500
RECORD_SCHEMA_VERSION = 1


def _zstd_decompress(blob: bytes) -> bytes:
    return decompress_zstd(blob)


def _message_text(raw, marker) -> str:
    """Decode message_content: plain text, or zstd when WCDB marks it packed."""
    if raw is None:
        return ""
    if isinstance(raw, (bytes, bytearray, memoryview)):
        raw = bytes(raw)
        if raw[:4] == ZSTD_MAGIC or marker == 4:
            raw = _zstd_decompress(raw)
        return raw.decode("utf-8")
    if isinstance(raw, str):
        return raw
    raise TypeError("unsupported message content storage type")


def _base_type(local_type) -> int:
    return int(local_type) & 0xFFFFFFFF


def _type_label(local_type) -> str:
    base = _base_type(local_type)
    label = TYPE_LABELS.get(base)
    if label is None:
        return f"未知类型 {int(local_type)}"
    if int(local_type) > 0xFFFFFFFF:
        return f"{label}(子类型 {int(local_type) >> 32})"
    return label


def _msg_tables(connection):
    return [row[0] for row in connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg\\_%' ESCAPE '\\'")]


def _record_base_type(message):
    try:
        return _base_type(message.get("base_type", message.get("local_type", 1)) or 1)
    except (TypeError, ValueError):
        return 1


def _call_kind(message):
    base_type = _record_base_type(message)
    try:
        local_type = int(message.get("local_type", base_type) or base_type)
        if _base_type(local_type) == base_type:
            return _type_label(local_type)
    except (TypeError, ValueError):
        pass
    return "通话"


def message_content_fields(message: dict) -> dict:
    """Reuse readable fields, or interpret a legacy record without changing it."""
    if message.get("parse_status") == "error":
        return {"content_text": "[不可解析] 内容解码失败", "content_format": "text",
                "content_parse_status": "unsupported", "content_fields": {}}
    sender = message.get("sender_username") or message.get("sender") or ""
    is_group = message.get("is_group") or str(message.get("conversation_username") or "").endswith("@chatroom")
    base_type = _record_base_type(message)
    if isinstance(message.get("content_text"), str):
        fields = message.get("content_fields")
        fields = fields if isinstance(fields, dict) else {}
        reparsed = None
        # Version-2 records could retain the entire VoIP envelope as their
        # "readable" text, including after a group prefix had been removed.
        # Reinterpret just the newly supported call records. Current call
        # fields and every ordinary cached message retain the fast reuse path.
        if base_type in (50, 64) and (fields.get("kind") != "call"
                or message["content_text"].lstrip("\ufeff \r\n\t").startswith("<")
                or message["content_text"] == message.get("content")):
            reparsed = parse_message_content(message.get("content") or "", base_type,
                                             group_sender_evidence=sender if is_group else None)
            if reparsed["content_fields"].get("kind") == "call":
                return reparsed
        if is_group and sender and "group_sender_protocol_prefix" not in fields:
            if reparsed is None:
                reparsed = parse_message_content(message.get("content") or "", base_type,
                                                 group_sender_evidence=sender)
            if "group_sender_protocol_prefix" in reparsed["content_fields"]:
                return reparsed
        return {"content_text": message["content_text"],
                "content_format": message.get("content_format") or "text",
                "content_parse_status": message.get("content_parse_status") or "ok",
                "content_fields": fields}
    return parse_message_content(message.get("content") or "", base_type,
                                 group_sender_evidence=sender if is_group else None)


def _summary(kind: str, base_type: int, text: str, parsed=None) -> str:
    """A readable preview; protocol fields remain in the original content."""
    parsed = parsed if parsed is not None else parse_message_content(text, base_type)
    readable, fields = parsed["content_text"], parsed["content_fields"]
    if base_type == 1 or base_type in (10000, 10002):
        return readable.replace("\r\n", "\n").strip() or "（空消息）"
    if fields.get("kind") == "call":
        return readable.strip() or "[通话]"
    if base_type == 49:  # Real type-49 messages are 64-bit packed; match the base.
        subtype = str(fields.get("app_type", ""))
        title = fields.get("title") or fields.get("file_name")
        label = APPMSG_LABELS.get(subtype, f"卡片{subtype}" if subtype else "链接/文件")
        return f"[{label}] {title}" if title else f"[{label}]"
    if kind.startswith("未知类型"):
        return f"[{kind}] {readable}".strip()
    if parsed["content_format"] == "wechat_xml" and readable:
        return readable
    return f"[{kind}]"


def readable_record(record: dict) -> dict:
    """Add clear text and a safe preview to new or legacy source records.

    Source content, exact IDs, decoding state and recovery bytes are preserved.
    This also gives old connection caches and standalone exports the same
    interpretation as freshly decoded message shards.
    """
    parsed = message_content_fields(record)
    base_type = _record_base_type(record)
    kind = (_call_kind(record) if parsed["content_fields"].get("kind") == "call" else
            record.get("kind") or TYPE_LABELS.get(base_type, "未识别消息"))
    summary = "[不可解析] 内容解码失败" if record.get("parse_status") == "error" else _summary(
        kind, base_type, record.get("content") or "", parsed)
    derived = {**record, **parsed, "summary": summary}
    if parsed["content_fields"].get("kind") == "call":
        derived["kind"] = kind
    return derived


def _human_size(size):
    """Compact byte label for media placeholders; matches the desktop hints."""
    value = float(size or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.0f} {unit}" if unit in ("B", "TB") else f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} B"


def _connect(snapshot: Path):
    return sqlite3.connect(Path(snapshot).resolve().as_uri() + "?mode=ro&immutable=1", uri=True)


def message_shards(storage: Path):
    """Chat message shards are message_<digits>.db; the FTS/resource/revoke
    siblings in the same folder are separate databases, not shards."""
    return sorted(path for path in storage.glob("message_*.db")
                  if re.fullmatch(r"message_\d+\.db", path.name))


def _packed_info_select(connection, table):
    """Read the optional protocol BLOB with a bound, including older schemas."""
    columns = {row[1].casefold(): row[1] for row in connection.execute(
        'PRAGMA table_info("' + table.replace('"', '""') + '")')}
    name = columns.get("packed_info_data")
    if name is None:
        return "NULL,NULL"
    quoted = 'm."' + name.replace('"', '""') + '"'
    return f"CASE WHEN length({quoted})<={MAX_PACKED_BYTES} THEN {quoted} ELSE NULL END,length({quoted})"


def discover_conversations(shard_paths, cancel=None) -> list[dict]:
    """Aggregate Msg_* tables across shards into per-username conversations."""
    conversations = {}
    for snapshot in shard_paths:
        connection = _connect(Path(snapshot))
        try:
            digest_to_name = {}
            for (user_name,) in connection.execute("SELECT user_name FROM Name2Id"):
                digest_to_name[user_name] = hashlib.md5(user_name.encode("utf-8")).hexdigest()
            tables = _msg_tables(connection)
            for table in tables:
                username = next((name for name, digest in digest_to_name.items()
                                 if digest == table.removeprefix("Msg_")), None)
                if username is None:
                    continue  # A conversation whose Name2Id row vanished; keep it invisible.
                stats = connection.execute(
                    f'SELECT COUNT(*), MIN(create_time), MAX(create_time) FROM "{table}"').fetchone()
                entry = conversations.setdefault(username, {
                    "username": username, "message_count": 0, "first_time": None,
                    "last_time": None, "is_group": username.endswith("@chatroom"),
                    "shards": []})
                entry["message_count"] += stats[0]
                entry["shards"].append({"snapshot": str(snapshot), "table": table})
                if stats[1] is not None and (entry["first_time"] is None or stats[1] < entry["first_time"]):
                    entry["first_time"] = stats[1]
                if stats[2] is not None and (entry["last_time"] is None or stats[2] > entry["last_time"]):
                    entry["last_time"] = stats[2]
        finally:
            connection.close()
        check_cancel(cancel)
    return sorted(conversations.values(), key=lambda item: item["last_time"] or 0, reverse=True)


def load_messages(shard_paths, username: str, cancel=None, *,
                  is_group: bool | None = None) -> list[dict]:
    """Decode one conversation's messages across shards, ordered by sort_seq."""
    digest = hashlib.md5(username.encode("utf-8")).hexdigest()
    rows = []
    for shard_index, snapshot in enumerate(shard_paths):
        check_cancel(cancel)
        connection = _connect(Path(snapshot))
        try:
            table = f"Msg_{digest}"
            exists = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
            if not exists:
                continue
            packed_select = _packed_info_select(connection, table)
            source_name = re.match(r"^message_(\d+)(?:[-.]|$)", Path(snapshot).name)
            shard_identity = "message_" + source_name.group(1) if source_name else "shard_" + str(shard_index)
            for row in connection.execute(
                    f'SELECT m.server_id, m.local_type, m.sort_seq, m.create_time, '
                    f'm.message_content, m.WCDB_CT_message_content, n.user_name, m.local_id, {packed_select} '
                    f'FROM "{table}" m LEFT JOIN Name2Id n ON n.rowid = m.real_sender_id '
                    f"ORDER BY m.sort_seq, m.local_id"):
                check_cancel(cancel)
                rows.append({"server_id": row[0], "local_type": row[1], "sort_seq": row[2],
                             "create_time": row[3], "raw_content": row[4], "marker": row[5],
                             "sender": row[6] or "", "local_id": row[7],
                             "packed_info_data": row[8], "packed_info_size": row[9],
                             "source_shard": shard_identity})
        finally:
            connection.close()
        check_cancel(cancel)
    rows.sort(key=lambda item: (item["sort_seq"], item["create_time"] or 0))
    messages, seen_servers = [], set()
    for row in rows:
        check_cancel(cancel)
        if row["server_id"]:
            if row["server_id"] in seen_servers:
                continue  # Shard migration kept copies; one physical message, one entry.
            seen_servers.add(row["server_id"])
        messages.append(_decode_message_row(row, username,
                                            is_group if is_group is not None else username.endswith("@chatroom")))
    check_cancel(cancel)
    return messages


def _decode_message_row(row, conversation_username: str = "", is_group: bool = False):
    conversation_username = row.get("conversation_username") or conversation_username
    if "is_group" in row:
        is_group = bool(row["is_group"])
    else:
        is_group = is_group or conversation_username.endswith("@chatroom")
    kind = _type_label(row["local_type"])
    base_type = _base_type(row["local_type"])
    recovery = {}
    try:
        text = _message_text(row["raw_content"], row["marker"])
    except (ValueError, TypeError, _ZstdError):
        text = ""
        raw = row["raw_content"]
        if isinstance(raw, (bytes, bytearray, memoryview)):
            raw_bytes, storage = bytes(raw), "blob"
        else:
            raw_bytes = str(raw).encode("utf-8", "surrogatepass")
            storage = "text" if isinstance(raw, str) else type(raw).__name__
        recovery = {"parse_error": "内容解码失败",
                    "raw_content_b64": base64.b64encode(raw_bytes).decode("ascii"),
                    "raw_content_encoding": "base64", "raw_content_storage": storage}
    parsed = (message_content_fields({"parse_status": "error"}) if recovery else
              parse_message_content(text, base_type,
                                    group_sender_evidence=row["sender"] if is_group else None))
    media_context = {}
    if "local_id" in row and row["local_id"] is not None:
        media_context["local_id"] = str(row["local_id"])
    if isinstance(row.get("source_shard"), str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", row["source_shard"]):
        media_context["source_shard"] = row["source_shard"]
    media_kind = {2: "image", 3: "image", 43: "video", 62: "video"}.get(base_type)
    if media_kind:
        try:
            if isinstance(row.get("packed_info_size"), int) and row["packed_info_size"] > MAX_PACKED_BYTES:
                raise MediaIndexError()
            reference = parse_packed_media(row.get("packed_info_data"), media_kind)
            if reference:
                media_context["media_reference"] = reference
        except MediaIndexError as error:
            media_context["media_reference_error"] = error.code
    return {
        "server_id": row["server_id"], "sort_seq": row["sort_seq"],
        "local_type": row["local_type"], "kind": kind, "base_type": base_type,
        "sender": row["sender"], "time": row["create_time"], "content": text,
        "conversation_username": conversation_username, "is_group": is_group,
        "summary": "[不可解析] 内容解码失败" if recovery else _summary(kind, base_type, text, parsed),
        "parse_status": "error" if recovery else "ok", **parsed, **recovery, **media_context}


def _message_record(message, contacts):
    """The stable raw-record shape shared by JSON and every render's JSONL.

    IDs are decimal strings, including 64-bit packed local_type/sort_seq.
    A missing server ID stays empty so local-only messages are not deduplicated
    as though they shared a real server identity. Content is decoded source
    text, not an HTML/Markdown summary.
    """
    parsed = message_content_fields(message)
    is_call = parsed["content_fields"].get("kind") == "call"
    kind = _call_kind(message) if is_call else message["kind"]
    summary = (_summary(kind, _record_base_type(message), message["content"], parsed)
               if is_call else message["summary"])
    record = {
        "server_id": str(message["server_id"]) if message["server_id"] else "",
        "sort_seq": "" if message["sort_seq"] is None else str(message["sort_seq"]),
        "local_type": "" if message["local_type"] is None else str(message["local_type"]),
        "base_type": message["base_type"], "kind": kind,
        "sender_username": message["sender"],
        "sender": _display_name(contacts, message["sender"]),
        "time": message["time"], "create_time": message["time"], "content": message["content"],
        "summary": summary, "parse_status": message["parse_status"],
        **parsed,
    }
    if message.get("conversation_username"):
        record["conversation_username"] = message["conversation_username"]
    for key in ("local_id", "source_shard", "media_reference", "media_reference_error"):
        if key in message:
            record[key] = message[key]
    if message["parse_status"] == "error":
        record.update({key: message[key] for key in (
            "parse_error", "raw_content_b64", "raw_content_encoding", "raw_content_storage")})
    return record


def _write_message_records(folder: Path, messages, contacts, cancel=None) -> int:
    """Publish one complete UTF-8 JSONL without truncating a previous copy."""
    check_cancel(cancel)
    temporary = None
    decode_errors = 0
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n",
                                         prefix=".messages-", suffix=".jsonl.tmp",
                                         dir=folder, delete=False) as stream:
            temporary = Path(stream.name)
            for message in messages:
                check_cancel(cancel)
                record = _message_record(message, contacts)
                stream.write(json.dumps(record, ensure_ascii=False, allow_nan=False,
                                        separators=(",", ":")) + "\n")
                decode_errors += record["parse_status"] == "error"
            stream.flush()
            os.fsync(stream.fileno())
        check_cancel(cancel)
        os.replace(temporary, folder / "messages.jsonl")
        return decode_errors
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


_format_time = page_assets.format_time


def _short_time(timestamp) -> str:
    """Compact bubble stamp: MM-DD HH:MM this year, full date otherwise."""
    if not timestamp:
        return "未知时间"
    local = time.localtime(timestamp)
    fmt = "%m-%d %H:%M" if local.tm_year == time.localtime().tm_year else "%Y-%m-%d %H:%M"
    return time.strftime(fmt, local)


def export_markdown(shard_paths, out_dir: Path, cancel=None, username=None,
                    contact_snapshot=None, usernames=None, progress=None) -> dict:
    """Export the conversation list and every conversation's message log."""
    out_dir = Path(out_dir)
    contacts = _load_contacts(contact_snapshot, cancel)
    conversations = discover_conversations(shard_paths, cancel)
    conversations = _select_conversations(conversations, username, usernames)
    total = len(conversations)
    manifest = {"format_version": 1, "record_schema_version": RECORD_SCHEMA_VERSION,
                "domain": "chat", "render": "markdown",
                "conversations": []}
    for conversation in conversations:
        check_cancel(cancel)
        messages = load_messages(shard_paths, conversation["username"], cancel)
        digest = hashlib.md5(conversation["username"].encode("utf-8")).hexdigest()
        folder = out_dir / "conversations" / digest
        folder.mkdir(parents=True, exist_ok=True)
        peer_display = _display_name(contacts, conversation["username"])
        lines = [f"# 与 {peer_display} 的聊天",
                 "",
                 f"> {len(messages)} 条消息 · {'群聊' if conversation['is_group'] else '单聊'}"
                 f" · {_format_time(conversation['first_time'])} 至 {_format_time(conversation['last_time'])}",
                 ""]
        for message in messages:
            check_cancel(cancel)
            sender = _display_name(contacts, message["sender"])
            lines.append(f"- [{_format_time(message['time'])}] {sender}（{message['kind']}）：{message['summary']}")
        (folder / "messages.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
        decode_errors = _write_message_records(folder, messages, contacts, cancel)
        manifest["conversations"].append({
            "username": conversation["username"], "is_group": conversation["is_group"],
            "display_name": peer_display,
            "message_count": len(messages), "first_time": conversation["first_time"],
            "last_time": conversation["last_time"], "dir": f"conversations/{digest}",
            "data": f"conversations/{digest}/messages.jsonl", "decode_errors": decode_errors})
        if progress:
            progress(manifest["conversations"].__len__(), total)
    out_dir.mkdir(parents=True, exist_ok=True)
    _merge_previous_conversations(out_dir, manifest)
    (out_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"conversations": len(manifest["conversations"]),
            "messages": sum(item["message_count"] for item in manifest["conversations"]),
            "decode_errors": sum(item.get("decode_errors", 0) for item in manifest["conversations"]),
            "out_dir": str(out_dir)}


def _select_conversations(conversations, username=None, usernames=None):
    """Keep username back-compat; usernames wins when provided."""
    if usernames is not None:
        wanted = set(usernames)
        return [item for item in conversations if item["username"] in wanted]
    if username:
        return [item for item in conversations if item["username"] == username]
    return conversations


def _merge_previous_conversations(out_dir: Path, manifest: dict) -> None:
    """Selective re-export keeps conversations absent from this run.

    Previous entries are keyed by the per-username digest directory; this
    run's entries win on the same key. A missing, unreadable or
    foreign-render previous manifest means a fresh export. Stale directories
    are dropped loudly instead of leaving dead links in the session list.
    """
    manifest_path = out_dir / "manifest.json"
    if not manifest_path.is_file():
        return
    try:
        previous = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        print("旧清单不可读，按全新导出处理。", file=sys.stderr, flush=True)
        return
    if previous.get("domain") != "chat" or previous.get("render") != manifest["render"]:
        print("旧清单渲染格式不符，按全新导出处理。", file=sys.stderr, flush=True)
        return
    exported = {item["dir"]: item for item in manifest["conversations"]}
    kept = []
    for item in previous.get("conversations") or []:
        directory = item.get("dir") or ""
        if directory in exported or not CONVERSATION_DIR.fullmatch(directory):
            continue
        if (out_dir / directory).is_dir():
            kept.append(item)
        else:
            print("旧会话目录已不存在，清单不再收录。", file=sys.stderr, flush=True)
    if kept:
        manifest["conversations"].extend(kept)
        manifest["conversations"].sort(
            key=lambda item: item.get("last_time") or 0, reverse=True)
        print(f"清单合并 {len(kept)} 个未重新导出的旧会话", file=sys.stderr, flush=True)


def export_json(shard_paths, out_dir: Path, cancel=None, usernames=None,
                contact_snapshot=None, progress=None) -> dict:
    """Export conversations as structured JSON for programmatic reuse.

    Every message keeps decoded source text, source IDs, the readable sender
    label and raw username. Decode failures keep a placeholder and source bytes
    for recovery. Media-bearing messages keep their source text, type and
    summary; this exporter does not copy binary attachment files.
    """
    out_dir = Path(out_dir)
    contacts = _load_contacts(contact_snapshot, cancel)
    conversations = _select_conversations(discover_conversations(shard_paths, cancel),
                                          None, usernames)
    manifest = {"format_version": 1, "record_schema_version": RECORD_SCHEMA_VERSION,
                "domain": "chat", "render": "json",
                "label_note": "sender 为备注/昵称显示名（匿名化规则同 HTML 页面）；"
                              "sender_username 为原始用户名。",
                "conversations": []}
    total = len(conversations)
    for done, conversation in enumerate(conversations, 1):
        check_cancel(cancel)
        peer = conversation["username"]
        messages = load_messages(shard_paths, peer, cancel)
        payload = {
            "record_schema_version": RECORD_SCHEMA_VERSION,
            "username": peer, "is_group": conversation["is_group"],
            "display_name": _display_name(contacts, peer),
            "first_time": conversation["first_time"],
            "last_time": conversation["last_time"],
            "message_count": len(messages),
            "decode_errors": sum(message["parse_status"] == "error" for message in messages),
            "messages": [_message_record(message, contacts) for message in messages],
        }
        digest = hashlib.md5(peer.encode("utf-8")).hexdigest()
        folder = out_dir / "conversations" / digest
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "messages.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
        decode_errors = _write_message_records(folder, messages, contacts, cancel)
        manifest["conversations"].append({
            "username": peer, "is_group": conversation["is_group"],
            "display_name": payload["display_name"],
            "message_count": len(messages),
            "first_time": conversation["first_time"],
            "last_time": conversation["last_time"],
            "dir": f"conversations/{digest}",
            "data": f"conversations/{digest}/messages.jsonl", "decode_errors": decode_errors})
        if progress:
            progress(done, total)
    out_dir.mkdir(parents=True, exist_ok=True)
    _merge_previous_conversations(out_dir, manifest)
    (out_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"conversations": len(manifest["conversations"]),
            "messages": sum(item["message_count"] for item in manifest["conversations"]),
            "decode_errors": sum(item.get("decode_errors", 0) for item in manifest["conversations"]),
            "out_dir": str(out_dir)}


def _infer_self(shard_paths, cancel=None):
    """The account holder sends messages in nearly every conversation, so the
    globally most frequent sender is self — peers only appear in their own.
    Name2Id rowids are shard-local, so counting happens per shard through a
    join and aggregates usernames, never raw rowids."""
    counts = _sender_counts(shard_paths, cancel)
    if not counts:
        return None
    return max(counts, key=lambda key: counts[key])


def _sender_counts(shard_paths, cancel=None):
    """Per-username message frequency; feeds self inference and avatar wishes."""
    counts = {}
    for snapshot in shard_paths:
        connection = _connect(Path(snapshot))
        try:
            for table in _msg_tables(connection):
                for user_name, count in connection.execute(
                        f'SELECT n.user_name, COUNT(*) FROM "{table}" m '
                        f"JOIN Name2Id n ON n.rowid = m.real_sender_id GROUP BY 1"):
                    counts[user_name] = counts.get(user_name, 0) + count
        finally:
            connection.close()
        check_cancel(cancel)
    return counts


def _load_contacts(contact_snapshot, cancel=None):
    if not contact_snapshot:
        return {}
    from contact_export import display_index
    return display_index(contact_snapshot, cancel)


def _display_name(contacts, username, fallback="未知"):
    """HTML labels show remark/nickname only; unnamed identities stay anonymous."""
    if username and username in contacts:
        return contacts[username]
    if username:
        from contact_export import mask_name
        return mask_name(username)
    return fallback


def _direction(message, peer: str, self_user, is_group: bool) -> str:
    sender = message["sender"]
    if self_user:
        return "right" if sender == self_user else "left"
    if not is_group and sender and sender != peer:
        return "right"  # Single chats only have two parties; self inference failed.
    return "left"


def _avatar_tag(avatars: dict, username: str, fallback: str, prefix: str) -> str:
    escape = html.escape
    entry = avatars.get(username) if avatars else None
    if entry and entry.get("path"):
        return ('<img class="avatar" src="'
                f'{escape(prefix, quote=True)}assets/{escape(entry["path"], quote=True)}" alt="">')
    return (f'<span class="avatar placeholder">'
            f'{escape((fallback or "?")[:1])}</span>')


def _bubble(message, peer: str, self_user, is_group: bool,
            contacts=None, avatars=None, prefix: str = "../../../../") -> str:
    escape = html.escape
    parsed = message_content_fields(message)
    text = parsed["content_text"]
    fields = parsed["content_fields"]
    kind = _call_kind(message) if fields.get("kind") == "call" else message["kind"]
    if message.get("parse_status") == "error":
        body = '<span class="media">[不可解析] 内容解码失败</span>'
    elif message["base_type"] in (10000, 10002) or message["kind"] == "系统":
        return f'<div class="system">{escape(message["summary"])}</div>'
    elif message["base_type"] == 49:
        url = fields.get("url")
        if not isinstance(url, str) or not url.lower().startswith(("http://", "https://")):
            url = None
        hint = "" if url or fields.get("kind") != "file" else (
            " · " + escape(_human_size(fields["size"])) if fields.get("size") else "")
        body = (f'<a href="{escape(url, quote=True)}" target="_blank"'
                f' rel="noopener noreferrer">{escape(text or message["summary"])}</a>'
                if url else f'{escape(text or message["summary"])}{hint}')
    elif message["kind"] == "文本":
        body = escape(text)
    else:
        hint = " · " + _human_size(fields["size"]) if fields.get("size") else ""
        body = (f'<span class="media">'
                f'{escape(text if parsed["content_format"] == "wechat_xml" else message["summary"])}'
                f'{escape(hint)}</span>')
    side = _direction(message, peer, self_user, is_group)
    sender = _display_name(contacts, message["sender"])
    avatar = _avatar_tag(avatars, message["sender"], sender, prefix)
    stamp = escape(_short_time(message["time"]))
    label = "" if kind == "文本" else f' · {escape(kind)}'
    return (f'<div class="msg {side}">{avatar}'
            f'<div class="body"><div class="meta">{stamp} · {escape(sender)}'
            f'{label}</div><div class="bubble">{body}</div></div></div>')


CHAT_CSS = ("main{max-width:640px}"
            "footer.site{max-width:640px;padding-bottom:var(--space-lg)}"
            ".msg{margin:10px 0;display:flex;gap:8px}"
            ".msg.left{flex-direction:row}.msg.right{flex-direction:row-reverse}"
            ".msg .body{display:flex;flex-direction:column;max-width:78%}"
            ".msg.left .body{align-items:flex-start}.msg.right .body{align-items:flex-end}"
            ".msg .avatar{width:34px;height:34px;margin-top:18px}"
            ".msg .avatar.placeholder{font-size:15px}"
            ".msg .meta{font-size:12px;color:var(--color-secondary);margin:0 4px 2px}"
            ".bubble{background:var(--color-panel);border-radius:var(--radius-control);"
            "padding:8px 12px;max-width:78%;word-break:break-word;white-space:pre-wrap}"
            ".right .bubble{background:var(--color-bubble)}"
            ".bubble .media{color:var(--color-secondary)}"
            "ul.sessions{list-style:none;margin:0;padding:0}"
            "ul.sessions a{display:flex;align-items:center;gap:10px;"
            "background:var(--color-panel);border-radius:var(--radius-card);"
            "padding:8px 12px;margin:6px 0;text-decoration:none;color:inherit}"
            "ul.sessions a:hover{background:var(--color-hover)}"
            "ul.sessions a:active{background:var(--color-pressed)}")


def _write_page(path: Path, title: str, body: str, back: str, root: Path,
                months, current_label, previous, next_page, position=None,
                prefix="../../../../"):
    month_links = "".join(
        f'<a href="{html.escape(link, quote=True)}"'
        f'{" class=current" if label == current_label else ""}>{html.escape(label)}</a>'
        for label, link in months)
    pager = "".join(f'<a href="{html.escape(target, quote=True)}">{text}</a>'
                    for text, target in (("上一页", previous), ("下一页", next_page)) if target)
    position_html = f"<span class='pos'>第 {position} 页</span>" if position else ""
    months_nav = f"<nav class='months' aria-label='按月跳转'>{month_links}</nav>"
    footer = f"<footer class='site'>{position_html}{pager}</footer>"
    document = page_assets.page(title, months_nav + body + footer, current="chat",
                                root=root, prefix=prefix, extra_css=CHAT_CSS,
                                header_extra=f"<a href='{html.escape(back, quote=True)}'>"
                                             "← 会话列表</a>")
    path.write_text(document, encoding="utf-8")


def _month_pages(messages, cancel=None):
    """Group messages by month, then split oversized months into parts."""
    grouped = {}
    for message in messages:
        stamp = message["time"]
        key = time.strftime("%Y-%m", time.localtime(stamp)) if stamp else "未知时间"
        grouped.setdefault(key, []).append(message)
    pages = []
    for key in sorted(grouped):
        chunk = grouped[key]
        for part in range(0, len(chunk), MONTH_PAGE_LIMIT):
            ordinal = part // MONTH_PAGE_LIMIT
            pages.append({"label": f"{key}·{ordinal + 1}" if len(chunk) > MONTH_PAGE_LIMIT else key,
                          "month": key, "part": ordinal if len(chunk) > MONTH_PAGE_LIMIT else None,
                          "messages": chunk[part:part + MONTH_PAGE_LIMIT]})
        check_cancel(cancel)
    return pages


def export_html(shard_paths, out_dir: Path, cancel=None, username=None,
                contact_snapshot=None, avatar_db=None, usernames=None,
                progress=None) -> dict:
    """Render conversations as offline monthly-paginated HTML pages."""
    out_dir = Path(out_dir)
    conversations = discover_conversations(shard_paths, cancel)
    conversations = _select_conversations(conversations, username, usernames)
    contacts = _load_contacts(contact_snapshot, cancel)
    sender_counts = _sender_counts(shard_paths, cancel)
    self_user = max(sender_counts, key=lambda key: sender_counts[key]) if sender_counts else None
    if self_user and self_user not in contacts:
        contacts = {self_user: "我", **contacts}
    avatars = _shared_avatars(avatar_db, set(sender_counts) | {c["username"] for c in conversations},
                              out_dir, cancel)
    manifest = {"format_version": 1, "record_schema_version": RECORD_SCHEMA_VERSION,
                "domain": "chat", "render": "html",
                "self_note": "方向由发送者频次推断，历史消息不区分当日头像",
                "label_note": "页面标签只显示备注/昵称（无则匿名化）；正文按可读形式展示，解码失败有明确标记。"
                              "原始解码文本见会话 messages.jsonl，可能包含用户名与技术字段。",
                "conversations": []}
    total = len(conversations)
    for done, conversation in enumerate(conversations, 1):
        check_cancel(cancel)
        peer = conversation["username"]
        peer_display = _display_name(contacts, peer)
        messages = load_messages(shard_paths, peer, cancel)
        digest = hashlib.md5(peer.encode("utf-8")).hexdigest()
        folder = out_dir / "conversations" / digest
        (folder / "pages").mkdir(parents=True, exist_ok=True)
        pages = _month_pages(messages, cancel)
        month_index = []
        page_meta = []
        for ordinal, page in enumerate(pages):
            filename = (f"{page['month']}-p{page['part'] + 1}.html" if page["part"] is not None
                        else f"{page['month']}.html")
            page_meta.append({"label": page["label"], "file": f"pages/{filename}",
                              "count": len(page["messages"])})
            month_index.append((page["label"], f"pages/{filename}"))
        for ordinal, page in enumerate(pages):
            check_cancel(cancel)
            body = "".join(_bubble(message, peer, self_user, conversation["is_group"],
                                   contacts, avatars)
                           for message in page["messages"])
            previous = page_meta[ordinal - 1]["file"] if ordinal else None
            following = page_meta[ordinal + 1]["file"] if ordinal + 1 < len(page_meta) else None
            position = f"{ordinal + 1} / {len(pages)}" if len(pages) > 1 else None
            _write_page(folder / "pages" / page_meta[ordinal]["file"].removeprefix("pages/"),
                        f"与 {peer_display} 的聊天", body, "../index.html", out_dir.parent,
                        month_index, page["label"], previous, following, position)
        summary = (f"<div class='system'>{len(messages)} 条消息 · "
                   f"{'群聊' if conversation['is_group'] else '单聊'} · "
                   f"{html.escape(_format_time(conversation['first_time']))} 至 "
                   f"{html.escape(_format_time(conversation['last_time']))}</div>")
        _write_page(folder / "index.html", f"与 {peer_display} 的聊天",
                    summary + "".join(_bubble(message, peer, self_user, conversation["is_group"],
                                              contacts, avatars, "../../../")
                                      for message in messages[:12]),
                    "../../index.html", out_dir.parent, month_index, None, None, None,
                    prefix="../../../")
        decode_errors = _write_message_records(folder, messages, contacts, cancel)
        manifest["conversations"].append({
            "username": peer, "is_group": conversation["is_group"],
            "display_name": peer_display,
            "avatar": (avatars.get(peer, {}).get("path") if avatars else None),
            "message_count": len(messages), "first_time": conversation["first_time"],
            "last_time": conversation["last_time"], "dir": f"conversations/{digest}",
            "page": f"conversations/{digest}/index.html", "months": page_meta,
            "data": f"conversations/{digest}/messages.jsonl", "decode_errors": decode_errors})
        if progress:
            progress(done, total)
    out_dir.mkdir(parents=True, exist_ok=True)
    _merge_previous_conversations(out_dir, manifest)
    def _row_avatar(item):
        stored = item.get("avatar")
        if stored and (out_dir.parent / "assets" / stored).is_file():
            return (f'<img class="avatar" src="../assets/'
                    f'{html.escape(stored, quote=True)}" alt="">')
        return _avatar_tag(avatars, item["username"], item["display_name"], "../")

    rows = "".join(
        f"<li data-filter><a href='{html.escape(item['page'], quote=True)}'>"
        f"{_row_avatar(item)}"
        f"<span class='name'>{html.escape(item['display_name'])}</span>"
        f"<span class='sub'>{item['message_count']:,} 条"
        f"{' · 群聊' if item['is_group'] else ''}{_last_day(item['last_time'])}"
        f"</span></a></li>"
        for item in manifest["conversations"])
    total_messages = sum(item["message_count"] for item in manifest["conversations"])
    body = (page_assets.report_notes(
                f"{len(manifest['conversations'])} 个会话 · {total_messages:,} 条消息",
                manifest.get("self_note", ""),
                manifest.get("label_note", ""))
            + page_assets.search_toolbar("搜索会话名称")
            + f"<ul class='sessions' id='list'>{rows}</ul>")
    document = page_assets.page("聊天归档", body, current="chat", root=out_dir.parent,
                                prefix="../", extra_css=CHAT_CSS,
                                scripts=page_assets.list_scripts())
    out_dir.joinpath("index.html").write_text(document, encoding="utf-8")
    (out_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"conversations": len(manifest["conversations"]),
            "messages": sum(item["message_count"] for item in manifest["conversations"]),
            "pages": sum(len(item["months"]) for item in manifest["conversations"]),
            "decode_errors": sum(item.get("decode_errors", 0) for item in manifest["conversations"]),
            "out_dir": str(out_dir)}


def _last_day(timestamp):
    """Short date for the session list; empty when the time is unknown."""
    return f" · {time.strftime('%Y-%m-%d', time.localtime(timestamp))}" if timestamp else ""


def _shared_avatars(avatar_db, usernames, out_dir: Path, cancel=None):
    """Content-addressed avatars under <archive root>/assets, shared with contacts."""
    if not avatar_db:
        return {}
    from avatar_cache import save_avatars
    return save_avatars(avatar_db, usernames, out_dir.parent / "assets", cancel)


def main(argv=None):
    parser = argparse.ArgumentParser(description="导出聊天记录（文本层，M1）")
    parser.add_argument("--account", type=Path, required=True, help="账号目录（含 db_storage）")
    parser.add_argument("--pid", type=int, help="微信主进程 PID；缺省自动检测")
    parser.add_argument("--out", type=Path, required=True, help="导出目录")
    parser.add_argument("--format", choices=("html", "markdown"), default="html",
                        help="渲染格式，缺省 html 静态分页")
    parser.add_argument("--username", help="只导出该会话")
    parser.add_argument("--keep-snapshots", action="store_true", help="保留解密副本（默认用后即删）")
    args = parser.parse_args(argv)

    import engine
    from decrypt_service import DecryptService
    pid = args.pid if args.pid is not None else engine.MomentsEngine.detect_weixin()["pid"]
    shards = message_shards(args.account / "db_storage" / "message")
    if not shards:
        raise SystemExit(f"未找到聊天分片：{args.account / 'db_storage' / 'message'}")
    storage = args.account / "db_storage"
    contact_db = storage / "contact" / "contact.db"
    avatar_db = storage / "head_image" / "head_image.db"
    service = DecryptService(pid)
    try:
        snapshots = [service.open(shard) for shard in shards]
        contact_snapshot = service.open(contact_db) if contact_db.is_file() else None
        avatar_snapshot = service.open(avatar_db) if avatar_db.is_file() else None
        if args.format == "markdown":
            report = export_markdown(snapshots, args.out, username=args.username,
                                     contact_snapshot=contact_snapshot)
        else:
            report = export_html(snapshots, args.out, username=args.username,
                                 contact_snapshot=contact_snapshot, avatar_db=avatar_snapshot)
    finally:
        if not args.keep_snapshots:
            service.close()
    print(f"导出完成：{report['conversations']} 个会话，{report['messages']} 条消息 → {report['out_dir']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
