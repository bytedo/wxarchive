"""Bounded, offline media references from the public WeChat 4 schemas.

Message packed_info_data uses image=(3,4), video=(4,8); the separate
MessageResourceInfo.packed_info uses (2,1). Unknown length-delimited fields
are opaque. Only the documented hash is projected; packed bytes and keys
never enter records, diagnostics or exceptions.
"""
from __future__ import annotations

import re
import sqlite3

from sns_snapshot import check_cancel


MAX_PACKED_BYTES = 1024 * 1024
MAX_PACKED_FIELDS = 512
MAX_RESOURCE_ROWS = 64
_HASH = re.compile(rb"[0-9a-fA-F]{32}")


class MediaIndexError(ValueError):
    def __init__(self, code="media_reference_invalid"):
        self.code = code
        super().__init__({
            "media_reference_invalid": "媒体关联信息未通过格式校验。",
            "media_schema_unsupported": "媒体关联数据库格式暂不受支持。",
            "media_database_unavailable": "媒体关联数据库暂时无法读取。",
            "media_ambiguous": "同一消息的媒体关联信息互相冲突。",
        }.get(code, "媒体关联信息暂时无法读取。"))


def _varint(data, offset):
    value = 0
    for count in range(10):
        if offset >= len(data):
            raise MediaIndexError()
        byte = data[offset]
        offset += 1
        if count == 9 and byte > 1:
            raise MediaIndexError()
        value |= (byte & 127) << (count * 7)
        if not byte & 128:
            return value, offset
    raise MediaIndexError()


def _fields(data, budget):
    offset = 0
    while offset < len(data):
        budget[0] += 1
        if budget[0] > MAX_PACKED_FIELDS:
            raise MediaIndexError()
        tag, offset = _varint(data, offset)
        number, wire = tag >> 3, tag & 7
        if not 0 < number < 2**29 or wire not in (0, 1, 2, 5):
            raise MediaIndexError()
        if wire == 0:
            value, offset = _varint(data, offset)
        else:
            if wire == 2:
                size, offset = _varint(data, offset)
            else:
                size = 8 if wire == 1 else 4
            end = offset + size
            if end > len(data):
                raise MediaIndexError()
            value, offset = data[offset:end], end
        yield number, wire, value


def parse_packed_media(blob, kind, *, source="message"):
    """Return one trusted storage identifier, never a content checksum guess."""
    if kind not in ("image", "video") or source not in ("message", "resource"):
        raise MediaIndexError()
    if blob is None or blob == b"":
        return None
    if not isinstance(blob, (bytes, bytearray, memoryview)) or len(blob) > MAX_PACKED_BYTES:
        raise MediaIndexError()
    top, inner = ((3, 4) if kind == "image" else (4, 8)) if source == "message" else (2, 1)
    budget, selected = [0], None
    for number, wire, value in _fields(memoryview(blob), budget):
        if number != top:
            continue
        if wire != 2:
            raise MediaIndexError()
        for child, child_wire, child_value in _fields(value, budget):
            if child != inner:
                continue
            if child_wire != 2 or not _HASH.fullmatch(child_value):
                raise MediaIndexError()
            checksum = bytes(child_value).decode("ascii").lower()
            if selected is not None and selected != checksum:
                raise MediaIndexError()
            selected = checksum
    return ({"kind": kind, "md5": selected,
             "source": "message_packed_info" if source == "message" else "message_resource"}
            if selected else None)


def _quote(value):
    return '"' + value.replace('"', '""') + '"'


def _columns(connection, table):
    return {re.sub(r"[_\s]+", "", row[1]).casefold(): row[1]
            for row in connection.execute("PRAGMA table_info(" + _quote(table) + ")")}


def _integer(value, *, minimum=0):
    if type(value) is int:
        result = value
    elif isinstance(value, str) and re.fullmatch(r"-?[0-9]{1,20}", value):
        result = int(value)
    else:
        return None
    return result if minimum <= result <= 2**63 - 1 else None


def lookup_resource_media(connection, record, *, kind=None, cancel=None):
    """Bind chat, local id, creation time and full type before reading a blob.

    A reused local id in another conversation or at another time must never
    identify a resource. There is deliberately no latest-row fallback.
    """
    check_cancel(cancel)
    if not isinstance(record, dict):
        return None
    username = record.get("conversation_username")
    local_id = _integer(record.get("local_id"))
    created = _integer(record.get("create_time"))
    local_type = _integer(record.get("local_type"), minimum=-(2**63))
    if (not isinstance(username, str) or not username or len(username) > 1024
            or "\0" in username or None in (local_id, created, local_type)):
        return None
    actual_kind = {2: "image", 3: "image", 43: "video", 62: "video"}.get(local_type & 0xffffffff)
    kind = actual_kind if kind is None else kind
    if kind not in ("image", "video") or kind != actual_kind:
        return None
    if cancel is not None:
        connection.set_progress_handler(lambda: int(cancel.is_set()), 1000)
    try:
        tables = {row[0].casefold(): row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"chatname2id", "messageresourceinfo"} <= tables.keys():
            raise MediaIndexError("media_schema_unsupported")
        chats, messages = tables["chatname2id"], tables["messageresourceinfo"]
        names, columns = _columns(connection, chats), _columns(connection, messages)
        if ("username" not in names or not {"chatid", "messagelocalid", "messagecreatetime",
                "messagelocaltype", "packedinfo"} <= columns.keys()):
            raise MediaIndexError("media_schema_unsupported")
        data = "m." + _quote(columns["packedinfo"])
        rows = connection.execute(
            f"SELECT typeof({data}),length({data}),"
            f"CASE WHEN length({data})<=? THEN {data} ELSE NULL END "
            f"FROM {_quote(messages)} m JOIN {_quote(chats)} c "
            f"ON c.rowid=m.{_quote(columns['chatid'])} "
            f"WHERE c.{_quote(names['username'])}=? COLLATE BINARY "
            f"AND m.{_quote(columns['messagelocalid'])}=? "
            f"AND m.{_quote(columns['messagecreatetime'])}=? "
            f"AND m.{_quote(columns['messagelocaltype'])}=? LIMIT ?",
            (MAX_PACKED_BYTES, username, local_id, created, local_type, MAX_RESOURCE_ROWS + 1)).fetchall()
        check_cancel(cancel)
        if len(rows) > MAX_RESOURCE_ROWS:
            raise MediaIndexError("media_ambiguous")
        selected = None
        for storage, length, blob in rows:
            check_cancel(cancel)
            if storage == "null" or length == 0:
                continue
            if storage != "blob" or not isinstance(length, int) or length > MAX_PACKED_BYTES:
                raise MediaIndexError()
            reference = parse_packed_media(blob, kind, source="resource")
            if reference is not None:
                if selected is not None and reference != selected:
                    raise MediaIndexError("media_ambiguous")
                selected = reference
        return selected
    except sqlite3.Error:
        check_cancel(cancel)
        raise MediaIndexError("media_database_unavailable") from None
    finally:
        if cancel is not None:
            connection.set_progress_handler(None, 0)
