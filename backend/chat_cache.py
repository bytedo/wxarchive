"""Immutable, connection-bound chat records and bounded desktop queries."""
from __future__ import annotations

import base64
from collections import OrderedDict
from contextlib import ExitStack, closing, contextmanager
import datetime as dt
import hashlib
import heapq
import hmac
import json
from pathlib import Path
import re
import secrets
import sqlite3
import time
import threading

import chat_export
from chat_content import CONTENT_DERIVATION_VERSION
from sns_snapshot import check_cancel


MAX_PAGE_ITEMS = 200
MAX_PAGE_BYTES = 512 * 1024
ENRICHMENT_BUDGET = 12 * 1024
MAX_PREVIEW_CHARS = 192
MAX_FIELD_BYTES = 8192
MAX_QUERY_CHARS = 256
MAX_SEARCH_TOTALS = 128
BUILD_BATCH_ITEMS = 256
BUILD_BATCH_BYTES = 1024 * 1024
DETAIL_INTERVAL_SECONDS = 0.2
TIMEZONE = dt.timezone(dt.timedelta(hours=8))


class _BuildDetail:
    """Message counts describe scanned source rows, including migration copies.

    SQL progress handlers supply heartbeats while COUNT/ORDER BY/index creation
    is running. Python scanning checks the clock once per bounded batch. Display
    names are the only item labels; no message text, usernames or paths escape.
    """
    def __init__(self, callback):
        self.callback = callback
        self.completed = self.items_completed = self.items_total = 0
        self.total = None
        self.current_item = ""
        self.detail = "正在查找聊天会话"
        self.last_emit = None

    def emit(self, *, force=False):
        if self.callback is None:
            return
        now = time.monotonic()
        if not force and self.last_emit is not None and now - self.last_emit < DETAIL_INTERVAL_SECONDS:
            return
        self.last_emit = now
        self.callback({"phase": "reading", "detail": self.detail,
                       "completed": self.completed, "total": self.total, "unit": "messages",
                       "items_completed": self.items_completed, "items_total": self.items_total,
                       "current_item": self.current_item[:120]})

    def handler(self, cancel):
        def heartbeat():
            if cancel is not None and cancel.is_set():
                return 1
            self.emit()
            return int(cancel is not None and cancel.is_set())
        return heartbeat


class CacheError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


def _json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _integer(value, name, minimum, maximum):
    if type(value) is not int or not minimum <= value <= maximum:
        raise CacheError("invalid_params", name + "参数无效。")
    return value


def _text(value, name, maximum, *, empty=False):
    if not isinstance(value, str) or len(value) > maximum or (not value and not empty):
        raise CacheError("invalid_params", name + "参数无效。")
    return value


def _day(value):
    if value is None or value == 0:
        return None
    try:
        return dt.datetime.fromtimestamp(value, TIMEZONE).date().isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _calendar_date(value):
    if value is None:
        return None
    try:
        if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            raise ValueError
        dt.date.fromisoformat(value)
    except ValueError:
        raise CacheError("invalid_params", "请选择有效日期。") from None
    return value


def _calendar_month(value):
    if value is None:
        return None
    try:
        if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}", value):
            raise ValueError
        dt.date.fromisoformat(value + "-01")
    except ValueError:
        raise CacheError("invalid_params", "请选择有效月份。") from None
    return value


def validate_date_range(date_from=None, date_to=None, *, required=False):
    """Inclusive local calendar days; unknown-time messages stay outside a range."""
    date_from, date_to = _calendar_date(date_from), _calendar_date(date_to)
    if required and date_from is None and date_to is None:
        raise CacheError("invalid_params", "请至少选择开始日期或结束日期。")
    if date_from is not None and date_to is not None and date_from > date_to:
        raise CacheError("invalid_params", "开始日期不能晚于结束日期。")
    return date_from, date_to


def _date_filter(date=None, date_from=None, date_to=None):
    date = _calendar_date(date)
    date_from, date_to = validate_date_range(date_from, date_to)
    clauses, parameters = [], []
    for operator, value in (("=", date), (">=", date_from), ("<=", date_to)):
        if value is not None:
            clauses.append(" AND date" + operator + "?")
            parameters.append(value)
    return date, date_from, date_to, "".join(clauses), tuple(parameters)


def _short_text(value, maximum=MAX_FIELD_BYTES):
    raw = value.encode("utf-8")
    return raw[:maximum].decode("utf-8", "ignore") if len(raw) > maximum else value


def _structured_preview(value):
    """Bound nested readable metadata together, retaining full cache data."""
    def bounded(source, text_limit, depth=0, nodes=None):
        if nodes is None:
            nodes = [0]
        nodes[0] += 1
        if depth > 8 or nodes[0] > 128:
            return None
        if isinstance(source, str):
            return _short_text(source, text_limit)
        if isinstance(source, dict):
            return {_short_text(str(key), 128): bounded(item, text_limit, depth + 1, nodes)
                    for key, item in list(source.items())[:32]}
        if isinstance(source, list):
            return [bounded(item, text_limit, depth + 1, nodes) for item in source[:32]]
        return source

    text_limit = MAX_FIELD_BYTES
    while True:
        result = bounded(value, text_limit)
        if len(_json(result).encode("utf-8")) <= MAX_FIELD_BYTES:
            return result
        if text_limit <= 16:
            return {}
        text_limit //= 2


def _public_entry(entry):
    record = entry["record"]
    truncated = []
    preview = {}
    identities = {"server_id", "sort_seq", "local_type", "sender_username"}
    for field, value in record.items():
        if isinstance(value, str):
            if field in identities:
                preview[field] = value
            else:
                preview[field] = _short_text(value)
                if preview[field] != value:
                    truncated.append(field)
        elif field == "content_fields":
            preview[field] = _structured_preview(value)
            if preview[field] != value:
                truncated.append(field)
        else:
            preview[field] = value
    body_field = "content_text" if isinstance(record.get("content_text"), str) else "content"
    return {**entry, "record": preview, "content_truncated": body_field in truncated,
            "truncated_fields": truncated}


def _readable(record):
    if record["parse_status"] != "ok":
        return ""
    return chat_export.message_content_fields(record)["content_text"].casefold()


