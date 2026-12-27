"""Build a local, queryable companion from explicitly declared archive sources.

Only the Python standard library is used. Source content is read, never changed;
the complete owned data directory is replaced only after validation succeeds.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from contextlib import contextmanager
import csv
import datetime as dt
from functools import lru_cache
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shutil
import sqlite3
import sys
import uuid

import chat_content


SCHEMA_VERSION = 1
DATASET_KIND = "wechat-moments-dataset"
LOCAL_TIMEZONE = dt.timezone(dt.timedelta(hours=8))
# Historical domains remain readable so existing datasets keep their schema
# and ownership checks. New account summaries include only the active domains.
DOMAINS = ("moments", "chat", "contacts", "favorites", "media")
AGGREGATE_DOMAINS = ("moments", "chat")
PRODUCTS = {
    "朋友圈": ("moments", "html"),
    "聊天记录": ("chat", "html"), "聊天记录-JSON": ("chat", "json"),
    "聊天记录-MARKDOWN": ("chat", "markdown"),
    "联系人": ("contacts", "html"), "联系人-JSON": ("contacts", "json"),
    "收藏": ("favorites", "html"), "收藏-JSON": ("favorites", "json"),
    "媒体库": ("media", "html"),
}
_PRIVATE_PARTS = {"data", ".local", "work", "decrypt-cache", "decrypt-sessions", ".git", ".venv"}
_TIME_COLUMNS = (
    ("timestamp_epoch", "INTEGER", True), ("datetime_utc", "TEXT", True),
    ("local_day", "TEXT", True), ("local_month", "TEXT", True),
    ("local_hour", "INTEGER", True), ("source_time", "TEXT", True),
)
_BASE = (("account_id", "TEXT", False), ("domain", "TEXT", False))
# Table order also supplies the foreign-key insertion order.
TABLES = {
    "identities": (
        ("identity_id", "TEXT", False), *_BASE, ("source_id", "TEXT", True),
        ("display_name", "TEXT", False), ("kind", "TEXT", False),
        ("remark", "TEXT", False), ("nickname", "TEXT", False), ("alias", "TEXT", False),
        ("avatar_path", "TEXT", True), ("source_path", "TEXT", True),
    ),
    "conversations": (
        ("container_id", "TEXT", False), *_BASE, ("source_id", "TEXT", True),
        ("identity_id", "TEXT", True), ("title", "TEXT", False), ("kind", "TEXT", False),
        ("is_group", "INTEGER", False), ("declared_count", "INTEGER", True),
        ("record_count", "INTEGER", False), ("coverage", "TEXT", False),
        ("first_timestamp_epoch", "INTEGER", True), ("last_timestamp_epoch", "INTEGER", True),
        ("source_path", "TEXT", True), ("view_path", "TEXT", True),
    ),
    "records": (
        ("record_id", "TEXT", False), *_BASE, ("container_id", "TEXT", True),
        ("sender_id", "TEXT", True), ("source_id", "TEXT", True), ("sort_seq", "TEXT", True),
        ("base_type", "INTEGER", True), ("title", "TEXT", False), ("content", "TEXT", False),
        ("summary", "TEXT", False), ("kind", "TEXT", False),
        ("parse_status", "TEXT", False), ("parse_error", "TEXT", True), *_TIME_COLUMNS,
        ("source_path", "TEXT", True), ("view_path", "TEXT", True),
    ),
    "interactions": (
        ("interaction_id", "TEXT", False), *_BASE, ("record_id", "TEXT", False),
        ("kind", "TEXT", False), ("actor_id", "TEXT", True), ("reply_to_id", "TEXT", True),
        ("source_id", "TEXT", True), ("content", "TEXT", False), *_TIME_COLUMNS,
        ("source_path", "TEXT", True), ("view_path", "TEXT", True),
    ),
    "media": (
        ("media_id", "TEXT", False), *_BASE, ("record_id", "TEXT", True),
        ("container_id", "TEXT", True), ("source_id", "TEXT", True), ("ordinal", "INTEGER", False),
        ("kind", "TEXT", False), ("status", "TEXT", False), ("filename", "TEXT", False),
        ("mime_type", "TEXT", True), ("bytes", "INTEGER", True), ("local_path", "TEXT", True),
        ("content_hash", "TEXT", True), ("width", "INTEGER", True), ("height", "INTEGER", True),
        ("reason", "TEXT", False), *_TIME_COLUMNS,
        ("source_path", "TEXT", True), ("view_path", "TEXT", True),
    ),
    "group_members": (
        ("membership_id", "TEXT", False), *_BASE, ("group_id", "TEXT", False),
        ("member_id", "TEXT", False), ("ordinal", "INTEGER", False),
        ("role", "TEXT", False), ("source_path", "TEXT", True),
    ),
    "favorite_tags": (
        ("tag_id", "TEXT", False), *_BASE, ("record_id", "TEXT", False),
        ("tag", "TEXT", False), ("ordinal", "INTEGER", False),
    ),
    "labels": (
        ("label_id", "TEXT", False), *_BASE, ("identity_id", "TEXT", True),
        ("label", "TEXT", False), ("ordinal", "INTEGER", False), ("source_path", "TEXT", True),
    ),
}
FOREIGN_KEYS = {
    "conversations": {"identity_id": ("identities", "identity_id")},
    "records": {"container_id": ("conversations", "container_id"), "sender_id": ("identities", "identity_id")},
    "interactions": {"record_id": ("records", "record_id"), "actor_id": ("identities", "identity_id"),
                     "reply_to_id": ("identities", "identity_id")},
    "media": {"record_id": ("records", "record_id"), "container_id": ("conversations", "container_id")},
    "group_members": {"group_id": ("identities", "identity_id"), "member_id": ("identities", "identity_id")},
    "favorite_tags": {"record_id": ("records", "record_id")},
    "labels": {"identity_id": ("identities", "identity_id")},
}
INDEXES = {
    "records": (("domain", "local_day"), ("container_id", "timestamp_epoch"), ("sender_id",),
                ("kind",), ("timestamp_epoch",), ("local_month",), ("source_id",)),
    "identities": (("source_id",), ("kind",)),
    "conversations": (("domain", "title"),),
    "interactions": (("record_id", "kind"), ("actor_id",), ("local_day",)),
    "media": (("record_id",), ("kind", "status"), ("local_day",)),
    "group_members": (("group_id", "member_id"),),
    "favorite_tags": (("tag",),), "labels": (("identity_id",),),
}
PATH_COLUMNS = {"source_path", "view_path", "local_path", "avatar_path"}


class AnalysisError(RuntimeError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


class AnalysisCancelled(RuntimeError):
    pass


def _check(cancel):
    if cancel is not None and cancel.is_set():
        raise AnalysisCancelled("结构化导出已取消，原数据集已保留。")


def _text(value):
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _source_id(value):
    return None if value is None or value in ("", "0", 0) else _text(value)


def _integer(value, *, nonnegative=False):
    try:
        if value is None or isinstance(value, bool) or isinstance(value, float) and not value.is_integer():
            return None
        result = int(value)
        if not -(2**63) <= result < 2**63 or nonnegative and result < 0:
            return None
        return result
    except (ValueError, TypeError, OverflowError):
        return None


def _time(value):
    result = {column[0]: None for column in _TIME_COLUMNS}
    if value is None or isinstance(value, bool):
        return result
    raw = _text(value)
    result["source_time"] = raw or None
    raw = raw.strip()
    if not raw or raw in {"0", "0.0", "0000-00-00 00:00:00"}:
        return result
    try:
        if re.fullmatch(r"[+-]?\d+(?:\.\d+)?", raw):
            seconds = float(raw)
            if not math.isfinite(seconds) or seconds <= 0:
                return result
            moment = dt.datetime.fromtimestamp(seconds, dt.timezone.utc)
        else:
            moment = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=LOCAL_TIMEZONE)
            moment = moment.astimezone(dt.timezone.utc)
            if moment.timestamp() <= 0:
                return result
        local = moment.astimezone(LOCAL_TIMEZONE)
        result.update(timestamp_epoch=int(moment.timestamp()),
                      datetime_utc=moment.isoformat(timespec="seconds").replace("+00:00", "Z"),
                      local_day=local.strftime("%Y-%m-%d"), local_month=local.strftime("%Y-%m"), local_hour=local.hour)
    except (ValueError, OverflowError, OSError):
        pass
    return result


def _stable(namespace, *parts):
    raw = json.dumps(parts, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return namespace + ":" + hashlib.sha256(raw).hexdigest()


def _path(root, relative, *, base=None, required=False, allow_data=False, directory=False, candidate_only=False):
    """Resolve a declared path without accepting traversal, drives or links."""
    if not isinstance(relative, str) or not relative or "\x00" in relative:
        if required:
            raise AnalysisError("invalid_source_path", "来源清单缺少有效的归档内相对路径。")
        return None
    normalized = relative.replace("\\", "/")
    parts = PurePosixPath(normalized).parts
    if (PureWindowsPath(relative).drive or normalized.startswith("/") or ":" in normalized
            or any(part in {"..", "."} for part in normalized.split("/"))
            or any(part.casefold() in _PRIVATE_PARTS - ({"data"} if allow_data else set()) for part in parts)):
        raise AnalysisError("unsafe_source_path", "来源清单含归档之外或受保护目录的引用。")
    candidate = (base or root).joinpath(*parts)
    if not candidate.is_relative_to(root) or candidate.resolve() != candidate:
        raise AnalysisError("unsafe_source_path", "来源清单含外部文件引用或符号链接。")
    if candidate_only:
        return candidate
    exists = candidate.is_dir() if directory else candidate.is_file()
    if not exists:
        if required:
            raise AnalysisError("source_missing", "结构化导出所需的已声明来源文件不存在。")
        return None
    return candidate


def _load(path):
    try:
        with path.open("r", encoding="utf-8-sig") as stream:
            value = json.load(stream)
        if not isinstance(value, dict):
            raise ValueError()
        return value
    except (ValueError, UnicodeError, RecursionError):
        raise AnalysisError("invalid_source", "结构化导出的来源清单不是有效的 JSON 对象。") from None


def _write_json(path, value):
    with path.open("w", encoding="utf-8", newline="\n") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write("\n")


def _hash(path, cancel=None):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            _check(cancel)
            digest.update(block)
    return digest.hexdigest()


def _schema(*, legacy_chat=False):
    descriptions = {
        "account_id": "调用者固定的本机账号标识；不代表已验证的服务器身份。",
        "domain": "数据域：moments/chat/contacts/favorites/media。",
        "source_id": "来源清单的原始标识，以 TEXT 保存；缺失时为 NULL。",
        "content": "来源正文原样保存，含 Unicode、换行及可能存在的原始 XML。",
        "summary": "来源提供的摘要；不截断、不替代 content。",
        "timestamp_epoch": "Unix 秒；未知、0、无效值为 NULL，不写入虚假的 1970 年日期。",
        "datetime_utc": "同一时刻的 ISO 8601 UTC（Z）表示；未知为 NULL。",
        "local_day": "固定 UTC+08:00 的 YYYY-MM-DD，不随运行机器时区改变。",
        "local_month": "固定 UTC+08:00 的 YYYY-MM。", "local_hour": "固定 UTC+08:00 的 0–23 小时。",
        "source_time": "用于时间解析的原始标量文本；时间格式未知时也予以保留。",
        "source_path": "产品根目录内、实际存在的来源清单或消息 JSONL 路径。",
        "view_path": "产品根目录内、实际存在的原归档阅读文件路径。",
        "local_path": "产品根目录内实际存在的媒体文件；缺失或占位时为 NULL。",
        "avatar_path": "产品根目录内实际存在的头像文件，非历史头像证明。",
        "declared_count": "来源清单声明的累计行数；不是本次任务的增量数。",
        "record_count": "此容器实际纳入 records 的行数。",
        "coverage": "complete/missing_source/partial/demo，仅描述本地已存清单覆盖。",
        "sort_seq": "来源排序标量，以 TEXT 避免大整数精度损失。",
        "parse_status": "ok 表示来源正文已解码；error 或其他非 ok 状态表示来源解析未完成。",
        "parse_error": "来源提供的正文解析问题说明；原始恢复字节只保留在来源 JSONL。",
    }
    record_descriptions = {} if legacy_chat else {
        "content": "聊天为可读分析文本，优先来源 content_text，旧来源由共享消息解析器派生；其他域保留来源正文。聊天原 XML/正文仍在 source_path 指向的原消息 content 中。",
        "summary": "聊天保留已清理协议 XML 的来源短摘要，缺少摘要时使用可读正文；其他域保留来源摘要。",
    }
    return {
        "schema_version": SCHEMA_VERSION, "timezone": "+08:00",
        "id_semantics": "ID 为包含账号、数据域、容器与来源 ID 的确定性哈希；无来源 ID 时使用内容、排序信息及相同内容的出现序号。",
        "text_semantics": ("SQLite/JSONL 保留正文；不额外复制 CDN/AES/key 字段。正文自身可能含私人技术信息。" if legacy_chat else
                           "聊天 records.content/summary 保存可读分析文本；原 XML/正文及恢复字节通过 source_path 定位原消息，不再次复制。其他域正文保持来源语义，不额外复制 CDN/AES/key 字段。"),
        "csv": {"encoding": "UTF-8 BOM", "null": "", "formula_protection": "危险文本单元格前加单引号；长数字 ID 同样保护。SQLite/JSONL 不改写。"},
        "tables": {name: {
            "primary_key": columns[0][0],
            "columns": [{"name": col, "type": kind, "nullable": nullable,
                         "semantics": (record_descriptions.get(col) if name == "records" else None)
                                      or descriptions.get(col, "稳定关联标识。" if col.endswith("_id") else col)}
                        for col, kind, nullable in columns],
            "foreign_keys": {key: {"table": target[0], "column": target[1]}
                             for key, target in FOREIGN_KEYS.get(name, {}).items()},
            "indexes": [list(index) for index in INDEXES.get(name, ())],
        } for name, columns in TABLES.items()},
    }


def _chat_base_type(row):
    base_type = _integer(row.get("base_type"))
    if base_type is None:
        local_type = _text(row.get("local_type"))
        base_type = int(local_type) & 0xFFFFFFFF if re.fullmatch(r"-?\d{1,20}", local_type) else None
    return base_type


def _chat_record_text(row, raw_content):
    """Derive analysis text without changing the source or its ID fingerprint."""
    if row.get("parse_status") == "error":
        return raw_content, "[不可解析] 内容解码失败"
    base_type = _chat_base_type(row) or 0
    body = row.get("content_text")
    if not isinstance(body, str):
        body = chat_content.parse_message_content(raw_content, base_type)["content_text"]
    summary = row.get("summary")
    if summary is None or summary == "":
        summary = body
    else:
        summary = chat_content.parse_message_content(_text(summary), base_type)["content_text"]
    return body, summary


class _Dataset:
    def __init__(self, root, stage, account_id, domain, cancel, demo):
        self.root, self.stage = root, stage
        self.account_id, self.domain, self.cancel, self.demo = account_id, domain, cancel, demo
        self.warnings, self.products = [], []
        self.occurrences = defaultdict(int)
        self.declared_records = 0
        self.connection = sqlite3.connect(stage / "archive.sqlite")
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA foreign_keys=ON")
        self.connection.execute("PRAGMA trusted_schema=OFF")
        if cancel is not None:
            self.connection.set_progress_handler(lambda: int(cancel.is_set()), 1000)
        for name, columns in TABLES.items():
            fields = [f'"{col}" {kind}' + (" NOT NULL" if not nullable else "")
                      + (" PRIMARY KEY" if index == 0 else "") for index, (col, kind, nullable) in enumerate(columns)]
            fields += [f'FOREIGN KEY("{col}") REFERENCES "{table}"("{key}")'
                       for col, (table, key) in FOREIGN_KEYS.get(name, {}).items()]
            self.connection.execute(f'CREATE TABLE "{name}" ({",".join(fields)})')
        self.connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    def insert(self, table, values, *, replace=False):
        _check(self.cancel)
        supplied = {"account_id": self.account_id, "domain": self.domain, **values}
        columns = TABLES[table]
        row = [supplied.get(col, None if nullable else 0 if kind == "INTEGER" else "") for col, kind, nullable in columns]
        names = ",".join('"' + col[0] + '"' for col in columns)
        verb = "INSERT OR REPLACE" if replace else "INSERT"
        self.connection.execute(f'{verb} INTO "{table}" ({names}) VALUES ({",".join("?" for _ in row)})', row)

    def warning(self, code, message, source=None, container=None):
        value = {"code": code, "message": message}
        if source is not None:
            value["source_path"] = self.relative(source)
        if container:
            value["container_id"] = container
        if value not in self.warnings:
            self.warnings.append(value)

    def relative(self, path):
        return path.relative_to(self.root).as_posix() if path is not None else None

    def link(self, value, base=None):
        return self.relative(_path(self.root, value, base=base)) if value else None

    def identity(self, source, name="", *, kind="user", source_path=None, avatar=None, base=None,
                 remark="", nickname="", alias="", context=""):
        sid, name = _source_id(source), _text(name)
        if not sid and not name:
            return None
        key = _stable("identity", self.account_id, self.domain, sid or ["anonymous", context, name])
        old = self.connection.execute("SELECT * FROM identities WHERE identity_id=?", (key,)).fetchone()
        values = {"identity_id": key, "source_id": sid, "display_name": name or sid or "",
                  "kind": kind if sid else "unknown", "remark": _text(remark), "nickname": _text(nickname),
                  "alias": _text(alias), "avatar_path": self.link(avatar, base), "source_path": self.relative(source_path)}
        if old is None:
            self.insert("identities", values)
        else:
            # Enrich a referenced sender without deleting a referenced row.
            updates = {key: value for key, value in values.items() if value and key != "identity_id"
                       and (not old[key] or key == "display_name" and old[key] == old["source_id"])}
            if updates:
                self.connection.execute("UPDATE identities SET " + ",".join(f'"{col}"=?' for col in updates)
                                        + " WHERE identity_id=?", (*updates.values(), key))
        return key

    def container(self, source_id, title, *, kind, source_path, view_path=None, declared=None, identity=None):
        identifier = _stable("container", self.account_id, self.domain, _text(source_id))
        self.insert("conversations", {"container_id": identifier, "source_id": _source_id(source_id),
                    "identity_id": identity, "title": _text(title), "kind": kind, "is_group": int(kind == "group"),
                    "declared_count": _integer(declared, nonnegative=True), "record_count": 0,
                    "coverage": "demo" if self.demo else "complete", "source_path": self.relative(source_path),
                    "view_path": self.relative(view_path)})
        return identifier

    def row_id(self, namespace, container, source_id, fallback):
        sid = _source_id(source_id)
        base = _stable(namespace, self.account_id, self.domain, container, ["source", sid] if sid else ["content", fallback])
        ordinal = self.occurrences[base]
        self.occurrences[base] += 1
        if ordinal and sid:
            self.warning("duplicate_source_id", "同一容器内有重复来源 ID，已按出现次序分别保留。")
        return base if ordinal == 0 else _stable(namespace, base, ordinal)

    def record(self, row, container, source, view=None, *, source_id=None, content=None, title=None,
               sender=None, sender_name=None, time=None, kind=None):
        body = _text(row.get("content") if content is None else content)
        source_body = body
        summary = _text(row.get("summary"))
        if self.domain == "chat":
            body, summary = _chat_record_text(row, source_body)
        title = _text(row.get("title") if title is None else title)
        kind = _text(row.get("kind") if kind is None else kind) or "unknown"
        when = _time(row.get("time") if time is None else time)
        sid = _source_id(source_id)
        identifier = self.row_id("record", container, sid, [source_body, title, kind, row.get("sort_seq"),
                                                            when["source_time"], sender, sender_name])
        identity = self.identity(sender, sender_name, source_path=source, context=identifier + ":sender")
        parse_status = _text(row.get("parse_status")) or "ok"
        if parse_status != "ok":
            self.warning("message_decode_error", "有消息正文解码未完成；记录已保留 parse_status/parse_error，原始恢复信息仍在来源 JSONL。", source, container)
        self.insert("records", {"record_id": identifier, "container_id": container, "source_id": sid,
                    "sender_id": identity, "sort_seq": _text(row["sort_seq"]) if row.get("sort_seq") is not None else None,
                    "base_type": _chat_base_type(row) if self.domain == "chat" else _integer(row.get("base_type")), "title": title, "content": body,
                    "summary": summary, "kind": kind, "parse_status": parse_status,
                    "parse_error": _text(row.get("parse_error")) or None, **when,
                    "source_path": self.relative(source), "view_path": self.relative(view)})
        return identifier

    def interaction(self, row, record_id, kind, source, view=None):
        body = _text(row.get("content"))
        when = _time(row.get("create_time") or row.get("time") or row.get("create_time_str"))
        sid = _source_id(row.get("id"))
        identifier = self.row_id("interaction", record_id, sid, [kind, row.get("username"), row.get("nickname"), body, when["source_time"]])
        actor = self.identity(row.get("username") or row.get("sender_username"), row.get("nickname") or row.get("sender"),
                              source_path=source, context=identifier + ":actor")
        reply = self.identity(row.get("to_username"), row.get("to_nickname"), source_path=source, context=identifier + ":reply")
        self.insert("interactions", {"interaction_id": identifier, "record_id": record_id, "kind": kind,
                    "actor_id": actor, "reply_to_id": reply, "source_id": sid, "content": body, **when,
                    "source_path": self.relative(source), "view_path": self.relative(view)})

    def media(self, row, source, *, base=None, record_id=None, container=None, ordinal=0, kind=None, view=None):
        local = self.link(row.get("path") or row.get("asset") or row.get("local_path"), base)
        sid = _source_id(row.get("id") or row.get("md5"))
        raw_name = _text(row.get("file_name") or row.get("filename") or (PurePosixPath(local).name if local else ""))
        filename = PureWindowsPath(raw_name).name
        kind = _text(kind or row.get("kind") or row.get("type")) or "unknown"
        identifier = self.row_id("media", record_id or container, sid, [filename, kind, local, ordinal])
        content_hash = _text(row.get("md5") or row.get("sha256"))
        if not re.fullmatch(r"[0-9a-fA-F]{32}|[0-9a-fA-F]{64}", content_hash):
            content_hash = None
        self.insert("media", {"media_id": identifier, "record_id": record_id, "container_id": container,
                    "source_id": sid, "ordinal": ordinal, "kind": kind, "status": _text(row.get("status")) or "unknown",
                    "filename": filename, "mime_type": _text(row.get("mime_type")) or None,
                    "bytes": _integer(row.get("file_size", row.get("size")), nonnegative=True), "local_path": local,
                    "content_hash": content_hash, "width": _integer(row.get("width"), nonnegative=True),
                    "height": _integer(row.get("height"), nonnegative=True), "reason": _text(row.get("reason") or row.get("note")),
                    **_time(row.get("modify_time") or row.get("time")), "source_path": self.relative(source),
                    "view_path": self.relative(view)})

    def finalize(self):
        # Build the container/time index before per-container aggregation.
        for table, indexes in INDEXES.items():
            for ordinal, columns in enumerate(indexes):
                self.connection.execute(f'CREATE INDEX "idx_{table}_{ordinal}" ON "{table}" ({",".join(columns)})')
        for row in self.connection.execute("SELECT container_id,declared_count,coverage FROM conversations").fetchall():
            _check(self.cancel)
            count, first, last, failed = self.connection.execute(
                "SELECT count(*),min(timestamp_epoch),max(timestamp_epoch),sum(parse_status<>'ok') FROM records WHERE container_id=?", (row[0],)).fetchone()
            coverage = row[2]
            if coverage == "complete" and row[1] is not None and count != row[1]:
                coverage = "partial"
                self.warning("count_mismatch", "来源声明数量与可读取的结构化记录数量不一致。", container=row[0])
            if coverage == "complete" and failed:
                coverage = "partial"
            self.connection.execute("UPDATE conversations SET record_count=?,first_timestamp_epoch=?,last_timestamp_epoch=?,coverage=? WHERE container_id=?",
                                    (count, first, last, coverage, row[0]))
        if self.connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise AnalysisError("invalid_relations", "结构化数据的关联校验未通过，原数据集已保留。")
        self.connection.commit()


def _objects(value, key):
    rows = value.get(key) or []
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise AnalysisError("invalid_source", "来源清单中的记录列表格式无效。")
    return rows


def _chat(writer):
    source = _path(writer.root, "聊天/manifest.json", required=True)
    manifest = _load(source)
    for entry in _objects(manifest, "conversations"):
        _check(writer.cancel)
        folder = _path(writer.root, entry.get("dir"), base=source.parent, candidate_only=True)
        if folder is None:
            raise AnalysisError("invalid_source_path", "会话清单缺少来源目录。")
        peer = _source_id(entry.get("username")) or entry.get("dir")
        title = _text(entry.get("display_name") or entry.get("username"))
        view = _path(writer.root, entry.get("page") or entry.get("dir", "") + "/index.html", base=source.parent)
        if view is None:
            for name in ("messages.md", "messages.json", "messages.jsonl"):
                view = _path(writer.root, name, base=folder)
                if view:
                    break
        identity = writer.identity(entry.get("username"), title, kind="group" if entry.get("is_group") else "user", source_path=source)
        container = writer.container(peer, title, kind="group" if entry.get("is_group") else "direct",
                                     source_path=source, view_path=view, declared=entry.get("message_count"), identity=identity)
        writer.declared_records += _integer(entry.get("message_count"), nonnegative=True) or 0
        raw_source = _path(writer.root, "messages.jsonl", base=folder)
        json_source = _path(writer.root, "messages.json", base=folder) if raw_source is None else None
        if raw_source is None and json_source is None:
            writer.connection.execute("UPDATE conversations SET coverage='missing_source' WHERE container_id=?", (container,))
            writer.warning("missing_message_source", "保留的会话没有原始消息 JSONL/JSON；保留会话统计，不从 HTML 或 Markdown 推测正文。", source, container)
            continue

        def rows():
            if raw_source:
                with raw_source.open("r", encoding="utf-8-sig") as stream:
                    for line in stream:
                        _check(writer.cancel)
                        if not line.strip():
                            continue
                        try:
                            item = json.loads(line)
                        except (ValueError, UnicodeError):
                            raise AnalysisError("invalid_message_source", "原始消息 JSONL 含无效记录。") from None
                        if not isinstance(item, dict):
                            raise AnalysisError("invalid_message_source", "原始消息 JSONL 的每行必须是对象。")
                        yield item
            else:
                yield from _objects(_load(json_source), "messages")

        for item in rows():
            writer.record(item, container, raw_source or json_source, view,
                          source_id=item.get("server_id") or item.get("id"), sender=item.get("sender_username"),
                          sender_name=item.get("sender"))


def _moments_album(writer, source, label, fallback_id):
    manifest = _load(source)
    folder = source.parent
    view = _path(writer.root, "index.html", base=folder)
    sources = [(source, manifest, view)]
    if manifest.get("extra_archive_path"):
        declared = _path(writer.root, manifest["extra_archive_path"], base=folder, required=True, candidate_only=True)
        extra = _path(writer.root, "manifest.json", base=declared.parent)
        if extra:
            sources.append((extra, _load(extra), _path(writer.root, declared.name, base=declared.parent)))
        else:
            writer.warning("missing_extra_source", "相册声明了补充记录，但补充清单缺失。", source)
    peer = manifest.get("profile_username") or fallback_id
    title = _text(label or manifest.get("title") or peer)
    identity = writer.identity(peer, title, source_path=source)
    declared_count = sum(len(_objects(value, "posts")) for _, value, _ in sources)
    container = writer.container(peer, title, kind="album", source_path=source, view_path=view,
                                 declared=declared_count, identity=identity)
    writer.declared_records += declared_count
    avatars = manifest.get("avatars") or {}
    if isinstance(avatars, dict):
        for username, entry in avatars.items():
            if isinstance(entry, dict):
                writer.identity(username, source_path=source, avatar=entry.get("path"), base=folder)
    for post_source, value, post_view in sources:
        for post in _objects(value, "posts"):
            _check(writer.cancel)
            record = writer.record(post, container, post_source, post_view,
                source_id=post.get("id") or post.get("tid"), content=post.get("text", ""),
                title=post.get("link_title", ""), sender=post.get("username") or peer,
                sender_name=post.get("author") or title, time=post.get("timestamp") or post.get("datetime"),
                kind=_text(post.get("kind")) or "moment")
            for field, kind in (("comments", "comment"), ("likes", "like")):
                rows = post.get(field) or []
                if not isinstance(rows, list):
                    raise AnalysisError("invalid_source", "朋友圈互动列表格式无效。")
                for row in rows:
                    if isinstance(row, str):
                        row = {"nickname": row}
                    if not isinstance(row, dict):
                        raise AnalysisError("invalid_source", "朋友圈互动记录格式无效。")
                    writer.interaction(row, record, kind, post_source, post_view)
            for ordinal, media in enumerate(_objects(post, "media")):
                writer.media(media, post_source, base=post_source.parent, record_id=record, container=container,
                             ordinal=ordinal, view=post_view)


def _moments(writer):
    index = _path(writer.root, "albums.json")
    if index is None:
        source = _path(writer.root, "manifest.json", required=True)
        _moments_album(writer, source, "", "legacy-album")
        return
    albums = _load(index).get("albums")
    if not isinstance(albums, dict):
        raise AnalysisError("invalid_source", "相册索引格式无效。")
    for key, value in albums.items():
        _check(writer.cancel)
        if not isinstance(value, dict):
            raise AnalysisError("invalid_source", "相册索引条目格式无效。")
        declared = _path(writer.root, value.get("path"), required=True)
        source = _path(writer.root, "manifest.json", base=declared.parent, required=True)
        _moments_album(writer, source, value.get("title"), key)


def _contacts_data(writer, value, source, *, demo=False):
    avatar_base = writer.root / "assets"
    for field, kind in (("contacts", "user"), ("officials", "official")):
        for ordinal, entry in enumerate(_objects(value, field)):
            writer.identity(entry.get("username") or entry.get("id"), entry.get("display_name") or entry.get("title") or entry.get("nickname"),
                            kind=kind, source_path=source, avatar=entry.get("avatar"), base=avatar_base,
                            remark=entry.get("remark"), nickname=entry.get("nickname"), alias=entry.get("alias"),
                            context=field + ":" + str(ordinal))
    for ordinal, group in enumerate(_objects(value, "groups")):
        username = group.get("username") or group.get("id")
        group_id = writer.identity(username, group.get("name") or group.get("title"), kind="group", source_path=source,
                                   context="group:" + str(ordinal))
        if group_id is None:
            raise AnalysisError("invalid_source", "群目录条目缺少身份或名称。")
        for member_ordinal, member in enumerate(_objects(group, "members")):
            member_id = writer.identity(member.get("username") or member.get("id"), member.get("display_name") or member.get("nickname"),
                source_path=source, avatar=member.get("avatar"), base=avatar_base, remark=member.get("remark"),
                nickname=member.get("nickname"), alias=member.get("alias"), context=group_id + ":" + str(member_ordinal))
            if member_id is None:
                raise AnalysisError("invalid_source", "群成员条目缺少身份或名称。")
            writer.insert("group_members", {"membership_id": _stable("membership", group_id, member_id, member_ordinal),
                "group_id": group_id, "member_id": member_id, "ordinal": member_ordinal,
                "role": "owner" if member.get("username") and member.get("username") == group.get("owner") else "member",
                "source_path": writer.relative(source)})
    for ordinal, entry in enumerate(_objects(value, "labels")):
        writer.insert("labels", {"label_id": _stable("label", writer.account_id, writer.domain, _source_id(entry.get("id")), entry.get("name"), ordinal),
            "identity_id": None, "label": _text(entry.get("name")), "ordinal": ordinal, "source_path": writer.relative(source)})
    if value.get("labels"):
        writer.warning("unassigned_contact_labels", "清单仅提供联系人标签名称；未声明标签与个人的关联，不推测标签归属。", source)


def _contacts(writer):
    source = _path(writer.root, "联系人/manifest.json") or _path(writer.root, "contacts.json", required=True)
    _contacts_data(writer, _load(source), source)


def _favorites(writer):
    source = _path(writer.root, "收藏/manifest.json", required=True)
    rows = _objects(_load(source), "items")
    view = _path(writer.root, "index.html", base=source.parent) or _path(writer.root, "favorites.json", base=source.parent)
    container = writer.container("favorites", "收藏", kind="collection", source_path=source, view_path=view, declared=len(rows))
    writer.declared_records += len(rows)
    for entry in rows:
        record = writer.record(entry, container, source, view, source_id=entry.get("server_id") or entry.get("local_id"),
            content=entry.get("desc", ""), sender=entry.get("source_chat"), sender_name=entry.get("source_chat"),
            time=entry.get("update_time"), kind=entry.get("type_label") or entry.get("kind") or _text(entry.get("type")))
        tags = entry.get("tags") or []
        if not isinstance(tags, list):
            raise AnalysisError("invalid_source", "收藏标签列表格式无效。")
        for ordinal, tag in enumerate(tags):
            writer.insert("favorite_tags", {"tag_id": _stable("tag", record, _text(tag), ordinal), "record_id": record,
                                           "tag": _text(tag), "ordinal": ordinal})
        if entry.get("filename") or entry.get("size"):
            writer.media(entry, source, base=source.parent, record_id=record, container=container,
                         kind=entry.get("type_label") or "file", view=view)


def _media(writer):
    source = _path(writer.root, "媒体库/manifest.json", required=True)
    values = _load(source).get("items")
    if not isinstance(values, dict):
        raise AnalysisError("invalid_source", "媒体清单格式无效。")
    view = _path(writer.root, "index.html", base=source.parent)
    for kind in ("images", "videos", "files"):
        for ordinal, row in enumerate(_objects(values, kind)):
            writer.media(row, source, base=source.parent, ordinal=ordinal, kind=kind, view=view)


def _demo(writer):
    source = _path(writer.root, "demo-data.json", required=True)
    value = _load(source)
    if value.get("demo") is not True or value.get("domain") != writer.domain:
        raise AnalysisError("invalid_demo_source", "演示来源缺少明确的演示标记或数据域不符。")
    rows = _objects(value, "records")
    items = _objects(value, "items")
    view = _path(writer.root, "index.html")
    if writer.domain == "contacts":
        contacts = value if "contacts" in value else {"contacts": items, "groups": value.get("groups", []),
                                                     "officials": value.get("officials", []), "labels": value.get("labels", [])}
        _contacts_data(writer, contacts, source, demo=True)
        return
    if writer.domain == "media":
        for ordinal, row in enumerate(_objects(value, "media") if "media" in value else rows):
            writer.media(row, source, base=writer.root, ordinal=ordinal, kind=row.get("kind"), view=view)
        return
    containers = {}
    counts = defaultdict(int)
    for row in rows:
        counts[_text(row.get("container_id") or "demo")] += 1
    for item in items:
        key = _text(item.get("id"))
        if key in containers:
            continue
        identity = writer.identity(key, item.get("title"), source_path=source)
        containers[key] = writer.container(key, item.get("title"), kind=item.get("kind") or "demo", source_path=source,
                                            view_path=view, declared=counts[key], identity=identity)
    records = {}
    for row in rows:
        key = _text(row.get("container_id") or "demo")
        if key not in containers:
            containers[key] = writer.container(key, "演示 · " + key, kind="demo", source_path=source,
                                                view_path=view, declared=counts[key])
        record = writer.record(row, containers[key], source, view, source_id=row.get("id") or row.get("server_id"),
                               sender=row.get("sender_username"), sender_name=row.get("sender"))
        records[_text(row.get("id"))] = record
        for ordinal, tag in enumerate(row.get("tags") or []):
            if writer.domain == "favorites":
                writer.insert("favorite_tags", {"tag_id": _stable("tag", record, _text(tag), ordinal),
                    "record_id": record, "tag": _text(tag), "ordinal": ordinal})
    for row in _objects(value, "interactions"):
        key = _text(row.get("record_id") or row.get("post_id"))
        if key not in records:
            raise AnalysisError("invalid_demo_source", "演示互动引用了未声明的记录。")
        writer.interaction(row, records[key], row.get("kind") or "comment", source, view)
    writer.declared_records += len(rows)
    if not rows and items:
        writer.warning("demo_source_without_records", "演示清单仅声明了列表项目，没有提供原始记录；不按界面计数编造消息。", source)


def _root_path(product_root):
    root = Path(os.path.abspath(product_root))
    if not root.is_dir() or root.resolve() != root:
        raise AnalysisError("unsafe_product_root", "归档根目录不存在，或通过符号链接指向其他位置。")
    return root


def _artifact_names():
    return {"archive.sqlite", "schema.json", *(f"{kind}/{table}.{kind}" for kind in ("csv", "jsonl") for table in TABLES)}


def _owned_metadata(root, data, *, account_id=None, domain=None, demo=None):
    if not data.is_dir() or data.resolve() != data or not data.is_relative_to(root):
        raise AnalysisError("unowned_dataset", "已有 data 目录的归属无法确认，未覆盖任何文件。")
    metadata_path = data / "dataset.json"
    if not metadata_path.is_file() or metadata_path.resolve() != metadata_path:
        raise AnalysisError("unowned_dataset", "已有 data 目录没有有效的数据集归属标记，未覆盖任何文件。")
    value = _load(metadata_path)
    if (value.get("kind") != DATASET_KIND or type(value.get("schema_version")) is not int
            or value["schema_version"] != SCHEMA_VERSION or not isinstance(value.get("account_id"), str)
            or not value["account_id"] or value.get("domain") not in (*DOMAINS, "full")
            or not isinstance(value.get("demo"), bool)
            or account_id is not None and value["account_id"] != account_id
            or domain is not None and value["domain"] != domain
            or demo is not None and value["demo"] is not demo):
        raise AnalysisError("dataset_owner_mismatch", "数据集版本、账号、数据域或演示标记不符，未覆盖任何文件。")
    # The data directory is wholly owned only when it contains fixed artifacts.
    expected = _artifact_names() | {"dataset.json"}
    for child in data.iterdir():
        if child.resolve() != child:
            raise AnalysisError("unsafe_dataset_path", "数据集目录含符号链接，未读取或覆盖其内容。")
        if child.name in {"csv", "jsonl"} and child.is_dir():
            for item in child.iterdir():
                if (not item.is_file() or item.resolve() != item
                        or item.relative_to(data).as_posix() not in expected):
                    raise AnalysisError("unowned_dataset", "data 目录含未登记文件，未覆盖任何文件。")
        elif not child.is_file() or child.name not in expected:
            raise AnalysisError("unowned_dataset", "data 目录含未登记文件，未覆盖任何文件。")
    return value


def _readonly_database(path, cancel=None):
    connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only=ON")
    connection.execute("PRAGMA trusted_schema=OFF")
    connection.execute("PRAGMA foreign_keys=ON")
    if cancel is not None:
        connection.set_progress_handler(lambda: int(cancel.is_set()), 1000)
    return connection


def _verify_database(root, path, metadata, cancel):
    connection = _readonly_database(path, cancel)
    @lru_cache(maxsize=1024)
    def verify_path(value):
        return _path(root, value, required=True)
    try:
        if connection.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
            raise AnalysisError("invalid_dataset_schema", "数据集数据库版本不符。")
        objects = connection.execute("SELECT name,type,sql FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%'").fetchall()
        tables = {row[0] for row in objects if row[1] == "table" and row[2].upper().startswith("CREATE TABLE ")}
        if tables != set(TABLES) or any(row[1] not in {"table", "index"} for row in objects):
            raise AnalysisError("invalid_dataset_schema", "数据集数据库含未登记的表、视图或触发器。")
        allowed_domains = set(DOMAINS) if metadata["domain"] == "full" else {metadata["domain"]}
        counts = {}
        for table, columns in TABLES.items():
            _check(cancel)
            actual = connection.execute(f'PRAGMA table_info("{table}")').fetchall()
            if [(r[1], r[2], not bool(r[3]), bool(r[5])) for r in actual] != [
                    (col, kind, nullable, index == 0) for index, (col, kind, nullable) in enumerate(columns)]:
                raise AnalysisError("invalid_dataset_schema", "数据集表字段或类型与固定数据契约不符。")
            foreign = connection.execute(f'PRAGMA foreign_key_list("{table}")').fetchall()
            if {r[3]: (r[2], r[4]) for r in foreign} != FOREIGN_KEYS.get(table, {}):
                raise AnalysisError("invalid_dataset_schema", "数据集外键定义与固定数据契约不符。")
            indexes = connection.execute(f'PRAGMA index_list("{table}")').fetchall()
            actual_indexes = {r[1]: tuple(item[2] for item in connection.execute(f'PRAGMA index_info("{r[1]}")'))
                              for r in indexes if not r[1].startswith("sqlite_") and re.fullmatch(r"idx_[a-z_]+_\d+", r[1])}
            expected_indexes = {f"idx_{table}_{ordinal}": cols for ordinal, cols in enumerate(INDEXES.get(table, ()))}
            if actual_indexes != expected_indexes:
                raise AnalysisError("invalid_dataset_schema", "数据集查询索引与固定数据契约不符。")
            count = 0
            for row in connection.execute(f'SELECT * FROM "{table}"'):
                _check(cancel)
                if row["account_id"] != metadata["account_id"] or row["domain"] not in allowed_domains:
                    raise AnalysisError("dataset_owner_mismatch", "数据集含其他账号或数据域的记录。")
                for col, kind, nullable in columns:
                    value = row[col]
                    if value is None:
                        if not nullable:
                            raise AnalysisError("invalid_dataset_value", "数据集缺少必需的字段值。")
                        continue
                    if kind == "TEXT" and not isinstance(value, str) or kind == "INTEGER" and type(value) is not int:
                        raise AnalysisError("invalid_dataset_value", "数据集字段值的存储类型不符。")
                    if col in PATH_COLUMNS:
                        verify_path(value)
                count += 1
            counts[table] = count
        if counts != metadata.get("counts"):
            raise AnalysisError("dataset_count_mismatch", "数据集元数据与实际表行数不符。")
        if connection.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise AnalysisError("invalid_dataset_database", "数据集数据库完整性校验未通过。")
        if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise AnalysisError("invalid_relations", "数据集含无法关联的记录。")
        for table, keys in FOREIGN_KEYS.items():
            for col, (target, key) in keys.items():
                if connection.execute(
                    f'SELECT 1 FROM "{table}" a JOIN "{target}" b ON a."{col}"=b."{key}" '
                    'WHERE a.account_id<>b.account_id OR a.domain<>b.domain LIMIT 1'
                ).fetchone() is not None:
                    raise AnalysisError("invalid_relations", "数据集关联跨越了账号或数据域边界。")
    finally:
        connection.close()


def _inspect_bundle(root, data, *, account_id=None, domain=None, demo=None, cancel=None):
    _check(cancel)
    metadata = _owned_metadata(root, data, account_id=account_id, domain=domain, demo=demo)
    expected_checksums = {"data/" + name for name in _artifact_names()}
    checksums = metadata.get("checksums")
    if (metadata.get("database") != "data/archive.sqlite" or metadata.get("schema") != "data/schema.json"
            or metadata.get("data_path") != "data" or metadata.get("timezone") != "+08:00"
            or not isinstance(checksums, dict) or set(checksums) != expected_checksums):
        raise AnalysisError("invalid_dataset_metadata", "数据集元数据的路径或摘要清单不符。")
    for kind in ("csv", "jsonl"):
        if metadata.get(kind) != {table: f"data/{kind}/{table}.{kind}" for table in TABLES}:
            raise AnalysisError("invalid_dataset_metadata", "数据集下载文件清单不符。")
    for relative, digest in checksums.items():
        _check(cancel)
        path = data.joinpath(*PurePosixPath(relative).parts[1:])
        if (not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None
                or not path.is_file() or path.resolve() != path or _hash(path, cancel) != digest):
            raise AnalysisError("dataset_checksum_mismatch", "数据集文件缺失或摘要不符；请从原归档重新生成。")
    if _load(data / "schema.json") not in (_schema(), _schema(legacy_chat=True)):
        raise AnalysisError("invalid_dataset_schema", "数据集字段说明与固定数据契约不符。")
    warnings = metadata.get("source_warnings")
    if not isinstance(warnings, list):
        raise AnalysisError("invalid_dataset_metadata", "数据集的来源覆盖说明格式无效。")
    for warning in warnings:
        if (not isinstance(warning, dict) or not isinstance(warning.get("code"), str)
                or not isinstance(warning.get("message"), str)):
            raise AnalysisError("invalid_dataset_metadata", "数据集的来源覆盖说明格式无效。")
        if warning.get("source_path") is not None:
            _path(root, warning["source_path"], required=True)
    _verify_database(root, data / "archive.sqlite", metadata, cancel)
    _check(cancel)
    return metadata


def check_dataset(product_root, *, account_id=None, domain=None, demo=None, cancel=None):
    """Read-only validation of the ownership, hashes, schema, paths and relations."""
    try:
        root = _root_path(product_root)
        return _inspect_bundle(root, root / "data", account_id=account_id, domain=domain, demo=demo, cancel=cancel)
    except (sqlite3.Error, OSError, UnicodeError) as exc:
        _check(cancel)
        raise AnalysisError("dataset_check_failed", "无法完整读取并校验数据集；没有修改已有文件。") from exc


def _full(writer):
    candidates = defaultdict(list)
    for name, (domain, fmt) in PRODUCTS.items():
        if domain not in AGGREGATE_DOMAINS:
            continue
        _check(writer.cancel)
        candidate = writer.root / name
        if not candidate.exists() and not candidate.is_symlink():
            continue
        try:
            product = _path(writer.root, name, directory=True, required=True)
            marker_path = _path(writer.root, ".desktop-product.json", base=product, required=True)
            marker = _load(marker_path)
            if (marker.get("account_id") != writer.account_id or marker.get("domain") != domain
                    or marker.get("format") != fmt or marker.get("demo") is not writer.demo):
                raise AnalysisError("dataset_owner_mismatch", "产品归属或格式不符。")
            timestamp = _time(marker.get("time"))["timestamp_epoch"] or 0
            candidates[domain].append((fmt != "html", -timestamp, name, product, marker))
        except (AnalysisError, OSError, UnicodeError):
            writer.warning("skipped_product", f"{name}的产品归属或来源标记无效，未纳入账号汇总。")
    for domain in AGGREGATE_DOMAINS:
        selected = None
        for _, _, name, product, marker in sorted(candidates[domain], key=lambda entry: entry[:3]):
            _check(writer.cancel)
            try:
                metadata = check_dataset(product, account_id=writer.account_id, domain=domain,
                                         demo=writer.demo, cancel=writer.cancel)
            except AnalysisError:
                writer.warning("skipped_dataset", f"{name}的结构化数据缺失或校验未通过，未纳入账号汇总。")
                continue
            selected = (name, product, marker, metadata)
            break
        if selected is None:
            title = next(name for name, value in PRODUCTS.items() if value == (domain, "html"))
            writer.warning("domain_not_archived", f"{title}没有可校验的已保存数据集；账号汇总不代表该域的全部历史。")
            continue
        name, product, marker, metadata = selected
        legacy_chat = domain == "chat" and _load(product / "data/schema.json") == _schema(legacy_chat=True)
        source = _readonly_database(product / "data" / "archive.sqlite", writer.cancel)
        try:
            for table in TABLES:
                for record in source.execute(f'SELECT * FROM "{table}" ORDER BY "{TABLES[table][0][0]}"'):
                    _check(writer.cancel)
                    row = dict(record)
                    if row["account_id"] != writer.account_id or row["domain"] != domain:
                        raise AnalysisError("dataset_owner_mismatch", "数据集在汇总期间发生变更，原汇总已保留。")
                    for col in PATH_COLUMNS & row.keys():
                        if row[col] is not None:
                            path = _path(product, row[col], required=True)
                            row[col] = (PurePosixPath(name) / path.relative_to(product).as_posix()).as_posix()
                    if table == "records" and legacy_chat:
                        row["content"], row["summary"] = _chat_record_text(row, row["content"])
                    writer.insert(table, row)
        finally:
            source.close()
        # Verify the source again after copying to reject changes during the read.
        if _hash(product / "data" / "archive.sqlite", writer.cancel) != metadata["checksums"]["data/archive.sqlite"]:
            raise AnalysisError("dataset_changed", "来源数据集在汇总期间发生变更，原汇总已保留。")
        for warning in metadata["source_warnings"]:
            copied = {key: value for key, value in warning.items() if key in {"code", "message", "container_id"}}
            if warning.get("source_path"):
                copied["source_path"] = name + "/" + warning["source_path"].replace("\\", "/")
            if copied not in writer.warnings:
                writer.warnings.append(copied)
        writer.products.append({"name": name, "domain": domain, "format": marker["format"],
                                "time": _text(marker.get("time")), "dataset": name + "/data/dataset.json"})
    if not writer.products:
        raise AnalysisError("no_valid_datasets", "账号下没有可汇总的有效数据集，请先生成至少一个数据域的结构化归档。")
    writer.declared_records = writer.connection.execute("SELECT coalesce(sum(declared_count),0) FROM conversations").fetchone()[0]


def _csv_cell(value, column, kind):
    if value is None:
        return ""
    if kind != "TEXT":
        return value
    # Quotes alone do not prevent Excel from evaluating a CSV cell as a formula.
    dangerous = re.match(r"^[\x00-\x20\ufeff]*[=+\-@]", value) or value.startswith(("\t", "\r", "\n"))
    numeric_id = (column.endswith("_id") or column == "sort_seq") and re.fullmatch(r"\d+", value)
    long_number = re.fullmatch(r"\d{16,}", value)
    return "'" + value if dangerous or numeric_id or long_number else value


def _write_tabular(writer):
    for kind in ("csv", "jsonl"):
        (writer.stage / kind).mkdir()
    counts = {}
    for table, columns in TABLES.items():
        _check(writer.cancel)
        count = 0
        with (writer.stage / "csv" / (table + ".csv")).open("w", encoding="utf-8-sig", newline="") as csv_stream, \
             (writer.stage / "jsonl" / (table + ".jsonl")).open("w", encoding="utf-8", newline="\n") as jsonl_stream:
            output = csv.writer(csv_stream, lineterminator="\r\n")
            output.writerow([column[0] for column in columns])
            for row in writer.connection.execute(f'SELECT * FROM "{table}" ORDER BY "{columns[0][0]}"'):
                _check(writer.cancel)
                output.writerow([_csv_cell(row[col], col, kind) for col, kind, _ in columns])
                jsonl_stream.write(json.dumps(dict(row), ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n")
                count += 1
        counts[table] = count
    return counts


def _metadata(writer, counts):
    unknown = {table: writer.connection.execute(f'SELECT count(*) FROM "{table}" WHERE timestamp_epoch IS NULL').fetchone()[0]
               for table in ("records", "interactions", "media")}
    decode_errors = writer.connection.execute("SELECT count(*) FROM records WHERE parse_status<>'ok'").fetchone()[0]
    incomplete = dict(writer.connection.execute("SELECT coverage,count(*) FROM conversations GROUP BY coverage"))
    value = {
        "kind": DATASET_KIND, "schema_version": SCHEMA_VERSION, "account_id": writer.account_id,
        "domain": writer.domain, "demo": writer.demo, "database": "data/archive.sqlite", "data_path": "data",
        "schema": "data/schema.json", "counts": counts,
        "text_semantics": {
            "records.content": "聊天为可读分析文本，优先来源 content_text；旧消息由共享解析器派生。其他域保留来源正文。",
            "records.summary": "聊天来源短摘要清理协议 XML；缺少摘要时使用可读正文。其他域保留来源摘要。",
            "chat_raw_source": "原 XML/正文保留在 records.source_path 指向的原消息 content 中；不重复复制原始载荷或恢复字节。",
        },
        "csv": {table: f"data/csv/{table}.csv" for table in TABLES},
        "jsonl": {table: f"data/jsonl/{table}.jsonl" for table in TABLES},
        "source_warnings": writer.warnings,
        "coverage": {
            "basis": "archived_products" if writer.domain == "full" else "archived_product", "scope": "cumulative",
            "note": "统计仅反映累计保存在本机归档、且有可读取来源的内容，不代表账号的完整历史；缺失来源、未知时间和解析失败分别列明。",
            "declared_records": writer.declared_records, "exported_records": counts["records"],
            "unknown_timestamps": sum(unknown.values()), "unknown_timestamps_by_table": unknown,
            "decode_errors": decode_errors, "containers_missing_source": incomplete.get("missing_source", 0),
            "containers_partial": incomplete.get("partial", 0),
        },
        "timezone": "+08:00", "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
    }
    if writer.domain == "full":
        value["covered_domains"] = [domain for domain in AGGREGATE_DOMAINS if any(p["domain"] == domain for p in writer.products)]
        value["products"] = writer.products
        value["coverage"]["note"] += " 账号汇总仅包含朋友圈和聊天记录；每项只选一份有效产品，优先 HTML，其次取标记时间最新的格式；未保存的内容不计入。"
    return value


def _remove_temporary(root, path):
    """Remove only a unique temporary directory created by this invocation."""
    if (path.parent != root or path.resolve() != path or path == root
            or not re.fullmatch(r"\.analysis-(?:prepare|previous)-[0-9a-f]{32}", path.name)):
        raise AnalysisError("unsafe_cleanup", "临时数据目录的安全校验未通过，已保留该目录。")
    if path.exists():
        shutil.rmtree(path)


def _publish_data(root, stage, account_id, domain, demo, cancel):
    destination = root / "data"
    backup = root / (".analysis-previous-" + uuid.uuid4().hex)
    if destination.exists() or destination.is_symlink():
        _owned_metadata(root, destination, account_id=account_id, domain=domain, demo=demo)
    _check(cancel)
    replaced = False
    try:
        if destination.exists():
            destination.rename(backup)
            replaced = True
        stage.rename(destination)
    except BaseException:
        if replaced and backup.exists() and not destination.exists():
            try:
                backup.rename(destination)
            except OSError as exc:
                raise AnalysisError("dataset_restore_required", "替换和恢复均受文件占用或磁盘错误阻止；旧数据完整保留在 .analysis-previous-* 目录。") from exc
        raise
    if replaced:
        try:
            _remove_temporary(root, backup)
        except (OSError, AnalysisError):
            # Publication has succeeded. A retained old copy must not turn it into
            # a reported failed/cancelled build that promises the old current data.
            pass


@contextmanager
def prepare_dataset(product_root, *, account_id, domain, cancel=None, demo=False):
    """Yield a validated ``(metadata, stage)`` while holding the product write lock.

    The caller may prepare a matching page and publish both before leaving this
    context. Only this invocation's unpublished stage is cleaned up on exit;
    moving it into ``data`` transfers responsibility to the caller.
    """
    _check(cancel)
    if not isinstance(account_id, str) or not account_id.strip() or domain not in (*DOMAINS, "full") or type(demo) is not bool:
        raise AnalysisError("invalid_dataset_request", "结构化导出需要明确的账号标识、支持的数据域和演示标记。")
    root = _root_path(product_root)
    marker_path = _path(root, ".desktop-archive.json" if domain == "full" else ".desktop-product.json")
    if marker_path:
        marker = _load(marker_path)
        if (marker.get("account_id") != account_id or marker.get("demo") is not demo
                or domain != "full" and marker.get("domain") != domain):
            raise AnalysisError("dataset_owner_mismatch", "调用者的账号、数据域或演示标记与来源归档不符。")
    destination = root / "data"
    if destination.exists() or destination.is_symlink():
        _owned_metadata(root, destination, account_id=account_id, domain=domain, demo=demo)
    lock = root / ".analysis-write.lock"
    token = uuid.uuid4().hex
    try:
        handle = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise AnalysisError("dataset_busy", "此归档的数据集正在生成，或上次异常中断留下了写入锁。") from None
    stage = root / (".analysis-prepare-" + token)
    writer = None
    prepared = False
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump({"token": token, "pid": os.getpid(), "account_id": account_id, "domain": domain}, stream)
        stage.mkdir()
        writer = _Dataset(root, stage, account_id, domain, cancel, demo)
        if domain == "full":
            _full(writer)
        elif demo:
            _demo(writer)
        else:
            {"chat": _chat, "moments": _moments, "contacts": _contacts, "favorites": _favorites, "media": _media}[domain](writer)
        writer.finalize()
        counts = _write_tabular(writer)
        metadata = _metadata(writer, counts)
        writer.connection.close()
        writer = None
        _write_json(stage / "schema.json", _schema())
        metadata["checksums"] = {"data/" + name: _hash(stage / name, cancel) for name in sorted(_artifact_names())}
        _write_json(stage / "dataset.json", metadata)
        _inspect_bundle(root, stage, account_id=account_id, domain=domain, demo=demo, cancel=cancel)
        _check(cancel)
        prepared = True
        yield metadata, stage
    except (sqlite3.Error, OSError, UnicodeError) as exc:
        if prepared:
            # The context does not own the caller's page preparation or commit.
            raise
        _check(cancel)
        raise AnalysisError("dataset_build_failed", "结构化数据生成或替换失败；已发布数据保留，来源文件没有修改。") from exc
    finally:
        if writer is not None:
            writer.connection.close()
        if stage.exists():
            try:
                _remove_temporary(root, stage)
            except (OSError, AnalysisError):
                pass
        if lock.is_file() and lock.resolve() == lock:
            try:
                if _load(lock).get("token") == token:
                    lock.unlink()
            except (OSError, AnalysisError):
                pass


def build_dataset(product_root, *, account_id, domain, cancel=None, demo=False):
    """Build and publish a complete dataset without changing source files.

    ``full`` selects one validated bundle per active data domain. Call
    ``prepare_dataset`` instead when publishing the data with a matching page.
    """
    with prepare_dataset(product_root, account_id=account_id, domain=domain, cancel=cancel, demo=demo) as (metadata, stage):
        try:
            _publish_data(stage.parent, stage, account_id, domain, demo, cancel)
        except (sqlite3.Error, OSError, UnicodeError) as exc:
            _check(cancel)
            raise AnalysisError("dataset_build_failed", "结构化数据生成或替换失败；已发布数据保留，来源文件没有修改。") from exc
        return metadata


def main(argv=None):
    parser = argparse.ArgumentParser(description="从本机已导出的归档生成或校验 SQLite、CSV、JSONL 数据集，不连接微信。")
    parser.add_argument("product_root", type=Path, help="产品目录或账号归档目录")
    parser.add_argument("--account-id", help="旧归档必须显式指定本地账号标识")
    parser.add_argument("--domain", choices=(*DOMAINS, "full"))
    parser.add_argument("--check", action="store_true", help="只读校验现有数据集")
    args = parser.parse_args(argv)
    try:
        root = _root_path(args.product_root)
        marker_path = _path(root, ".desktop-product.json")
        marker = _load(marker_path) if marker_path else {}
        if not marker:
            marker_path = _path(root, ".desktop-archive.json")
            if marker_path:
                marker = {**_load(marker_path), "domain": "full"}
        account_id = args.account_id or marker.get("account_id")
        domain = args.domain or marker.get("domain")
        if args.account_id and marker.get("account_id") and args.account_id != marker["account_id"]:
            raise AnalysisError("dataset_owner_mismatch", "指定账号与归档标记不符。")
        if args.domain and marker.get("domain") and args.domain != marker["domain"]:
            raise AnalysisError("dataset_owner_mismatch", "指定数据域与归档标记不符。")
        if args.check:
            result = check_dataset(root, account_id=account_id, domain=domain, demo=marker.get("demo"))
        else:
            if not account_id or not domain:
                raise AnalysisError("missing_dataset_identity", "旧归档缺少归属标记；请同时提供 --account-id 和 --domain。")
            result = build_dataset(root, account_id=account_id, domain=domain, demo=marker.get("demo", False))
        print(json.dumps({"ok": True, "checked": args.check, "account_id": result["account_id"], "domain": result["domain"],
                          "counts": result["counts"], "source_warnings": result["source_warnings"]}, ensure_ascii=False))
        return 0
    except AnalysisCancelled:
        print(json.dumps({"ok": False, "code": "cancelled", "message": "结构化导出已取消。"}, ensure_ascii=False), file=sys.stderr)
        return 130
    except AnalysisError as exc:
        print(json.dumps({"ok": False, "code": exc.code, "message": exc.message}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    for output_stream in (sys.stdout, sys.stderr):
        if hasattr(output_stream, "reconfigure"):
            output_stream.reconfigure(encoding="utf-8")
    raise SystemExit(main())