class ChatCache:
    def __init__(self, path, *, names=None, shard_paths=None):
        self.path = Path(path).resolve()
        self._ensure_lock = threading.Lock()
        self._search_count_lock = threading.Lock()
        self._search_totals = OrderedDict()
        self.metadata = {}
        try:
            with closing(self._connect()) as connection:
                self.metadata = json.loads(connection.execute(
                    "SELECT value FROM metadata WHERE name='cache'").fetchone()[0])
                self._secret = bytes.fromhex(connection.execute(
                    "SELECT value FROM metadata WHERE name='cursor_key'").fetchone()[0])
                self._conversation_columns = frozenset(
                    row[1] for row in connection.execute("PRAGMA table_info(conversations)"))
            self._names = dict(names or {})
            self._shard_paths = list(shard_paths or self.metadata.get("shard_paths", []))
        except (OSError, sqlite3.Error, ValueError, TypeError, IndexError):
            raise CacheError("cache_unavailable", "本次聊天缓存不可用，请重新读取。") from None

    @classmethod
    def build(cls, path, shard_paths, *, account_id, source_generation, revision,
              read_at, names=None, cancel=None, progress=None, detail_progress=None,
              lazy=False):
        """Build a new immutable cache; never replace an existing cache.

        progress(done, total) retains its conversation units. detail_progress
        receives dictionaries with phase/detail/completed/total/unit and
        items_completed/items_total/current_item. Message totals count physical
        source rows (duplicates included); total is None during discovery.
        Lazy builds create only the conversation catalog; each conversation is
        indexed later by ensure_conversation.
        """
        _text(account_id, "账号", 512)
        _integer(source_generation, "连接代次", 0, 2 ** 63 - 1)
        _text(revision, "缓存版本", 256)
        _text(read_at, "读取时间", 128)
        path = Path(path).absolute()
        if path.resolve() != path or not path.parent.is_dir():
            raise CacheError("unsafe_cache", "缓存位置必须位于已准备的本机目录。")
        shard_paths = [Path(snapshot).resolve() for snapshot in shard_paths]
        if not shard_paths:
            raise CacheError("source_missing", "没有可读取的聊天消息分片。")
        check_cancel(cancel)
        detail = _BuildDetail(detail_progress)
        detail.emit(force=True)
        check_cancel(cancel)
        for suffix in ("-journal", "-wal", "-shm"):
            sidecar = path.with_name(path.name + suffix)
            if sidecar.exists() or sidecar.is_symlink():
                raise CacheError("cache_exists", "缓存文件已存在，已保留原文件。")
        try:
            with path.open("xb"):
                pass
        except FileExistsError:
            raise CacheError("cache_exists", "缓存文件已存在，已保留原文件。") from None
        try:
            target = sqlite3.connect(path)
            with closing(target), ExitStack() as sources:
                target.execute("PRAGMA journal_mode=" + ("WAL" if lazy else "DELETE"))
                target.executescript("""
                    PRAGMA temp_store=FILE;
                    -- A bounded 16 MiB write-page cache avoids repeatedly
                    -- loading index leaves for larger message collections.
                    PRAGMA cache_size=-16384;
                    CREATE TABLE metadata(name TEXT PRIMARY KEY, value TEXT NOT NULL);
                    CREATE TABLE conversations(
                        id TEXT PRIMARY KEY, username TEXT UNIQUE NOT NULL, title TEXT NOT NULL,
                        is_group INTEGER NOT NULL, message_count INTEGER NOT NULL DEFAULT 0,
                        first_time INTEGER, last_time INTEGER, catalog_order_time INTEGER,
                        catalog_order_count INTEGER,
                        decode_errors INTEGER NOT NULL DEFAULT 0,
                        prepared INTEGER NOT NULL DEFAULT 0);
                    CREATE TABLE messages(
                        conversation_id TEXT NOT NULL, record_index INTEGER NOT NULL,
                        message_id TEXT NOT NULL, server_id TEXT NOT NULL,
                        sender_username TEXT NOT NULL, date TEXT,
                        record TEXT NOT NULL, search_text TEXT NOT NULL,
                        PRIMARY KEY(conversation_id,record_index), UNIQUE(conversation_id,message_id));
                    CREATE UNIQUE INDEX server_identity ON messages(conversation_id,server_id)
                        WHERE server_id<>'';
                    CREATE INDEX sender_identity ON messages(conversation_id,sender_username);
                    CREATE INDEX message_date ON messages(conversation_id,date,record_index);
                """)
                metadata = {"account_id": account_id, "source_generation": source_generation,
                            "cache_revision": revision, "read_at": read_at,
                            "record_schema_version": chat_export.RECORD_SCHEMA_VERSION,
                            "content_schema_version": 1,
                            "content_derivation_version": CONTENT_DERIVATION_VERSION,
                            "timezone": "UTC+08:00", "read_mode": "lazy" if lazy else "eager"}
                target.executemany("INSERT INTO metadata VALUES(?,?)", (
                    ("cache", _json(metadata)), ("cursor_key", secrets.token_hex(32))))
                connections = []
                source_paths = []
                if cancel is not None or detail_progress is not None:
                    target.set_progress_handler(detail.handler(cancel), 1000)
                source_total = 0
                for snapshot in shard_paths:
                    check_cancel(cancel)
                    connection = sources.enter_context(closing(chat_export._connect(snapshot)))
                    connection.execute("PRAGMA temp_store=FILE")
                    if cancel is not None or detail_progress is not None:
                        connection.set_progress_handler(detail.handler(cancel), 1000)
                    source_name = re.match(r"^message_(\d+)(?:[-.]|$)", snapshot.name)
                    shard_identity = "message_" + source_name.group(1) if source_name else "shard_" + str(len(connections))
                    source_paths.append(str(snapshot))
                    existing_tables = {row[0] for row in connection.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg\\_%' ESCAPE '\\'")}
                    connections.append((connection, shard_identity, existing_tables))
                    mapped_tables = set()
                    for (username,) in connection.execute("SELECT user_name FROM Name2Id"):
                        check_cancel(cancel)
                        if not isinstance(username, str) or not username:
                            continue
                        digest = hashlib.md5(username.encode("utf-8")).hexdigest()
                        table = "Msg_" + digest
                        if table not in existing_tables or table in mapped_tables:
                            continue
                        mapped_tables.add(table)
                        identifier = "chat:" + hashlib.sha256(username.encode("utf-8")).hexdigest()[:24]
                        target.execute("INSERT OR IGNORE INTO conversations(id,username,title,is_group) VALUES(?,?,?,?)",
                                       (identifier, username, chat_export._display_name(names or {}, username),
                                        int(username.endswith("@chatroom"))))
                        detail.current_item = (chat_export._display_name(names, username)
                                               if names and username in names else "未命名会话")[:120]
                        detail.detail = "正在统计消息数量"
                        detail.emit()
                        # COUNT(1) keeps the SQLite VM progress handler active;
                        # COUNT(*) can run a long B-tree count in one opcode,
                        # which cannot deliver cancellation/heartbeat updates.
                        if lazy:
                            # Count each physical table once. A migrated peer
                            # may appear in many shards; recounting every
                            # previously opened shard makes discovery quadratic.
                            count, first_time, last_time = cls._physical_stats(
                                [(connection, shard_identity, existing_tables)], username)
                            target.execute(
                                "UPDATE conversations SET message_count=message_count+?,"
                                "first_time=CASE WHEN first_time IS NULL THEN ? WHEN ? IS NULL THEN first_time ELSE MIN(first_time,?) END,"
                                "last_time=CASE WHEN last_time IS NULL THEN ? WHEN ? IS NULL THEN last_time ELSE MAX(last_time,?) END "
                                "WHERE id=?",
                                (count, first_time, first_time, first_time,
                                 last_time, last_time, last_time, identifier))
                        else:
                            count = connection.execute(f'SELECT COUNT(1) FROM "{table}"').fetchone()[0]
                        source_total += count
                        detail.detail = "正在查找聊天会话"
                    if existing_tables - mapped_tables:
                        raise CacheError("source_incomplete", "部分聊天表缺少会话身份映射，未替换原缓存。")
                total = target.execute("SELECT COUNT(*) FROM conversations").fetchone()[0]
                detail.total, detail.items_total = source_total, total
                detail.current_item = ""
                detail.detail = "正在读取聊天消息"
                detail.emit(force=True)
                if lazy:
                    target.execute("UPDATE conversations SET catalog_order_time=last_time,catalog_order_count=message_count")
                    target.execute("INSERT OR REPLACE INTO metadata VALUES('cache',?)",
                                   (_json({**metadata, "shard_paths": source_paths}),))
                    detail.detail = "聊天会话列表已准备"
                    detail.completed, detail.items_completed = 0, total
                    detail.emit(force=True)
                else:
                    done = 0
                    for identifier, username, title in target.execute("SELECT id,username,title FROM conversations ORDER BY username"):
                        check_cancel(cancel)
                        detail.current_item = title[:120] if names and username in names else "未命名会话"
                        cls._build_conversation(target, connections, identifier, username, names or {}, cancel, detail)
                        done += 1
                        detail.items_completed = done
                        detail.emit()
                        if progress:
                            progress(done, total)
                    target.execute("UPDATE conversations SET prepared=1,catalog_order_time=last_time,catalog_order_count=message_count")
                check_cancel(cancel)
                detail.current_item = ""
                detail.detail = "正在保存聊天缓存"
                detail.emit(force=True)
                check_cancel(cancel)
                target.commit()
                detail.detail = "正在校验缓存"
                detail.emit(force=True)
                if target.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise CacheError("cache_invalid", "聊天缓存校验未通过。")
            check_cancel(cancel)
            detail.detail = "聊天缓存已读取"
            detail.emit(force=True)
            check_cancel(cancel)
            return cls(path, names=names, shard_paths=source_paths if lazy else None)
        except BaseException as error:
            # All connections have closed before removal. Only the exact
            # database and SQLite sidecars belonging to this new build qualify;
            # never follow a link or delete unrelated siblings.
            for candidate in (path, *(path.with_name(path.name + suffix)
                                     for suffix in ("-journal", "-wal", "-shm"))):
                if candidate.parent == path.parent and candidate.resolve() == candidate:
                    if not candidate.exists() or (candidate.is_file() and candidate.lstat().st_nlink == 1):
                        candidate.unlink(missing_ok=True)
            check_cancel(cancel)
            if isinstance(error, sqlite3.Error):
                raise CacheError("source_unreadable", "聊天来源无法完整读取，原缓存已保留。") from None
            raise


    @staticmethod
    def _build_conversation(target, connections, identifier, username, names, cancel, detail):
        table = "Msg_" + hashlib.md5(username.encode("utf-8")).hexdigest()
        heap, cursors = [], []
        detail.detail = "正在整理消息顺序"
        detail.emit()
        for shard_index, (connection, _shard_identity, tables) in enumerate(connections):
            if table not in tables:
                continue
            packed_select = chat_export._packed_info_select(connection, table)
            cursor = connection.execute(
                f'SELECT m.server_id,m.local_type,m.sort_seq,m.create_time,m.message_content,'
                f'm.WCDB_CT_message_content,n.user_name,m.local_id,{packed_select} FROM "{table}" m '
                'LEFT JOIN Name2Id n ON n.rowid=m.real_sender_id '
                'ORDER BY m.sort_seq,COALESCE(m.create_time,0),m.local_id')
            cursors.append(cursor)
            row = cursor.fetchone()
            if row is not None:
                heapq.heappush(heap, (ChatCache._sort_key(row, shard_index), shard_index, row, cursor))
        count = errors = 0
        seen_identities, pending = set(), []
        pending_bytes = 0
        first_time = last_time = None
        try:
            detail.detail = "正在读取聊天消息"
            while heap:
                check_cancel(cancel)
                _sort_key, shard_index, row, cursor = heapq.heappop(heap)
                server_id = str(row[0]) if row[0] else ""
                identity_key = server_id if server_id else (connections[shard_index][1], row[7])
                # Duplicate server/local identities would previously be
                # decoded, JSON encoded and only then discarded by SQLite.
                # Keep exactly the same first-in-sorted-stream winner.
                if identity_key not in seen_identities:
                    seen_identities.add(identity_key)
                    local_identity = ("server:" + server_id if server_id else
                                      f"local:{connections[shard_index][1]}:{row[7]}")
                    source = {"server_id": row[0], "local_type": row[1], "sort_seq": row[2],
                              "create_time": row[3], "raw_content": row[4], "marker": row[5],
                              "sender": row[6] or "", "conversation_username": username,
                              "local_id": row[7], "packed_info_data": row[8], "packed_info_size": row[9],
                              "source_shard": connections[shard_index][1]}
                    record = chat_export._message_record(chat_export._decode_message_row(source), names)
                    message_id = "message:" + hashlib.sha256((username + "\0" + local_identity).encode("utf-8")).hexdigest()
                    encoded, searchable = _json(record), _readable(record)
                    pending.append((identifier, count, message_id, record["server_id"], record["sender_username"],
                                    _day(record["time"]), encoded, searchable))
                    # Conservative UTF-8 bound without encoding both strings
                    # again just for accounting (max four bytes per character).
                    pending_bytes += (len(encoded) + len(searchable)) * 4
                    count += 1
                    errors += int(record["parse_status"] == "error")
                    stamp = record["time"]
                    if stamp is not None:
                        first_time = stamp if first_time is None else min(stamp, first_time)
                        last_time = stamp if last_time is None else max(stamp, last_time)
                detail.completed += 1
                if len(pending) >= BUILD_BATCH_ITEMS or pending_bytes >= BUILD_BATCH_BYTES:
                    target.executemany("INSERT INTO messages VALUES(?,?,?,?,?,?,?,?)", pending)
                    pending.clear()
                    pending_bytes = 0
                if detail.completed % BUILD_BATCH_ITEMS == 0:
                    detail.emit()
                next_row = cursor.fetchone()
                if next_row is not None:
                    heapq.heappush(heap, (ChatCache._sort_key(next_row, shard_index), shard_index, next_row, cursor))
            if pending:
                target.executemany("INSERT INTO messages VALUES(?,?,?,?,?,?,?,?)", pending)
        finally:
            for cursor in cursors:
                cursor.close()
        target.execute("UPDATE conversations SET message_count=?,first_time=?,last_time=?,decode_errors=? WHERE id=?",
                       (count, first_time, last_time, errors, identifier))

    @staticmethod
    def _sort_key(row, shard_index):
        return (row[2] is not None, row[2] or 0, row[3] or 0, shard_index, row[7])

    @staticmethod
    def _physical_stats(connections, username):
        """Physical rows can overcount migrated duplicates until indexing."""
        count = 0
        first_time = last_time = None
        table = "Msg_" + hashlib.md5(username.encode("utf-8")).hexdigest()
        for connection, _shard_identity, existing_tables in connections:
            if table not in existing_tables:
                continue
            row_count, first, last = connection.execute(
                f'SELECT COUNT(1),MIN(COALESCE(m.create_time,0)),MAX(COALESCE(m.create_time,0)) '
                f'FROM "{table}" m').fetchone()
            count += row_count
            if first is not None:
                first_time = first if first_time is None else min(first_time, first)
            if last is not None:
                last_time = last if last_time is None else max(last_time, last)
        return count, first_time or None, last_time or None

    def _conversation_ready(self, connection, conversation_id):
        field = "prepared" if "prepared" in self._conversation_columns else "1"
        row = connection.execute(
            f"SELECT {field} FROM conversations WHERE id=?", (conversation_id,)).fetchone()
        if row is None:
            raise CacheError("conversation_not_found", "此会话不在当前缓存中。")
        return bool(row[0])

    @contextmanager
    def _preparation_guard(self, cancel, detail):
        while True:
            check_cancel(cancel)
            if self._ensure_lock.acquire(timeout=0.05):
                break
            detail.emit()
        try:
            check_cancel(cancel)
            yield
        finally:
            self._ensure_lock.release()

    def ensure_conversation(self, conversation_id, *, cancel=None, detail_progress=None):
        """Index one conversation on demand; repeated calls are safe no-ops."""
        _text(conversation_id, "会话", 256)
        detail = _BuildDetail(detail_progress)
        detail.detail = "正在准备会话记录"
        with self._preparation_guard(cancel, detail):
            with closing(sqlite3.connect(self.path)) as target, ExitStack() as sources:
                target.execute("PRAGMA temp_store=FILE")
                target.execute("PRAGMA cache_size=-16384")
                if cancel is not None or detail_progress is not None:
                    target.set_progress_handler(detail.handler(cancel), 1000)
                connection = target.cursor()
                connection.row_factory = sqlite3.Row
                row = connection.execute("SELECT * FROM conversations WHERE id=?", (conversation_id,)).fetchone()
                if row is None:
                    raise CacheError("conversation_not_found", "此会话不在当前缓存中。")
                if self._conversation_ready(target, conversation_id):
                    return {"prepared": True, "changed": False, **self._binding(conversation_id)}
                if self.metadata.get("read_mode") != "lazy":
                    raise CacheError("cache_unavailable", "此聊天缓存不支持按会话准备。")
                shard_paths = self._shard_paths or self.metadata.get("shard_paths")
                if not isinstance(shard_paths, list) or not shard_paths:
                    raise CacheError("source_missing", "没有可读取的聊天消息分片。")
                connections = []
                try:
                    for index, snapshot in enumerate(shard_paths):
                        check_cancel(cancel)
                        path = Path(snapshot).resolve()
                        if path != Path(snapshot).absolute() or not path.is_file():
                            raise CacheError("source_missing", "没有可读取的聊天消息分片。")
                        source_connection = sources.enter_context(closing(chat_export._connect(path)))
                        source_connection.execute("PRAGMA temp_store=FILE")
                        if cancel is not None or detail_progress is not None:
                            source_connection.set_progress_handler(detail.handler(cancel), 1000)
                        source_name = re.match(r"^message_(\d+)(?:[-.]|$)", path.name)
                        shard_identity = "message_" + source_name.group(1) if source_name else "shard_" + str(index)
                        existing_tables = {item[0] for item in source_connection.execute(
                            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg\\_%' ESCAPE '\\'")}
                        connections.append((source_connection, shard_identity, existing_tables))
                    detail.current_item = row["title"][:120] if row["username"] in self._names else "未命名会话"
                    detail.detail = "正在统计消息数量"
                    detail.emit(force=True)
                    check_cancel(cancel)
                    detail.total, detail.items_total = self._physical_stats(connections, row["username"])[0], 1
                    detail.detail = "正在准备会话记录"
                    detail.emit(force=True)
                    check_cancel(cancel)
                    target.execute("BEGIN IMMEDIATE")
                    self._build_conversation(target, connections, conversation_id, row["username"],
                                             self._names or {}, cancel, detail)
                    target.execute("UPDATE conversations SET prepared=1 WHERE id=?", (conversation_id,))
                    detail.detail = "正在保存会话记录"
                    detail.items_completed = 1
                    detail.emit(force=True)
                    check_cancel(cancel)
                    target.commit()
                    self._invalidate_search_counts(conversation_id)
                except BaseException as error:
                    target.set_progress_handler(None, 0)
                    target.rollback()
                    check_cancel(cancel)
                    if isinstance(error, sqlite3.Error):
                        raise CacheError("source_unreadable", "聊天来源无法完整读取，会话索引未变更。") from None
                    raise
            return {"prepared": True, "changed": True, **self._binding(conversation_id)}

    def _require_prepared(self, connection, conversation):
        if not bool(conversation["prepared"] if "prepared" in conversation.keys() else
                    self._conversation_ready(connection, conversation["id"])):
            raise CacheError("conversation_not_ready", "此会话索引尚未准备完成，请先准备会话记录。")

    def _connect(self):
        # Until metadata is read, WAL may contain the catalog itself. Opening
        # an unknown cache as immutable would ignore those committed frames.
        if self.metadata.get("read_mode") == "eager":
            connection = sqlite3.connect(self.path.as_uri() + "?mode=ro&immutable=1", uri=True)
        else:
            connection = sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)
        connection.row_factory = sqlite3.Row
        connection.execute("BEGIN")
        return connection

    def _binding(self, conversation_id=None):
        result = {key: self.metadata[key] for key in ("account_id", "source_generation", "cache_revision")}
        if conversation_id is not None:
            result["conversation_id"] = conversation_id
        return result

    def summary(self):
        with closing(self._connect()) as connection:
            prepared_column = "prepared" if "prepared" in self._conversation_columns else "1"
            row = connection.execute(
                f"SELECT COUNT(*),COALESCE(SUM(message_count),0),"
                f"COALESCE(SUM(decode_errors),0),SUM({prepared_column}) FROM conversations").fetchone()
            prepared = row[3] or 0
            if prepared:
                people = connection.execute("SELECT COUNT(DISTINCT sender_username) FROM messages WHERE sender_username<>''").fetchone()[0]
            else:
                people = 0
        result = {**self._binding(), "read_at": self.metadata["read_at"],
                  "conversations": row[0], "messages": row[1], "decode_errors": row[2],
                  "participants": people, "prepared": prepared == row[0]}
        if self.metadata.get("read_mode") == "lazy":
            result["indexed_conversations"] = prepared
            result["counts_exact"] = prepared == row[0]
        return result

    def list_conversations(self, query="", kind="all", offset=0, limit=2000,
                           order="recent"):
        """Sort the whole catalog before paging, independently of read progress.

        Lazy counts are physical source candidates until a conversation is
        prepared. Keep their initial value for sorting so indexing and removing
        migration duplicates cannot move a row across an active page boundary.
        Name ordering is case-insensitive GB18030 order with an identity tie
        breaker; it does not depend on the machine's locale or UI window.
        """
        _text(query, "查找", MAX_QUERY_CHARS, empty=True)
        _integer(offset, "列表位置", 0, 2 ** 63 - 1)
        _integer(limit, "列表条数", 1, 10000)
        if kind not in ("all", "direct", "group"):
            raise CacheError("invalid_params", "会话类型参数无效。")
        if order not in ("recent", "name", "count"):
            raise CacheError("invalid_params", "会话排序参数无效。")
        with closing(self._connect()) as connection:
            connection.create_function("casefold", 1, lambda value: value.casefold())
            connection.create_function("chat_name_key", 1,
                                       lambda value: value.casefold().encode("gb18030", "replace"),
                                       deterministic=True)
            order_time = "COALESCE(c.catalog_order_time,c.last_time)" if "catalog_order_time" in self._conversation_columns else "c.last_time"
            order_count = "COALESCE(c.catalog_order_count,c.message_count)" if "catalog_order_count" in self._conversation_columns else "c.message_count"
            ordering = {"recent": f"{order_time} DESC,c.username",
                        "name": "chat_name_key(c.title),c.username",
                        "count": f"{order_count} DESC,{order_time} DESC,c.username"}[order]
            statement = (
                "SELECT c.*,"
                " m.message_id AS last_message_id, m.record_index AS last_record_index,"
                " m.record AS last_message_record"
                " FROM conversations c"
                " LEFT JOIN messages m ON m.conversation_id=c.id AND m.record_index=c.message_count-1"
                " WHERE (?='all' OR c.is_group=?) AND instr(casefold(c.title),?)>0 "
                f"ORDER BY {ordering} LIMIT ? OFFSET ?")
            rows = connection.execute(statement,
                (kind, int(kind == "group"), query.casefold().strip(), limit, offset))
            result = [self._conversation_row(row) for row in rows]
        for row in result:
            original = row.pop("last_message_preview")
            preview = _short_text(original, MAX_PREVIEW_CHARS)
            row["last_message_preview"] = preview
            row["summary_truncated"] = preview != original
            if self.metadata.get("read_mode") == "lazy":
                row["prepared"] = bool(row["prepared"])
                row["records_ready"] = row["prepared"]
                row["load_state"] = "ready" if row["prepared"] else "pending"
                row["counts_exact"] = row["prepared"]
        return result

    def conversation_count(self, query="", kind="all"):
        _text(query, "查找", MAX_QUERY_CHARS, empty=True)
        if kind not in ("all", "direct", "group"):
            raise CacheError("invalid_params", "会话类型参数无效。")
        with closing(self._connect()) as connection:
            connection.create_function("casefold", 1, lambda value: value.casefold())
            return connection.execute(
                "SELECT COUNT(*) FROM conversations WHERE (?='all' OR is_group=?) AND instr(casefold(title),?)>0",
                (kind, int(kind == "group"), query.casefold().strip())).fetchone()[0]

    @staticmethod
    def _conversation_row(row):
        if row is None:
            raise CacheError("conversation_not_found", "此会话不在当前缓存中。")
        result = dict(row)
        last_record = result.pop("last_message_record", None)
        result["last_message_preview"] = (ChatCache._context_record(last_record, result["username"])["summary"]
                                          if last_record else "")
        result["is_group"] = bool(result["is_group"])
        result["kind"] = "group" if result["is_group"] else "direct"
        result["source_username"] = result["username"]
        result["prepared"] = bool(result.get("prepared", True))
        return result

    def conversation(self, conversation_id):
        with closing(self._connect()) as connection:
            return self._conversation_on(connection, conversation_id, include_preview=True)

    def _conversation_on(self, connection, conversation_id, *, include_preview=False):
        """Read the catalog in the request's snapshot; decode previews on demand."""
        _text(conversation_id, "会话", 256)
        if include_preview:
            row = connection.execute(
                "SELECT c.*,"
                " m.message_id AS last_message_id, m.record_index AS last_record_index,"
                " m.record AS last_message_record"
                " FROM conversations c"
                " LEFT JOIN messages m ON m.conversation_id=c.id AND m.record_index=c.message_count-1"
                " WHERE c.id=?", (conversation_id,)).fetchone()
        else:
            row = connection.execute("SELECT * FROM conversations WHERE id=?", (conversation_id,)).fetchone()
        if row is None:
            raise CacheError("conversation_not_found", "此会话不在当前缓存中。")
        if not include_preview:
            result = dict(row)
            result["prepared"] = bool(result.get("prepared", True))
            return result
        result = self._conversation_row(row)
        original = result.pop("last_message_preview")
        preview = _short_text(original, MAX_PREVIEW_CHARS)
        result["last_message_preview"] = preview
        result["summary_truncated"] = preview != original
        if self.metadata.get("read_mode") == "lazy":
            result["records_ready"] = result["prepared"]
            result["load_state"] = "ready" if result["prepared"] else "pending"
            result["counts_exact"] = result["prepared"]
        return result

    def is_prepared(self, conversation_id):
        _text(conversation_id, "会话", 256)
        with closing(self._connect()) as connection:
            return self._conversation_ready(connection, conversation_id)

    def participant_usernames(self, conversation_id):
        with closing(self._connect()) as connection:
            self._require_prepared(connection, self._conversation_on(connection, conversation_id))
            return [row[0] for row in connection.execute(
                "SELECT DISTINCT sender_username FROM messages WHERE conversation_id=? AND sender_username<>'' ORDER BY sender_username",
                (conversation_id,))]

    def has_participant(self, conversation_id, source_username):
        _text(source_username, "人物来源身份", 4096)
        with closing(self._connect()) as connection:
            self._require_prepared(connection, self._conversation_on(connection, conversation_id))
            return connection.execute(
                "SELECT EXISTS(SELECT 1 FROM messages WHERE conversation_id=? AND sender_username=?)",
                (conversation_id, source_username)).fetchone()[0] == 1

    @staticmethod
    def _context_record(encoded, conversation_username=None):
        record = json.loads(encoded)
        if conversation_username is not None:
            record.setdefault("conversation_username", conversation_username)
        return chat_export.readable_record(record)

    @staticmethod
    def _entry(row, conversation_username=None):
        return {"message_id": row["message_id"], "record_index": row["record_index"],
                "record": ChatCache._context_record(row["record"], conversation_username)}

    def iter_messages(self, conversation_id, cancel=None, *, date_from=None, date_to=None):
        _, _, _, date_clause, date_params = _date_filter(date_from=date_from, date_to=date_to)
        with closing(self._connect()) as connection:
            conversation = self._conversation_on(connection, conversation_id)
            self._require_prepared(connection, conversation)
            for row in connection.execute(
                    "SELECT message_id,record_index,record FROM messages WHERE conversation_id=?"
                    + date_clause + " ORDER BY record_index", (conversation_id, *date_params)):
                check_cancel(cancel)
                yield self._entry(row, conversation["username"])
        check_cancel(cancel)

    def range_count(self, conversation_id, *, date_from=None, date_to=None):
        _, _, _, date_clause, date_params = _date_filter(date_from=date_from, date_to=date_to)
        with closing(self._connect()) as connection:
            conversation = self._conversation_on(connection, conversation_id)
            self._require_prepared(connection, conversation)
            if not date_clause:
                return conversation["message_count"]
            return connection.execute(
                "SELECT COUNT(*) FROM messages WHERE conversation_id=?" + date_clause,
                (conversation_id, *date_params)).fetchone()[0]

    def record(self, conversation_id, message_id):
        with closing(self._connect()) as connection:
            conversation = self._conversation_on(connection, conversation_id)
            self._require_prepared(connection, conversation)
            row = self._record_on(connection, conversation_id, message_id)
        return self._entry(row, conversation["username"])

    @staticmethod
    def _record_on(connection, conversation_id, message_id):
        _text(message_id, "消息", 256)
        row = connection.execute("SELECT message_id,record_index,record FROM messages WHERE conversation_id=? AND message_id=?", (conversation_id, message_id)).fetchone()
        if row is None:
            raise CacheError("message_not_found", "此消息不在当前会话中。")
        return row

    def record_chunk(self, conversation_id, message_id, *, field="content", offset=0, limit=MAX_FIELD_BYTES):
        if field not in ("content", "content_text", "summary", "raw_content_b64"):
            raise CacheError("invalid_params", "此字段不支持分段读取。")
        _integer(offset, "字段位置", 0, 2 ** 63 - 1)
        _integer(limit, "字段长度", 1, MAX_FIELD_BYTES)
        entry = self.record(conversation_id, message_id)
        value = entry["record"].get(field, "")
        text = value[offset:offset + limit]
        next_offset = offset + len(text)
        return {**self._binding(conversation_id), "message_id": message_id, "field": field,
                "offset": offset, "text": text, "total_chars": len(value),
                "next_offset": next_offset if next_offset < len(value) else None,
                "truncated": next_offset < len(value)}

    def dates(self, conversation_id, *, month=None):
        month = _calendar_month(month)
        with closing(self._connect()) as connection:
            conversation = self._conversation_on(connection, conversation_id)
            self._require_prepared(connection, conversation)
            first, last, known = connection.execute(
                "SELECT MIN(date),MAX(date),COUNT(date) FROM messages WHERE conversation_id=?",
                (conversation_id,)).fetchone()
            months_by_year = {}
            for row in connection.execute(
                    "SELECT DISTINCT substr(date,1,7) AS month FROM messages "
                    "WHERE conversation_id=? AND date IS NOT NULL ORDER BY month",
                    (conversation_id,)):
                year, available_month = row["month"].split("-")
                months_by_year.setdefault(year, []).append(int(available_month))
            month = month or (last[:7] if last else dt.datetime.now(TIMEZONE).strftime("%Y-%m"))
            days = connection.execute(
                "SELECT date,COUNT(*) AS message_count FROM messages "
                "WHERE conversation_id=? AND date>=? AND date<=? GROUP BY date ORDER BY date",
                (conversation_id, month + "-01", month + "-31"))
            items = [dict(row) for row in days]
        return {**self._binding(conversation_id), "month": month, "items": items,
                "months_by_year": months_by_year, "months_complete": True,
                "first_date": first, "last_date": last, "unknown_time_count": conversation["message_count"] - known,
                "message_count": conversation["message_count"]}

    def media_messages(self, conversation_id, *, kind="all", offset=0, limit=60):
        """按时间倒序分页返回当前会话中的图片与视频消息摘要，供右侧画廊与定位跳转使用。"""
        if kind not in ("all", "image", "video"):
            raise CacheError("invalid_params", "媒体筛选类型无效。")
        _integer(offset, "列表位置", 0, 2 ** 63 - 1)
        _integer(limit, "列表条数", 1, 120)
        type_clause = {
            "all": "json_extract(record,'$.base_type') IN (2,3,43,62)",
            "image": "json_extract(record,'$.base_type') IN (2,3)",
            "video": "json_extract(record,'$.base_type') IN (43,62)",
        }[kind]
        with closing(self._connect()) as connection:
            conversation = self._conversation_on(connection, conversation_id)
            self._require_prepared(connection, conversation)
            counts_row = connection.execute(
                "SELECT "
                "COALESCE(SUM(CASE WHEN json_extract(record,'$.base_type') IN (2,3) THEN 1 ELSE 0 END), 0), "
                "COALESCE(SUM(CASE WHEN json_extract(record,'$.base_type') IN (43,62) THEN 1 ELSE 0 END), 0) "
                "FROM messages WHERE conversation_id=?",
                (conversation_id,),
            ).fetchone()
            image_count = int(counts_row[0] or 0)
            video_count = int(counts_row[1] or 0)
            total = image_count + video_count if kind == "all" else (image_count if kind == "image" else video_count)
            rows = connection.execute(
                "SELECT message_id,record_index,date,record FROM messages "
                f"WHERE conversation_id=? AND {type_clause} "
                "ORDER BY record_index DESC LIMIT ? OFFSET ?",
                (conversation_id, limit + 1, offset),
            ).fetchall()
        has_more = len(rows) > limit
        selected = rows[:limit]
        items = []
        for row in selected:
            record = self._context_record(row["record"], conversation["username"])
            base_type = int(record.get("base_type") or 0)
            fields = record.get("content_fields") or {}
            duration_ms = fields.get("duration_ms") if isinstance(fields.get("duration_ms"), (int, float)) else 0
            items.append({
                "message_id": row["message_id"],
                "record_index": row["record_index"],
                "media_kind": "video" if base_type in (43, 62) else "image",
                "base_type": base_type,
                "time": int(record.get("time") or 0),
                "date": row["date"] or _day(record.get("time")),
                "sender_username": str(record.get("sender_username") or ""),
                "duration_ms": max(0, int(duration_ms)),
                "summary": _short_text(str(record.get("summary") or ""), 128),
            })
        return {
            **self._binding(conversation_id),
            "kind": kind,
            "items": items,
            "total": total,
            "image_count": image_count,
            "video_count": video_count,
            "offset": offset,
            "next_offset": offset + len(items) if has_more else None,
        }

    def _cursor(self, conversation_id, purpose, position, query="", direction="forward", date=None,
                date_from=None, date_to=None):
        window = {"date_from": date_from, "date_to": date_to} if date_from is not None or date_to is not None else {}
        payload = _json({**self._binding(conversation_id), "purpose": purpose, "position": position,
                         "query": query, "direction": direction, "date": date, **window}).encode("utf-8")
        digest = hmac.new(self._secret, payload, hashlib.sha256).digest()
        return base64.urlsafe_b64encode(payload + digest).decode("ascii").rstrip("=")

    def _cursor_position(self, token, conversation_id, purpose, query="", direction="forward", date=None,
                         date_from=None, date_to=None):
        try:
            if not isinstance(token, str) or not 1 <= len(token) <= 4096:
                raise ValueError()
            raw = base64.b64decode(token + "=" * (-len(token) % 4), altchars=b"-_", validate=True)
            payload, digest = raw[:-32], raw[-32:]
            if not hmac.compare_digest(hmac.new(self._secret, payload, hashlib.sha256).digest(), digest):
                raise ValueError()
            data = json.loads(payload)
            expected = {**self._binding(conversation_id), "purpose": purpose, "query": query,
                        "direction": direction, "date": date, "date_from": date_from, "date_to": date_to}
            if any(data.get(key) != value for key, value in expected.items()):
                raise ValueError()
            if type(data.get("position")) is not int or data["position"] < -1:
                raise ValueError()
            return data["position"]
        except (ValueError, TypeError, UnicodeError):
            raise CacheError("invalid_cursor", "阅读位置已失效，请重新打开此会话。") from None

    def messages(self, conversation_id, *, limit=100, cursor=None, anchor_id=None, direction="forward", date=None,
                 date_from=None, date_to=None):
        date, date_from, date_to, date_clause, date_params = _date_filter(date, date_from, date_to)
        entries, size = [], 0
        with closing(self._connect()) as connection:
            conversation = self._conversation_on(connection, conversation_id)
            self._require_prepared(connection, conversation)
            _integer(limit, "消息条数", 1, MAX_PAGE_ITEMS)
            if direction not in ("forward", "backward") or (cursor is not None and anchor_id is not None):
                raise CacheError("invalid_params", "消息分页参数无效。")
            position = 0 if direction == "forward" else conversation["message_count"] - 1
            if cursor is not None:
                position = self._cursor_position(cursor, conversation_id, "messages", direction=direction, date=date,
                                                 date_from=date_from, date_to=date_to)
            elif anchor_id is not None:
                position = self._record_on(connection, conversation_id, anchor_id)["record_index"]
            comparator, ordering = (">=", "ASC") if direction == "forward" else ("<=", "DESC")
            if anchor_id is not None and date_clause and not connection.execute(
                    "SELECT EXISTS(SELECT 1 FROM messages WHERE conversation_id=? AND record_index=?"
                    + date_clause + ")", (conversation_id, position, *date_params)).fetchone()[0]:
                raise CacheError("message_not_found", "此消息不属于所选时间范围，请重新选择阅读位置。")
            total = conversation["message_count"] if not date_clause else connection.execute(
                "SELECT COUNT(*) FROM messages WHERE conversation_id=?" + date_clause,
                (conversation_id, *date_params)).fetchone()[0]
            for row in connection.execute(
                    f"SELECT message_id,record_index,record FROM messages WHERE conversation_id=?{date_clause} AND record_index{comparator}? ORDER BY record_index {ordering} LIMIT ?",
                    (conversation_id, *date_params, position, limit)):
                entry = _public_entry(self._entry(row, conversation["username"]))
                entry_size = len(_json(entry).encode("utf-8")) + ENRICHMENT_BUDGET
                if entries and size + entry_size > MAX_PAGE_BYTES - 2 * ENRICHMENT_BUDGET:
                    break
                entries.append(entry)
                size += entry_size
            if direction == "backward":
                entries.reverse()
            lower = entries[0]["record_index"] if entries else 0
            upper = entries[-1]["record_index"] if entries else -1
            after = bool(entries) and connection.execute(
                f"SELECT EXISTS(SELECT 1 FROM messages WHERE conversation_id=?{date_clause} AND record_index>?)",
                (conversation_id, *date_params, upper)).fetchone()[0]
            before = bool(entries) and connection.execute(
                f"SELECT EXISTS(SELECT 1 FROM messages WHERE conversation_id=?{date_clause} AND record_index<?)",
                (conversation_id, *date_params, lower)).fetchone()[0]
        return {**self._binding(conversation_id), "items": entries, "total": total,
                "message_count": conversation["message_count"], "direction": direction, "date": date,
                "date_from": date_from, "date_to": date_to,
                "next_cursor": self._cursor(conversation_id, "messages", upper + 1, date=date,
                                            date_from=date_from, date_to=date_to) if after else None,
                "previous_cursor": self._cursor(conversation_id, "messages", lower - 1, direction="backward", date=date,
                                                date_from=date_from, date_to=date_to) if before else None}

    def _invalidate_search_counts(self, conversation_id):
        with self._search_count_lock:
            for key in list(self._search_totals):
                if key[0] == conversation_id:
                    del self._search_totals[key]

    def _search_total(self, connection, conversation_id, query, date, search_field, date_from=None, date_to=None):
        # A prepared conversation cannot change within this revision. Cache
        # only small integer totals, never message text or full result sets.
        # Include derivation capability for legacy read-only interpretation.
        key = (conversation_id, query, date, self.metadata.get("content_schema_version"),
               self.metadata.get("content_derivation_version"), CONTENT_DERIVATION_VERSION, date_from, date_to)
        with self._search_count_lock:
            if key in self._search_totals:
                self._search_totals.move_to_end(key)
                return self._search_totals[key]
        _, _, _, date_clause, date_params = _date_filter(date, date_from, date_to)
        total = connection.execute(
            f"SELECT COUNT(*) FROM messages WHERE conversation_id=?{date_clause} AND instr({search_field},?)>0",
            (conversation_id, *date_params, query)).fetchone()[0]
        with self._search_count_lock:
            self._search_totals[key] = total
            self._search_totals.move_to_end(key)
            while len(self._search_totals) > MAX_SEARCH_TOTALS:
                self._search_totals.popitem(last=False)
        return total

    def search(self, conversation_id, query, *, limit=50, cursor=None, date=None, date_from=None, date_to=None):
        date, date_from, date_to, date_clause, date_params = _date_filter(date, date_from, date_to)
        _text(query, "查找", MAX_QUERY_CHARS)
        query = query.casefold().strip()
        if not query:
            raise CacheError("invalid_params", "请输入要查找的正文。")
        _integer(limit, "匹配条数", 1, MAX_PAGE_ITEMS)
        position = self._cursor_position(cursor, conversation_id, "search", query, date=date,
                                         date_from=date_from, date_to=date_to) if cursor is not None else 0
        entries, size = [], 0
        with closing(self._connect()) as connection:
            conversation = self._conversation_on(connection, conversation_id)
            self._require_prepared(connection, conversation)
            search_field = "search_text"
            if (self.metadata.get("content_schema_version") != 1
                    or self.metadata.get("content_derivation_version") != CONTENT_DERIVATION_VERSION):
                connection.create_function("readable_message", 1,
                    lambda value: _readable(self._context_record(value, conversation["username"])))
                search_field = "readable_message(record)"
            total = self._search_total(connection, conversation_id, query, date, search_field, date_from, date_to)
            rows = connection.execute(f"SELECT message_id,record_index,record FROM messages WHERE conversation_id=?{date_clause} AND record_index>=? AND instr({search_field},?)>0 ORDER BY record_index LIMIT ?", (conversation_id, *date_params, position, query, limit + 1))
            more = False
            for row in rows:
                if len(entries) >= limit:
                    more = True
                    break
                entry = _public_entry(self._entry(row, conversation["username"]))
                entry_size = len(_json(entry).encode("utf-8")) + ENRICHMENT_BUDGET
                if entries and size + entry_size > MAX_PAGE_BYTES - 2 * ENRICHMENT_BUDGET:
                    more = True
                    break
                entries.append(entry)
                size += entry_size
        return {**self._binding(conversation_id), "query": query, "items": entries, "total": total,
                "date": date, "date_from": date_from, "date_to": date_to, "message_count": conversation["message_count"],
                "next_cursor": self._cursor(conversation_id, "search", entries[-1]["record_index"] + 1, query, date=date,
                                            date_from=date_from, date_to=date_to) if entries and more else None}

    def _locate_quote_on(self, connection, conversation, source_message_id):
        from chat_quote_navigation import MAX_QUOTE_RECORD_CHARS, quote_identities

        _text(source_message_id, "消息", 256)
        conversation_id = conversation["id"]
        # Bound materialization before JSON decoding; oversized source records
        # remain intact in the cache/export and only navigation is unsupported.
        source = connection.execute(
            "SELECT CASE WHEN length(record)<=? THEN record ELSE NULL END AS record "
            "FROM messages WHERE conversation_id=? AND message_id=?",
            (MAX_QUOTE_RECORD_CHARS, conversation_id, source_message_id)).fetchone()
        if source is None:
            raise CacheError("message_not_found", "此消息不在当前会话中。")
        result = {**self._binding(conversation_id), "source_message_id": source_message_id,
                  "status": "unsupported", "message_id": None, "record_index": None,
                  "target_date": None, "reason": "引用消息内容超过定位读取上限。"}
        if source["record"] is None:
            return result
        try:
            record = json.loads(source["record"])
        except (ValueError, RecursionError):
            result["reason"] = "引用消息的缓存内容暂不能读取。"
            return result
        identities, reason = quote_identities(record, conversation_username=conversation["username"])
        if not identities:
            result["reason"] = reason
            return result
        # The explicit nonempty predicate selects the existing partial unique
        # server_identity index. At most two exact 64-bit representations are
        # checked; no history scan or body/sender similarity is involved.
        placeholders = ",".join("?" for _ in identities)
        rows = connection.execute(
            "SELECT message_id,record_index,date FROM messages "
            "WHERE conversation_id=? AND server_id<>'' AND server_id IN (" + placeholders + ") LIMIT 2",
            (conversation_id, *identities)).fetchall()
        if not rows:
            result.update(status="missing", reason="原消息不在当前会话的本地记录中，可能尚未同步或已删除。")
        elif len(rows) > 1 or rows[0]["message_id"] == source_message_id:
            result["reason"] = "这条引用消息的原消息编号无法唯一定位。"
        else:
            result.update(status="available", message_id=rows[0]["message_id"],
                          record_index=rows[0]["record_index"], target_date=rows[0]["date"], reason="")
        return result

    def locate(self, conversation_id, *, message_id=None, date=None, source_message_id=None):
        with closing(self._connect()) as connection:
            conversation = self._conversation_on(connection, conversation_id)
            self._require_prepared(connection, conversation)
            if sum(value is not None for value in (message_id, date, source_message_id)) != 1:
                raise CacheError("invalid_params", "请选择消息、日期或引用消息进行定位。")
            if source_message_id is not None:
                return self._locate_quote_on(connection, conversation, source_message_id)
            if message_id is not None:
                entry = self._record_on(connection, conversation_id, message_id)
                return {**self._binding(conversation_id), "message_id": entry["message_id"], "record_index": entry["record_index"]}
            date = _calendar_date(date)
            row = connection.execute("SELECT message_id,record_index FROM messages WHERE conversation_id=? AND date=? ORDER BY record_index LIMIT 1", (conversation_id, date)).fetchone()
            total = connection.execute("SELECT COUNT(*) FROM messages WHERE conversation_id=? AND date=?", (conversation_id, date)).fetchone()[0]
        return {**self._binding(conversation_id), "date": date, "matches": total,
                "message_id": row["message_id"] if row else None,
                "record_index": row["record_index"] if row else None}
