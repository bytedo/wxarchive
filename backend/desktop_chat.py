"""Connection-scoped chat reading and exports for the existing JSONL helper.

The view receives bounded records and opaque positions. Decryption paths and
keys remain in the helper; every published file uses one immutable revision.
"""
from __future__ import annotations

from collections import OrderedDict, deque
from contextlib import closing
from dataclasses import dataclass, field
import base64
import copy
import datetime as dt
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import threading
import time
import uuid

from chat_cache import ChatCache, validate_date_range
from chat_profiles import ProfileStore
from sns_snapshot import check_cancel


TIMEZONE = dt.timezone(dt.timedelta(hours=8))
SESSION_KIND = "moments-desktop-chat-session"
REVISION_KIND = "moments-desktop-chat-revision"
MAX_CONVERSATIONS = 200
MAX_PROFILE_CHARS = 2048
MAX_ASSET_CHARS = 65536
MAX_RPC_BYTES = 512 * 1024
MAX_ROW_LABEL_CHARS = 512
MAX_SOURCE_VALUE_CHARS = 512
MEDIA_PREVIEW_KIND = "moments-desktop-chat-media-preview"
MAX_MEDIA_PREVIEW_PENDING = 16
MAX_MEDIA_PREVIEW_ITEMS = 128
MAX_MEDIA_PREVIEW_CACHE_CHARS = 32 * 1024 * 1024
MAX_MEDIA_PREVIEW_DIMENSION = 1280
MAX_MEDIA_PREVIEW_BYTES = 2 * 1024 * 1024
MEDIA_OPEN_KIND = "moments-desktop-chat-media-open-request"
MAX_MEDIA_OPEN_ITEMS = 32
MAX_MEDIA_OPEN_BYTES = 64 * 1024 * 1024
MAX_MEDIA_OPEN_CACHE_BYTES = 128 * 1024 * 1024
MAX_MEDIA_OPEN_STAGE_BYTES = 128 * 1024 * 1024


def _now():
    return dt.datetime.now(TIMEZONE).isoformat(timespec="seconds")


def _error(code, message):
    # Imported at the call boundary so the mixin has no import cycle.
    from desktop_backend import BackendError
    raise BackendError(code, message)


def _int(value, name, minimum=0, maximum=2 ** 63 - 1):
    if type(value) is not int or not minimum <= value <= maximum:
        _error("invalid_params", name + "参数无效。")
    return value


def _text(value, name, maximum=256, empty=False):
    if not isinstance(value, str) or len(value) > maximum or (not empty and not value):
        _error("invalid_params", name + "参数无效。")
    try:
        value.encode("utf-8")
    except UnicodeError:
        _error("invalid_params", name + "必须使用有效文字。")
    return value


def _json_file(path, payload):
    with Path(path).open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(payload, stream, ensure_ascii=False, allow_nan=False)
        stream.write("\n")


def _marked_directory(parent, name, owner):
    path = Path(parent) / name
    if path.resolve() != path:
        _error("unsafe_cache", "临时目录含外部引用，已保留现场。")
    path.mkdir()
    marker = path / "owner.json"
    try:
        _json_file(marker, owner)
    except BaseException:
        # rmdir refuses any unexpected contents in this newly created directory.
        try:
            if path.resolve() == path:
                marker.unlink(missing_ok=True)
                path.rmdir()
        except OSError:
            pass
        raise
    return path


def _wire_size(value):
    return len(json.dumps(value, ensure_ascii=False, allow_nan=False,
                          separators=(",", ":")).encode("utf-8"))


def _source_value_preview(item):
    result = copy.deepcopy(item)
    value = result.get("source_update_time_raw")
    text = value.get("value") if isinstance(value, dict) else value
    if isinstance(text, str) and len(text) > MAX_SOURCE_VALUE_CHARS:
        if isinstance(value, dict):
            value.update(value=text[:MAX_SOURCE_VALUE_CHARS], truncated=True, total_chars=len(text))
        else:
            result["source_update_time_raw"] = text[:MAX_SOURCE_VALUE_CHARS]
        result["truncated_fields"] = ["source_update_time_raw"]
        result["source_update_time_total_chars"] = len(text)
    return result


def _marker(path):
    try:
        result = json.loads(Path(path).read_text(encoding="utf-8"))
        return result if isinstance(result, dict) else {}
    except (OSError, ValueError):
        return {}


def _plain_tree(path):
    """Verify the resolved tree before removing a marked Windows directory."""
    path = Path(path).absolute()
    if path.resolve() != path:
        _error("unsafe_cache", "临时聊天目录含外部引用，已保留现场。")
    for root, directories, files in os.walk(path, followlinks=False):
        for name in directories + files:
            child = Path(root) / name
            if child.is_symlink() or child.resolve() != child:
                _error("unsafe_cache", "临时聊天目录含外部引用，已保留现场。")


def _profile_preview(profile):
    result = copy.deepcopy(profile)
    truncated = []
    for key in ("display_name", "nickname", "remark", "alias", "group_display_name"):
        value = result.get(key)
        if isinstance(value, str) and len(value) > MAX_PROFILE_CHARS:
            result[key] = value[:MAX_PROFILE_CHARS]
            truncated.append(key)
    result["avatar"] = _source_value_preview(result["avatar"])
    if result["avatar"].get("truncated_fields"):
        truncated.append("avatar.source_update_time_raw")
    result["truncated_fields"] = truncated
    return result


@dataclass(frozen=True)
class ChatJobPlan:
    account_id: str
    account_path: str
    pid: int
    generation: int
    action: str
    domain: str = "chat"
    cache_revision: str = ""
    selected_ids: tuple[str, ...] = ()
    output: str = ""
    formats: tuple[str, ...] = ()
    exported_at: str = ""
    scope: str = "current"
    load_mode: str = "eager"
    record_scope: str = "all"
    date_from: str | None = None
    date_to: str | None = None

    def public(self):
        return {"account_id": self.account_id, "pid": self.pid,
                "source_generation": self.generation, "action": self.action,
                "domain": self.domain, "cache_revision": self.cache_revision,
                "selected_ids": list(self.selected_ids), "output": self.output,
                "formats": list(self.formats), "exported_at": self.exported_at, "scope": self.scope,
                "load_mode": self.load_mode,
                "record_scope": self.record_scope, "date_from": self.date_from, "date_to": self.date_to,
                "conversation_id": self.selected_ids[0] if self.action == "prepare_conversation" and self.selected_ids else None}


@dataclass(frozen=True)
class ChatRevision:
    root: Path
    cache: ChatCache
    profiles: ProfileStore
    metadata: dict
    account: dict


@dataclass
class _ChatMediaPreviewState:
    value: ChatRevision
    binding: object
    root: Path
    source_cache: object
    lock: object = field(default_factory=threading.RLock)
    stop: object = field(default_factory=threading.Event)
    wake: object = field(default_factory=threading.Event)
    items: object = field(default_factory=OrderedDict)
    open_items: object = field(default_factory=OrderedDict)
    cleanup_pending: object = field(default_factory=list)
    cleanup_blocked: bool = False
    queue: object = field(default_factory=deque)
    thread: object = None


class _ChatMediaPreviewCancel:
    """Workers never take the UI lock, including while disconnect joins them."""

    def __init__(self, state, item, valid):
        self.state, self.item, self.valid = state, item, valid

    def is_set(self):
        return self.state.stop.is_set() or self.item["cancel"].is_set() or not self.valid()

    def wait(self, timeout=None):
        deadline = None if timeout is None else time.monotonic() + timeout
        while not self.is_set():
            remaining = .05 if deadline is None else min(.05, deadline - time.monotonic())
            if remaining <= 0:
                break
            self.state.stop.wait(remaining)
        return self.is_set()


class ChatBackendMixin:
    def _init_chat_state(self):
        self._chat_session = None
        self._chat_revision = None
        self._chat_media_guard = threading.RLock()
        self._chat_media_state = None

    def _chat_methods(self):
        return {"chat.prepare_cache": self.prepare_chat_cache,
                "chat.prepare_conversation": self.prepare_chat_conversation,
                "chat.status": self.chat_status,
                "chat.conversations": self.chat_conversations,
                "chat.conversation": self.chat_conversation,
                "chat.dates": self.chat_dates,
                "chat.media_list": self.chat_media_list,
                "chat.messages": self.chat_messages,
                "chat.search": self.chat_search,
                "chat.locate": self.chat_locate,
                "chat.profile": self.chat_profile,
                "chat.asset": self.chat_asset,
                "chat.media": self.chat_media,
                "chat.media.open": self.open_chat_media,
                "chat.media.cancel": self.cancel_chat_media,
                "chat.record": self.chat_record,
                "chat.export": self.export_chat}

    def _chat_binding_locked(self, params, *, connected=True):
        identifier = _text(params.get("account_id"), "账号", 512)
        _int(params.get("source_generation"), "连接代次")
        self._captured_account_id(params)
        self._check_source_generation(params)
        if connected and self._binding is None:
            _error("not_connected", "请先连接所选账号。")
        if self._binding and self._binding.account_id != identifier:
            _error("source_changed", "连接来源与当前账号不同，请重新连接。")
        return self._binding

    def _chat_bound_locked(self, params):
        self._chat_binding_locked(params)
        revision = _text(params.get("cache_revision"), "缓存版本")
        value = self._chat_revision
        if value is None:
            _error("cache_not_ready", "请先读取本次聊天缓存。")
        if value.metadata["cache_revision"] != revision:
            _error("stale_cache", "聊天缓存已更新，请重新打开当前会话。")
        return value

    def _chat_public_status_locked(self):
        revision = self._chat_revision if self._binding else None
        result = {"account_id": self._selected_account_id,
                  "source_generation": self._generation,
                  "ready": revision is not None, "cache_revision": None,
                  "lifetime": "current_connection", "source_cache_lifetime": "persistent",
                  "synthetic": self.demo}
        job = self._jobs.get(self._job_id)
        result["preparing"] = bool(job and job["kind"] == "prepare_cache"
                                   and job["state"] not in {"succeeded", "partial", "failed", "cancelled"})
        if revision:
            result.update(copy.deepcopy(revision.metadata))
            result["account"] = copy.deepcopy(revision.account)
        return result

    def chat_status(self, params):
        with self._lock:
            self._chat_binding_locked(params, connected=False)
            return self._chat_public_status_locked()

    def _new_chat_session(self):
        from decrypt_service import _process_alive
        if self._chat_session is not None:
            return self._chat_session
        root = self.data_dir / "desktop-cache" / "chat-sessions"
        if root.resolve() != root:
            _error("unsafe_cache", "聊天缓存目录含外部引用，请选择新的程序数据目录。")
        root.mkdir(parents=True, exist_ok=True)
        for child in root.glob("session-*"):
            owner = _marker(child / "owner.json")
            pid = owner.get("pid")
            if (owner.get("kind") == SESSION_KIND and type(pid) is int and pid > 0
                    and not _process_alive(pid)):
                self._remove_chat_session(child)
        session = _marked_directory(root, f"session-{os.getpid()}-{uuid.uuid4().hex}",
                                    {"kind": SESSION_KIND, "pid": os.getpid()})
        self._chat_session = session
        return session

    def _remove_chat_session(self, session):
        root = self.data_dir / "desktop-cache" / "chat-sessions"
        session = Path(session).absolute()
        if (session.parent != root or root.resolve() != root
                or not re.fullmatch(r"session-\d+-[0-9a-f]{32}", session.name)
                or _marker(session / "owner.json").get("kind") != SESSION_KIND):
            _error("unsafe_cache", "聊天会话目录不属于程序缓存，已保留现场。")
        _plain_tree(session)
        shutil.rmtree(session)

    def _remove_chat_revision(self, revision_root):
        path = Path(revision_root).absolute()
        if (self._chat_session is None or path.parent != self._chat_session
                or not re.fullmatch(r"revision-[0-9a-f]{32}", path.name)
                or _marker(path / "owner.json").get("kind") != REVISION_KIND):
            _error("unsafe_cache", "聊天版本目录不属于本次缓存，已保留现场。")
        _plain_tree(path)
        shutil.rmtree(path)

    def _close_chat_session(self):
        with self._lock:
            self._chat_revision = None
            session = self._chat_session
        self._stop_chat_media()
        if session is not None and session.exists():
            self._remove_chat_session(session)
        with self._lock:
            if self._chat_session == session:
                self._chat_session = None

    @staticmethod
    def _pin_chat_snapshot(source, destination, cancel, progress=None):
        """Own the snapshot bytes before indexing; source changes cannot alter it."""
        source = Path(source).resolve()
        destination = Path(destination).absolute()
        if destination.resolve() != destination:
            _error("unsafe_cache", "聊天快照位置含外部引用。")
        with destination.open("xb"):
            pass
        try:
            with closing(sqlite3.connect(source.as_uri() + "?mode=ro&immutable=1", uri=True)) as origin:
                with closing(sqlite3.connect(destination)) as target:
                    last_update = 0.0

                    def copying(_status, remaining, total):
                        nonlocal last_update
                        check_cancel(cancel)
                        now = time.monotonic()
                        if progress is not None and (remaining == 0 or now - last_update >= 0.2):
                            last_update = now
                            progress({"phase": "snapshot", "detail": "正在保存本次独立聊天快照",
                                      "completed": total - remaining, "total": total, "unit": "pages"})

                    origin.backup(target, pages=1024, progress=copying, sleep=0.01)
                    if progress is not None:
                        progress({"phase": "verify", "detail": "正在校验本次聊天快照",
                                  "completed": 0, "total": None, "unit": "pages"})

                    def checking():
                        nonlocal last_update
                        if cancel is not None and cancel.is_set():
                            return 1
                        now = time.monotonic()
                        if progress is not None and now - last_update >= 0.2:
                            last_update = now
                            progress({"phase": "verify", "detail": "正在校验本次聊天快照",
                                      "completed": 0, "total": None, "unit": "pages"})
                        return 0

                    target.set_progress_handler(checking, 1000)
                    result = target.execute("PRAGMA quick_check").fetchone()
                    check_cancel(cancel)
                    if not result or result[0] != "ok":
                        _error("source_incomplete", "聊天来源快照未通过校验，请重新读取。")
        except BaseException:
            destination.unlink(missing_ok=True)
            check_cancel(cancel)
            raise

    def prepare_chat_cache(self, params):
        with self._lock:
            binding = self._chat_binding_locked(params)
            if "chat" not in self._active_domains(self._accounts[binding.account_id]):
                _error("source_missing", "此账号没有聊天记录来源。")
            load_mode = params.get("load_mode", "eager")
            if not isinstance(load_mode, str) or load_mode not in {"eager", "on_demand"}:
                _error("invalid_params", "请选择按需读取或兼容完整读取。")
            # 同一账号同模式的缓存准备任务正在运行时直接幂等复用，避免并发切页触发 busy
            reused = self._active_reusable_job_locked(
                kind="prepare_cache",
                account_id=binding.account_id,
                generation=binding.generation,
                domain="chat",
                predicate=lambda j: (j.get("plan") or {}).get("load_mode") == load_mode,
            )
            if reused is not None:
                return reused
            self._require_idle()
            plan = ChatJobPlan(binding.account_id, binding.account_path, binding.pid,
                               binding.generation, "prepare_cache", load_mode=load_mode)
            return self._launch(plan, self._run_prepare_chat_cache)

    def _chat_capture(self, root, cancel):
        from desktop_backend import public_error
        import chat_export
        sources = root / "sources"
        sources.mkdir()
        if self.demo:
            self._demo_pause(cancel)
            shards, contact, avatars = self._demo_chat_sources(sources, cancel)
            return shards, contact, avatars, {
                "messages": {"status": "available", "shards": len(shards)},
                "contact": {"status": "available"}, "head_image": {"status": "available"}}
        paths = chat_export.message_shards(Path(self._binding.account_path) / "db_storage" / "message")
        if not paths:
            _error("source_missing", "此账号没有聊天消息分片。")
        shards = []
        optional_paths = [(source, Path(self._binding.account_path) / "db_storage" / relative)
                          for source, relative in (("contact", "contact/contact.db"),
                                                   ("head_image", "head_image/head_image.db"))]
        source_total = len(paths) + sum(path.is_file() for _, path in optional_paths)

        def capture(path, pinned, index, label):
            context = {"stage": "chat-source-" + str(index), "items_completed": index - 1,
                       "items_total": source_total, "current_item": label}
            self._chat_source_progress = context
            try:
                self._detail_progress({**context, "phase": "decrypt", "detail": "正在读取本次聊天来源",
                                       "completed": 0, "total": None, "unit": "bytes"})
                decoded = self._service.open(path, cancel=cancel)
                report = getattr(self._service, "last_open_report", {})
                if isinstance(report, dict) and report.get("persistent"):
                    self._detail_progress({**context, "phase": "snapshot",
                                           "detail": "正在复用已保存的数据库" if report.get("reused") else "已保存解密数据库",
                                           "completed": 1, "total": 1, "unit": "items"})
                    return decoded, bool(report.get("reused"))

                def pinned_progress(detail):
                    self._detail_progress({**detail, **context,
                                           "stage": context["stage"] + "-pin-" + detail["phase"]})

                self._pin_chat_snapshot(decoded, pinned, cancel, progress=pinned_progress)
                return pinned, False
            finally:
                self._chat_source_progress = None

        reused_shards = 0
        for index, path in enumerate(paths, 1):
            check_cancel(cancel)
            pinned = sources / (path.stem + ".sqlite")
            captured_path, reused = capture(path, pinned, index, f"消息分片 {index}/{len(paths)}")
            shards.append(captured_path)
            reused_shards += int(reused)
        states = {"messages": {"status": "available", "shards": len(shards),
                               "cached_shards": reused_shards}}
        optional = {}
        source_index = len(paths)
        for source, original in optional_paths:
            check_cancel(cancel)
            if not original.is_file():
                states[source], optional[source] = {"status": "missing", "reason": "not_recorded"}, None
                continue
            try:
                source_index += 1
                pinned = sources / (source + ".sqlite")
                captured_path, reused = capture(original, pinned, source_index, "人物资料" if source == "contact" else "头像来源")
                optional[source], states[source] = captured_path, {"status": "available", "cache_reused": reused}
            except Exception as error:
                check_cancel(cancel)
                if type(error).__name__ in {"SnapshotCancelled", "JobCancelled", "ExportCancelled"}:
                    raise
                states[source] = {"status": "unavailable", "reason": public_error(error)["code"]}
                optional[source] = None
        return shards, optional["contact"], optional["head_image"], states

    def _run_prepare_chat_cache(self, plan, cancel):
        self._ensure_binding(plan)
        session = self._new_chat_session()
        identifier = uuid.uuid4().hex
        root = _marked_directory(session, "revision-" + identifier,
                                 {"kind": REVISION_KIND, "revision": identifier,
                                  "account_id": plan.account_id, "source_generation": plan.generation})
        installed = False
        try:
            started = _now()
            self._update_job(phase="snapshot", message="正在检查已保存的聊天数据库，读取更新的来源")
            shards, contact, avatars, states = self._chat_capture(root, cancel)
            captured = _now()
            # The account directory and a sender frequency are not proof of
            # the account's messaging identity. Live identity stays unknown.
            self_username = "demo-self" if self.demo else None
            self._detail_progress({"phase": "profiles", "stage": "chat-profiles", "detail": "正在整理人物资料与群聊成员",
                                   "unit": "items", "completed": 0, "total": None})
            profiles = ProfileStore(contact, avatars, observed_at=captured,
                                    self_username=self_username, synthetic=self.demo,
                                    source_status=states, cancel=cancel, detail_progress=self._detail_progress,
                                    lazy_groups=plan.load_mode == "on_demand")
            for source, source_info in profiles.sources.items():
                state = source_info["status"]
                if state != states[source]["status"]:
                    states[source] = {"status": state, "reason": "source_schema_unavailable"}
            lazy = plan.load_mode == "on_demand"
            self._update_job(phase="reading", message="正在整理会话列表" if lazy else "正在建立聊天阅读与查找索引", completed=0, total=0)
            cache = ChatCache.build(root / "records.sqlite", shards,
                                    account_id=plan.account_id, source_generation=plan.generation,
                                    revision=identifier, read_at=captured, names=profiles.names,
                                    cancel=cancel, detail_progress=self._detail_progress, lazy=lazy)
            counts = cache.summary()
            metadata = {"account_id": plan.account_id, "source_generation": plan.generation,
                        "cache_revision": identifier, "read_at": captured,
                        "capture_started_at": started, "capture_finished_at": captured,
                        "timezone": "UTC+08:00", "record_schema_version": 1,
                        "source_status": states, "synthetic": self.demo,
                        "load_mode": plan.load_mode, "counts_exact": not lazy,
                        "source_cache_lifetime": "persistent" if not self.demo else "synthetic_session",
                        "counts": {key: counts[key] for key in ("conversations", "messages", "participants", "decode_errors")},
                        "indexed_conversations": counts.get("indexed_conversations", counts["conversations"]),
                        "account_identity_status": "available" if self_username else "unknown"}
            account = {"id": plan.account_id, "display_name": self._accounts[plan.account_id]["title"],
                       "source_username": self_username, "synthetic": self.demo}
            value = ChatRevision(root, cache, profiles, metadata, account)
            with self._lock:
                self._ensure_binding(plan)
                check_cancel(cancel)
                self._update_job(phase="publishing", can_cancel=False,
                                 message="正在更新已准备完成的聊天缓存")
                previous = self._chat_revision
                self._chat_revision = value
                installed = True
            if previous:
                try:
                    self._stop_chat_media(previous)
                    self._remove_chat_revision(previous.root)
                except Exception:
                    # Marked obsolete files stay within this session and are
                    # retried on disconnect; the installed revision is usable.
                    with self._lock:
                        metadata["cleanup_pending"] = True
            warnings = [{"code": source + "_unavailable", "message": label + "未取得，记录仍可阅读。"}
                        for source, label in (("contact", "人物资料"), ("head_image", "头像来源"))
                        if states[source]["status"] != "available"]
            if counts["decode_errors"]:
                warnings.append({"code": "message_decode_failed", "message": "部分消息无法解码，已保留原始恢复数据。"})
            summary = (f"已准备 {counts['conversations']} 个会话，点击后读取记录" if lazy else
                       f"已缓存 {counts['conversations']} 个会话、{counts['messages']} 条消息")
            return {"summary": f"{'演示 · ' if self.demo else ''}{summary}",
                    **copy.deepcopy(metadata), "warnings": warnings, "partial": bool(warnings), "demo": self.demo}
        finally:
            if not installed:
                self._remove_chat_revision(root)

    def prepare_chat_conversation(self, params):
        with self._lock:
            value = self._chat_bound_locked(params)
            conversation = self._chat_conversation_locked(value, params)
            ready = conversation.get("records_ready", conversation.get("prepared", True))
            job = None
            if not ready:
                binding = self._binding
                revision = value.metadata["cache_revision"]
                # 正在准备同一会话时直接复用该运行中任务，避免重复点击或自动选中撞车报 busy
                job = self._active_reusable_job_locked(
                    kind="prepare_conversation",
                    account_id=binding.account_id,
                    generation=binding.generation,
                    domain="chat",
                    predicate=lambda j: (
                        (j.get("plan") or {}).get("cache_revision") == revision
                        and (j.get("plan") or {}).get("conversation_id") == conversation["id"]
                    ),
                )
                if job is None:
                    self._require_idle()
                    plan = ChatJobPlan(binding.account_id, binding.account_path, binding.pid,
                                       binding.generation, "prepare_conversation",
                                       cache_revision=revision,
                                       selected_ids=(conversation["id"],), load_mode="on_demand")
                    job = self._launch(plan, self._run_prepare_chat_conversation)
            return {"account_id": value.metadata["account_id"],
                    "source_generation": value.metadata["source_generation"],
                    "cache_revision": value.metadata["cache_revision"],
                    "conversation_id": conversation["id"], "conversation": conversation,
                    "ready": bool(ready), "job": job}

    def _run_prepare_chat_conversation(self, plan, cancel):
        with self._lock:
            self._ensure_binding(plan)
            value = self._chat_revision
            if value is None or value.metadata["cache_revision"] != plan.cache_revision:
                _error("stale_cache", "聊天来源已更新，请重新打开当前会话。")
        identifier = plan.selected_ids[0]
        self._update_job(phase="reading", message="正在读取所选会话，其他会话仍按需加载")
        result = value.cache.ensure_conversation(identifier, cancel=cancel,
                                                detail_progress=self._detail_progress)
        check_cancel(cancel)
        conversation = value.cache.conversation(identifier)
        counts = value.cache.summary()
        with self._lock:
            self._ensure_binding(plan)
            value.metadata["counts"] = {key: counts[key] for key in ("conversations", "messages", "participants", "decode_errors")}
            value.metadata["counts_exact"] = counts.get("counts_exact", True)
            value.metadata["indexed_conversations"] = counts.get("indexed_conversations", counts["conversations"])
        return {**result, "conversation_id": identifier, "records_ready": True,
                "message_count": conversation["message_count"],
                "summary": f"已读取当前会话 {conversation['message_count']} 条消息"}

    @staticmethod
    def _chat_require_records(value, conversation):
        if not conversation.get("records_ready", conversation.get("prepared", True)):
            _error("conversation_not_ready", "当前会话尚未读取，请先准备所选会话。")

    def chat_conversations(self, params):
        with self._lock:
            value = self._chat_bound_locked(params)
            query = _text(params.get("query", ""), "会话查找", empty=True)
            kind = params.get("kind", "all")
            order = params.get("order", "recent")
            if order not in ("recent", "name", "count"):
                _error("invalid_params", "会话排序参数无效。")
            offset = _int(params.get("offset", 0), "列表位置")
            limit = _int(params.get("limit", 100), "列表条数", 1, MAX_CONVERSATIONS)
            rows = value.cache.list_conversations(query=query, kind=kind, offset=offset, limit=limit,
                                                 order=order)
            total = value.cache.conversation_count(query=query, kind=kind)
            items, size = [], 8192
            for row in rows:
                person = _profile_preview(value.profiles.profile(row["username"],
                                           include_avatar=value.metadata.get("load_mode") != "on_demand"))
                title = person["display_name"][:MAX_ROW_LABEL_CHARS]
                row.update(title=title, title_truncated=title != person["display_name"] or
                           "display_name" in person["truncated_fields"],
                           avatar=person["avatar"], synthetic=self.demo)
                row_size = _wire_size(row) + 1
                if items and size + row_size > MAX_RPC_BYTES:
                    break
                items.append(row)
                size += row_size
            return {"account_id": value.metadata["account_id"], "source_generation": value.metadata["source_generation"],
                    "cache_revision": value.metadata["cache_revision"], "items": items,
                    "total": total, "offset": offset, "order": order,
                    "order_count_basis": "catalog_candidates" if value.cache.metadata.get("read_mode") == "lazy" else "messages",
                    "next_offset": offset + len(items) if offset + len(items) < total else None}

    def _chat_conversation_locked(self, value, params):
        identifier = _text(params.get("conversation_id"), "会话")
        return value.cache.conversation(identifier)

    def _chat_related(self, value, conversation):
        names = set(value.cache.participant_usernames(conversation["id"]))
        if not conversation["is_group"]:
            names.add(conversation["username"])
        if value.profiles.self_username:
            names.add(value.profiles.self_username)
        return sorted(names)

    def chat_conversation(self, params):
        with self._lock:
            value = self._chat_bound_locked(params)
            conversation = self._chat_conversation_locked(value, params)
            self._chat_require_records(value, conversation)
            offset = _int(params.get("offset", 0), "人物位置")
            limit = _int(params.get("limit", 50), "人物条数", 1, 100)
            member_offset = _int(params.get("member_offset", 0), "成员位置")
            member_limit = _int(params.get("member_limit", limit), "成员条数", 1, 100)
            related = self._chat_related(value, conversation)
            # Page people as well as messages; a large group must not send its
            # entire address book or all embedded images through one RPC.
            group = value.profiles._group(conversation["username"]) if conversation["is_group"] else None
            if group:
                members = group.pop("member_source_usernames")
                deleted = group.pop("deleted_member_source_usernames")
                selected, member_size = [], 0
                for name in (members or [])[member_offset:member_offset + member_limit]:
                    name_size = _wire_size(name) * 2 + 2
                    if selected and member_size + name_size > MAX_RPC_BYTES // 4:
                        break
                    selected.append(name)
                    member_size += name_size
                group["member_source_usernames"] = selected if members is not None else None
                removed = set(deleted or [])
                group["deleted_member_source_usernames"] = [name for name in selected if name in removed] if deleted is not None else None
                group["deleted_member_count"] = len(deleted) if deleted is not None else None
                group["member_offset"] = member_offset
                group["member_next_offset"] = member_offset + len(selected) if members is not None and member_offset + len(selected) < len(members) else None
                group["members_truncated"] = bool(members is not None and (member_offset > 0 or member_offset + len(selected) < len(members)))
            person = _profile_preview(value.profiles.profile(conversation["username"]))
            conversation["title"] = person["display_name"][:MAX_ROW_LABEL_CHARS]
            people, size = [], _wire_size({**conversation, **person, "group": group}) + 8192
            for name in related[offset:offset + limit]:
                profile = _profile_preview(value.profiles.profile(name, is_group_context=conversation["is_group"]))
                person_size = _wire_size(profile) + 1
                if people and size + person_size > MAX_RPC_BYTES:
                    break
                people.append(profile)
                size += person_size
            return {"account_id": value.metadata["account_id"], "source_generation": value.metadata["source_generation"],
                    "cache_revision": value.metadata["cache_revision"], "conversation": {**conversation, **person, "group": group},
                    "participants": people, "participants_total": len(related), "offset": offset,
                    "next_offset": offset + len(people) if offset + len(people) < len(related) else None,
                    "participants_scope": "record_senders_and_account" if conversation["is_group"] else "record_senders_account_and_peer"}

    def _chat_enrich_page(self, value, conversation, page):
        for entry in page["items"]:
            record = entry["record"]
            username = record["sender_username"]
            person = _profile_preview(value.profiles.profile(username, is_group_context=conversation["is_group"],
                                       include_avatar=value.metadata.get("load_mode") != "on_demand")) if username else None
            direction = "system" if record["base_type"] in (10000, 10002) else (
                "outgoing" if person and person["is_self"] is True else
                "incoming" if person and person["is_self"] is False else "unknown")
            entry.update(sender_display_name=person["display_name"][:MAX_ROW_LABEL_CHARS] if person else "未知发送者",
                         sender_display_name_truncated=bool(person and (len(person["display_name"]) > MAX_ROW_LABEL_CHARS or
                                                                      "display_name" in person["truncated_fields"])),
                         avatar=person["avatar"] if person else {"status": "unavailable", "asset_id": None, "reason": "sender_missing"},
                         direction=direction)
        return page

    def chat_dates(self, params):
        with self._lock:
            value = self._chat_bound_locked(params)
            conversation = self._chat_conversation_locked(value, params)
            self._chat_require_records(value, conversation)
            return value.cache.dates(conversation["id"], month=params.get("month"))

    def chat_media_list(self, params):
        """分页获取指定会话的图片与视频消息索引，供右侧媒体面板与点击跳转使用。"""
        with self._lock:
            value = self._chat_bound_locked(params)
            conversation = self._chat_conversation_locked(value, params)
            self._chat_require_records(value, conversation)
            kind = params.get("kind", "all")
            offset = _int(params.get("offset", 0), "列表位置")
            limit = _int(params.get("limit", 60), "列表条数", 1, 120)
            page = value.cache.media_messages(conversation["id"], kind=kind, offset=offset, limit=limit)
            for item in page["items"]:
                username = item.get("sender_username") or ""
                person = (
                    _profile_preview(
                        value.profiles.profile(
                            username,
                            is_group_context=conversation["is_group"],
                            include_avatar=False,
                        )
                    )
                    if username
                    else None
                )
                item["sender_display_name"] = person["display_name"][:MAX_ROW_LABEL_CHARS] if person else "未知发送者"
            return page

    def chat_messages(self, params):
        with self._lock:
            value = self._chat_bound_locked(params)
            conversation = self._chat_conversation_locked(value, params)
            self._chat_require_records(value, conversation)
            page = value.cache.messages(conversation["id"], limit=params.get("limit", 100),
                                        cursor=params.get("cursor"), anchor_id=params.get("anchor_id"),
                                        direction=params.get("direction", "forward"), date=params.get("date"),
                                        date_from=params.get("date_from"), date_to=params.get("date_to"))
            return self._chat_enrich_page(value, conversation, page)

    def chat_search(self, params):
        with self._lock:
            value = self._chat_bound_locked(params)
            conversation = self._chat_conversation_locked(value, params)
            self._chat_require_records(value, conversation)
            page = value.cache.search(conversation["id"], params.get("query"),
                                      limit=params.get("limit", 50), cursor=params.get("cursor"), date=params.get("date"),
                                      date_from=params.get("date_from"), date_to=params.get("date_to"))
            return self._chat_enrich_page(value, conversation, page)

    def chat_locate(self, params):
        with self._lock:
            value = self._chat_bound_locked(params)
            conversation = self._chat_conversation_locked(value, params)
            self._chat_require_records(value, conversation)
            return value.cache.locate(conversation["id"], message_id=params.get("message_id"), date=params.get("date"),
                                      source_message_id=params.get("source_message_id"))

    def chat_record(self, params):
        with self._lock:
            value = self._chat_bound_locked(params)
            conversation = self._chat_conversation_locked(value, params)
            self._chat_require_records(value, conversation)
            return value.cache.record_chunk(conversation["id"], params.get("message_id"),
                                             field=params.get("field", "content"), offset=params.get("offset", 0),
                                             limit=params.get("limit", 8192))

    def _chat_person_locked(self, value, conversation, params):
        username = _text(params.get("source_username"), "人物来源身份", 4096)
        if (username not in {conversation["username"], value.profiles.self_username}
                and not value.cache.has_participant(conversation["id"], username)):
            _error("person_not_in_conversation", "此人物不属于当前会话。")
        return username

    def chat_profile(self, params):
        with self._lock:
            value = self._chat_bound_locked(params)
            conversation = self._chat_conversation_locked(value, params)
            username = self._chat_person_locked(value, conversation, params)
            person = value.profiles.profile(username, is_group_context=conversation["is_group"])
            result = {"account_id": value.metadata["account_id"], "source_generation": value.metadata["source_generation"],
                      "cache_revision": value.metadata["cache_revision"], "conversation_id": conversation["id"]}
            if "field" in params:
                field = params["field"]
                if field not in ("nickname", "remark", "alias", "display_name"):
                    _error("invalid_params", "此人物字段不支持分段读取。")
                offset = _int(params.get("offset", 0), "资料位置")
                limit = _int(params.get("limit", 8192), "资料长度", 1, 8192)
                text = person[field] or ""
                fragment = text[offset:offset + limit]
                result.update(source_username=username, field=field, offset=offset, text=fragment,
                              total_chars=len(text), next_offset=offset + len(fragment) if offset + len(fragment) < len(text) else None)
            else:
                result["profile"] = _profile_preview(person)
            return result

    def chat_asset(self, params):
        with self._lock:
            value = self._chat_bound_locked(params)
            conversation = self._chat_conversation_locked(value, params)
            username = self._chat_person_locked(value, conversation, params)
            identifier = _text(params.get("asset_id"), "头像资产")
            offset = _int(params.get("offset", 0), "头像位置")
            limit = _int(params.get("limit", MAX_ASSET_CHARS), "头像长度", 1, MAX_ASSET_CHARS)
            asset = value.profiles.avatar_asset(username)
            if asset is None or asset["id"] != identifier:
                _error("asset_not_found", "此头像不属于当前会话人物，或本机未取得头像。")
            data_uri = asset.pop("data_uri")
            asset["sources"] = [_source_value_preview(source) for source in asset["sources"]]
            fragment = data_uri[offset:offset + limit]
            return {"account_id": value.metadata["account_id"], "source_generation": value.metadata["source_generation"],
                    "cache_revision": value.metadata["cache_revision"], "conversation_id": conversation["id"],
                    "asset": asset, "offset": offset, "text": fragment, "total_chars": len(data_uri),
                    "next_offset": offset + len(fragment) if offset + len(fragment) < len(data_uri) else None}

    def _chat_media_valid(self, state):
        # Identity reads are atomic under Python. This must remain lock-free:
        # disconnect may already hold the UI lock while cancelling a worker.
        return (not self._closed and self._binding is state.binding
                and self._chat_revision is state.value and not state.stop.is_set())

    def _stop_chat_media(self, value=None):
        with self._chat_media_guard:
            state = self._chat_media_state
            if state is None or value is not None and state.value is not value:
                return
            state.stop.set()
            state.wake.set()
        if state.thread is not None and state.thread is not threading.current_thread():
            state.thread.join()
        from chat_media_open import remove_product, remove_stage
        for key, item in list(state.open_items.items()):
            if item.get("product"):
                remove_product(item, state.root)
            del state.open_items[key]
        for product, assets in list(state.cleanup_pending):
            remove_stage(product, state.root, MEDIA_OPEN_KIND, assets)
            state.cleanup_pending.remove((product, assets))
        if state.root.exists():
            self._remove_chat_media_directory(state.root, state.value.root, MEDIA_PREVIEW_KIND)
        with self._chat_media_guard:
            if self._chat_media_state is state:
                self._chat_media_state = None

    @staticmethod
    def _remove_chat_media_directory(path, parent, kind):
        path, parent = Path(path).absolute(), Path(parent).absolute()
        if (path.parent != parent or path.resolve() != path or parent.resolve() != parent
                or _marker(path / "owner.json").get("kind") != kind):
            _error("unsafe_cache", "图片预览目录不属于本次会话，已保留现场。")
        _plain_tree(path)
        shutil.rmtree(path)

    def _chat_media_state_locked(self, value):
        with self._chat_media_guard:
            state = self._chat_media_state
            if state is not None and state.value is value:
                return state
            self._stop_chat_media()
            root = _marked_directory(value.root, "media-preview-" + uuid.uuid4().hex,
                                     {"kind": MEDIA_PREVIEW_KIND,
                                      "cache_revision": value.metadata["cache_revision"]})
            source_cache = getattr(self._service, "persistent_cache", None)
            state = _ChatMediaPreviewState(value, self._binding, root, source_cache)
            self._chat_media_state = state
            state.thread = threading.Thread(target=self._run_chat_media_worker, args=(state,),
                                            name="desktop-chat-media-preview", daemon=False)
            state.thread.start()
            return state

    @staticmethod
    def _chat_media_result(value, conversation, identifier, item, offset, limit):
        result = {"account_id": value.metadata["account_id"],
                  "source_generation": value.metadata["source_generation"],
                  "cache_revision": value.metadata["cache_revision"],
                  "conversation_id": conversation["id"], "message_id": identifier,
                  "kind": item["kind"], "status": item["status"],
                  "offset": offset, "text": "", "total_chars": 0, "next_offset": None}
        for name in ("reason", "error_code", "asset", "asset_id", "queued"):
            if name in item:
                result[name] = copy.deepcopy(item[name])
        if item["status"] == "available":
            uri = item["data_uri"]
            if offset > len(uri):
                _error("invalid_params", "图片预览位置超过当前图片长度。")
            fragment = uri[offset:offset + limit]
            result.update(text=fragment, total_chars=len(uri),
                          next_offset=offset + len(fragment) if offset + len(fragment) < len(uri) else None)
        return result

    def chat_media(self, params):
        from chat_media import KIND_BY_BASE_TYPE
        with self._lock:
            value = self._chat_bound_locked(params)
            conversation_id = _text(params.get("conversation_id"), "会话")
            identifier = _text(params.get("message_id"), "消息", 256)
            offset = _int(params.get("offset", 0), "图片位置")
            limit = _int(params.get("limit", MAX_ASSET_CHARS), "图片片段长度", 1, MAX_ASSET_CHARS)
            retry = params.get("retry", False)
            if not isinstance(retry, bool):
                _error("invalid_params", "图片重试选项必须为布尔值。")
            key = (conversation_id, identifier)
            # A cached item already proved message membership in this exact
            # account/source/revision. Polls and base64 chunks need only its
            # bounded preview, rather than decoding the original record again.
            with self._chat_media_guard:
                cached_state = self._chat_media_state
                if cached_state is not None and cached_state.value is value:
                    with cached_state.lock:
                        cached_item = cached_state.items.get(key)
                        restart = bool(cached_item and (cached_item["status"] == "cancelled" or retry
                                       and cached_item["status"] not in {"loading", "available"}))
                        if cached_item is not None and not restart:
                            cached_state.items.move_to_end(key)
                            return self._chat_media_result(value, {"id": conversation_id}, identifier,
                                                           cached_item, offset, limit)
            conversation = self._chat_conversation_locked(value, params)
            self._chat_require_records(value, conversation)
            entry = value.cache.record(conversation["id"], identifier)
            kind = KIND_BY_BASE_TYPE.get(entry["record"].get("base_type"))
            if kind not in {"image", "sticker"}:
                return self._chat_media_result(value, conversation, identifier,
                    {"kind": kind or "message", "status": "unsupported",
                     "error_code": "media_preview_unsupported", "reason": "此消息没有图片或表情预览。"}, offset, limit)
            state = self._chat_media_state_locked(value)
            with state.lock:
                item = state.items.get(key)
                restart = bool(item and (item["status"] == "cancelled" or retry and item["status"] not in {"loading", "available"}))
                if item is None or restart:
                    pending = self._chat_media_pending(state)
                    if pending >= MAX_MEDIA_PREVIEW_PENDING:
                        return self._chat_media_result(value, conversation, identifier,
                            {"kind": kind, "status": "loading", "queued": False,
                             "reason": "正在读取其他图片，请稍候。"}, offset, limit)
                    item = {"kind": kind, "status": "loading", "queued": True,
                            "record": entry["record"], "cancel": threading.Event(),
                            "refresh": restart}
                    state.items[key] = item
                    state.queue.append(("preview", key))
                    state.wake.set()
                state.items.move_to_end(key)
                return self._chat_media_result(value, conversation, identifier, item, offset, limit)

    @staticmethod
    def _chat_media_pending(state):
        return sum(item["status"] == "loading" for items in (state.items, state.open_items) for item in items.values())

    @staticmethod
    def _chat_open_result(value, conversation_id, identifier, item):
        result = {"account_id": value.metadata["account_id"], "source_generation": value.metadata["source_generation"],
                  "cache_revision": value.metadata["cache_revision"], "conversation_id": conversation_id,
                  "message_id": identifier, "operation": "open", "kind": item["kind"],
                  "status": item["status"], "queued": item.get("queued", False), "path": ""}
        for field in ("reason", "error_code"):
            if field in item:
                result[field] = item[field]
        if item["status"] == "available":
            result.update(path=item["path"], asset=copy.deepcopy(item["asset"]))
        return result

    @staticmethod
    def _trim_chat_open_cache(state, *, reserve_items=0, reserve_bytes=0, exclude=None):
        from chat_media_open import remove_product
        while (len(state.open_items) + reserve_items > MAX_MEDIA_OPEN_ITEMS
               or sum(item.get("asset", {}).get("byte_length", 0) for item in state.open_items.values())
               + reserve_bytes > MAX_MEDIA_OPEN_CACHE_BYTES):
            candidate = next(((key, item) for key, item in state.open_items.items()
                              if key != exclude and item["status"] != "loading"), None)
            if candidate is None:
                return False
            key, item = candidate
            try:
                if item.get("product"):
                    remove_product(item, state.root)
            except Exception:
                state.cleanup_blocked = True
                item.update(status="error", error_code="media_open_cleanup_failed",
                            reason="媒体文件被占用或发生变化，已保留现场，请关闭查看程序后重新连接。")
                return False
            del state.open_items[key]
        return True

    def open_chat_media(self, params):
        from chat_media import KIND_BY_BASE_TYPE
        from chat_media_open import validate_cached
        with self._lock:
            value = self._chat_bound_locked(params)
            conversation_id = _text(params.get("conversation_id"), "会话")
            identifier = _text(params.get("message_id"), "消息", 256)
            retry = params.get("retry", False)
            if type(retry) is not bool:
                _error("invalid_params", "媒体重试选项必须为布尔值。")
            key = (conversation_id, identifier)
            with self._chat_media_guard:
                state = self._chat_media_state
                if state is not None and state.value is value:
                    with state.lock:
                        item = state.open_items.get(key)
                        restart = bool(item and (item["status"] == "cancelled" or retry
                                       and item["status"] not in {"loading", "available"}))
                        if item is not None and not restart:
                            if item["status"] == "available":
                                try:
                                    validate_cached(item, state.root)
                                except Exception:
                                    state.cleanup_blocked = True
                                    item.update(status="error", error_code="media_open_changed",
                                                reason="本地媒体文件发生变化，已保留现场，请重新连接。")
                            state.open_items.move_to_end(key)
                            return self._chat_open_result(value, conversation_id, identifier, item)
            conversation = self._chat_conversation_locked(value, params)
            self._chat_require_records(value, conversation)
            record = value.cache.record(conversation_id, identifier)["record"]
            kind = KIND_BY_BASE_TYPE.get(record.get("base_type"))
            fields = record.get("content_fields") or {}
            if record.get("base_type") == 49 and fields.get("kind") == "file" and fields.get("app_type") == 6:
                kind = "file"
            if kind not in {"image", "sticker", "voice", "video", "file"}:
                return self._chat_open_result(value, conversation_id, identifier,
                    {"kind": kind or "message", "status": "unsupported", "error_code": "media_open_unsupported",
                     "reason": "此消息没有可打开的本地媒体或附件。"})
            state = self._chat_media_state_locked(value)
            with state.lock:
                if state.cleanup_blocked:
                    return self._chat_open_result(value, conversation_id, identifier,
                        {"kind": kind, "status": "error", "error_code": "media_open_cleanup_failed",
                         "reason": "媒体缓存尚未清理，请关闭查看程序后重新连接。"})
                item = state.open_items.get(key)
                if item is None or item["status"] == "cancelled" or retry and item["status"] not in {"loading", "available"}:
                    fits = self._trim_chat_open_cache(state, reserve_items=int(item is None), exclude=key)
                    if state.cleanup_blocked:
                        return self._chat_open_result(value, conversation_id, identifier,
                            {"kind": kind, "status": "error", "error_code": "media_open_cleanup_failed",
                             "reason": "媒体文件被占用或发生变化，已保留现场，请关闭查看程序后重新连接。"})
                    if self._chat_media_pending(state) >= MAX_MEDIA_PREVIEW_PENDING or not fits:
                        return self._chat_open_result(value, conversation_id, identifier,
                            {"kind": kind, "status": "loading", "queued": False, "reason": "正在读取其他媒体，请稍候。"})
                    item = {"kind": kind, "status": "loading", "queued": True, "record": record,
                            "cancel": threading.Event(), "refresh": item is not None}
                    state.open_items[key] = item
                    state.queue.append(("open", key))
                    state.wake.set()
                state.open_items.move_to_end(key)
                return self._chat_open_result(value, conversation_id, identifier, item)

    def cancel_chat_media(self, params):
        with self._lock:
            operation = params.get("operation", "all")
            if not isinstance(operation, str) or operation not in {"all", "open", "preview"}:
                _error("invalid_params", "媒体取消操作无效。")
            value = self._chat_bound_locked(params)
            conversation = self._chat_conversation_locked(value, params)
            identifier = params.get("message_id")
            if identifier is not None:
                identifier = _text(identifier, "消息", 256)
                value.cache.record(conversation["id"], identifier)
            cancelled = 0
            with self._chat_media_guard:
                state = self._chat_media_state
                if state is not None and state.value is value:
                    with state.lock:
                        selected = [state.items] if operation == "preview" else [state.open_items] if operation == "open" else [state.items, state.open_items]
                        for items in selected:
                            for (chat_id, message_id), item in items.items():
                                if (chat_id == conversation["id"] and (identifier is None or identifier == message_id)
                                        and item["status"] == "loading" and not item["cancel"].is_set()):
                                    item["cancel"].set()
                                    cancelled += 1
                        state.wake.set()
            return {"account_id": value.metadata["account_id"],
                    "source_generation": value.metadata["source_generation"],
                    "cache_revision": value.metadata["cache_revision"],
                    "conversation_id": conversation["id"], "cancelled": cancelled}

    @staticmethod
    def _chat_media_thumbnail(product, asset, cancel):
        from PIL import Image, ImageOps
        from chat_archive_resources import resource_path
        from chat_media import MAX_IMAGE_BYTES, MAX_IMAGE_PIXELS
        path = resource_path(product, asset["path"])
        length = asset.get("byte_length")
        if type(length) is not int or not 0 < length <= MAX_IMAGE_BYTES:
            _error("image_preview_invalid", "图片预览未通过完整性校验。")
        check_cancel(cancel)
        with path.open("rb") as stream:
            payload = stream.read(length + 1)
        if len(payload) != length or hashlib.sha256(payload).hexdigest() != asset.get("sha256"):
            _error("image_preview_invalid", "图片预览未通过完整性校验。")
        with Image.open(io.BytesIO(payload)) as image:
            if image.width * image.height > MAX_IMAGE_PIXELS:
                _error("image_preview_limit", "图片超出当前预览大小，可导出后查看。")
            animated = bool(getattr(image, "n_frames", 1) > 1)
            image.seek(0)
            frame = ImageOps.exif_transpose(image).convert("RGBA")
            frame.thumbnail((MAX_MEDIA_PREVIEW_DIMENSION, MAX_MEDIA_PREVIEW_DIMENSION), Image.Resampling.LANCZOS)
        try:
            while True:
                check_cancel(cancel)
                output = io.BytesIO()
                frame.save(output, format="PNG")
                preview = output.getvalue()
                if len(preview) <= MAX_MEDIA_PREVIEW_BYTES:
                    break
                if max(frame.size) <= 128:
                    _error("image_preview_limit", "图片超出当前预览大小，可导出后查看。")
                frame.thumbnail((max(1, int(frame.width * .75)), max(1, int(frame.height * .75))), Image.Resampling.LANCZOS)
            digest = hashlib.sha256(preview).hexdigest()
            return {"status": "available", "asset_id": "preview:" + digest,
                    "asset": {"mime_type": "image/png", "width": frame.width, "height": frame.height,
                              "byte_length": len(preview), "sha256": digest, "quality": "preview",
                              "source_quality": asset.get("quality", "local_cache"),
                              "full_image_status": asset.get("full_image_status", "unknown"),
                              "max_dimension": MAX_MEDIA_PREVIEW_DIMENSION, "animated": animated},
                    "data_uri": "data:image/png;base64," + base64.b64encode(preview).decode("ascii")}
        finally:
            frame.close()

    @staticmethod
    def _trim_chat_media_cache(state):
        total = sum(len(item.get("data_uri", "")) for item in state.items.values())
        for key, item in list(state.items.items()):
            if len(state.items) <= MAX_MEDIA_PREVIEW_ITEMS and total <= MAX_MEDIA_PREVIEW_CACHE_CHARS:
                break
            if item["status"] != "loading":
                total -= len(item.get("data_uri", ""))
                del state.items[key]

    def _run_chat_media_worker(self, state):
        from decrypt_service import DecryptService
        from chat_image_key import ValidatedImageKeyProvider
        from chat_media_open import BoundedOpenResolver, commit_product, remove_product, remove_stage
        from chat_media_keys import LocalMediaKeyHints
        from sns_snapshot import SnapshotCancelled
        source_root = state.value.root / "demo-media" if self.demo else Path(state.binding.account_path)
        decoder, keys, resolver = None, None, None
        media_sources = {}
        valid = lambda: self._chat_media_valid(state)

        def binding_check():
            if not valid():
                raise SnapshotCancelled()

        def make_keys():
            return (None if self.demo else ValidatedImageKeyProvider(state.binding.pid, binding_check=binding_check,
                    local_hints=LocalMediaKeyHints(source_root,
                        account_username=state.value.account.get("source_username"))))

        def database(original, cancel=None):
            original = Path(original).absolute()
            if (original.resolve() != original or not original.is_relative_to(source_root / "db_storage")
                    or not original.is_file()):
                _error("unsafe_media_source", "媒体来源不属于当前账号的本地数据库。")
            check_cancel(cancel)
            binding_check()
            name = str(original).casefold()
            if name not in media_sources:
                # A private decoder does not mutate the global job's progress,
                # salt-key map or persistent-cache publication. Existing valid
                # persistent bytes can safely be reused read-only.
                cached = state.source_cache.get(original, cancel=cancel) if state.source_cache is not None else None
                media_sources[name] = original if self.demo else cached or decoder.open(original, cancel=cancel)
            return media_sources[name]

        try:
            while valid():
                state.wake.wait(.1)
                with state.lock:
                    state.wake.clear()
                    if not state.queue:
                        continue
                    operation, key = state.queue.popleft()
                    items = state.open_items if operation == "open" else state.items
                    item = items.get(key)
                if item is None or item["status"] != "loading":
                    continue
                cancel = _ChatMediaPreviewCancel(state, item, valid)
                product = None
                outcome = None
                retained = None
                assets = []
                try:
                    check_cancel(cancel)
                    with state.lock:
                        if operation == "open" and state.cleanup_blocked:
                            _error("media_open_cleanup_failed", "媒体缓存尚未清理，请关闭查看程序后重新连接。")
                    if resolver is None:
                        decoder = None if self.demo else DecryptService(state.binding.pid,
                                  workdir=state.root / "decrypt", callback=lambda _event: None)
                        keys = make_keys()
                        resolver = BoundedOpenResolver(source_root, database, bundle_dir=self.bundle_dir,
                            image_key_provider=keys, index_dir=state.root,
                            file_limit=MAX_MEDIA_OPEN_BYTES, stage_limit=MAX_MEDIA_OPEN_STAGE_BYTES)
                    if item["refresh"]:
                        resolver.refresh_sources()
                        media_sources.clear()
                        if keys is not None:
                            keys.clear()
                        keys = make_keys()
                        resolver.image_key_provider = keys
                    product = _marked_directory(state.root, "request-" + uuid.uuid4().hex,
                                                {"kind": MEDIA_OPEN_KIND if operation == "open" else MEDIA_PREVIEW_KIND + "-request"})
                    resolver.open_limits = operation == "open"
                    assets = resolver.resolve(item["record"], product, cancel)
                    asset = next((row for row in assets if row.get("kind") == item["kind"]), None)
                    if asset is None:
                        outcome = {"status": "unsupported", "error_code": "media_open_unsupported" if operation == "open" else "media_preview_unsupported",
                                   "reason": "此消息没有可用的本地媒体。"}
                    elif asset.get("status") == "available":
                        if operation == "open":
                            with state.lock:
                                fits = self._trim_chat_open_cache(state, reserve_bytes=asset.get("byte_length", 0), exclude=key)
                            if not fits:
                                _error("media_open_limit", "打开缓存已满或文件被占用，请导出后查看。")
                            retained = commit_product(product, state.root, MEDIA_OPEN_KIND, assets, asset, cancel,
                                                      file_limit=MAX_MEDIA_OPEN_BYTES)
                            check_cancel(cancel)
                            outcome = retained
                        else:
                            outcome = self._chat_media_thumbnail(product, asset, cancel)
                    else:
                        outcome = {name: asset[name] for name in ("status", "error_code", "reason") if name in asset}
                except SnapshotCancelled:
                    outcome = {"status": "cancelled", "reason": "已停止读取此媒体。"}
                except Exception as error:
                    code = getattr(error, "code", None) or ("media_open_failed" if operation == "open" else "media_preview_failed")
                    outcome = {"status": "error", "error_code": code,
                               "reason": "文件超过当前打开缓存上限，请导出后查看。" if code == "media_open_limit" else "媒体暂时无法读取，请重试。"}
                finally:
                    if resolver is not None:
                        resolver.open_limits = False
                    with state.lock:
                        if operation == "open" and outcome and outcome["status"] == "available" and cancel.is_set():
                            outcome = {"status": "cancelled", "reason": "已停止读取此媒体。"}
                        keep = operation == "open" and outcome and outcome["status"] == "available"
                        if product is not None and product.exists() and not keep:
                            try:
                                if operation == "open":
                                    if retained is not None:
                                        remove_product(retained, state.root)
                                    else:
                                        remove_stage(product, state.root, MEDIA_OPEN_KIND, assets)
                                else:
                                    self._remove_chat_media_directory(product, state.root, MEDIA_PREVIEW_KIND + "-request")
                            except Exception:
                                if operation == "open":
                                    state.cleanup_blocked = True
                                    if retained is None:
                                        state.cleanup_pending.append((product, assets))
                                    outcome = {**(retained or {}), "status": "error", "error_code": "media_open_cleanup_failed",
                                               "reason": "媒体文件被占用或发生变化，已保留现场，请重新连接。"}
                                else:
                                    outcome = {"status": "error", "error_code": "media_preview_cleanup_failed",
                                               "reason": "图片临时内容未能清理，请重新连接后重试。"}
                        if items.get(key) is item:
                            item.pop("record", None)
                            item.update(outcome or {"status": "error", "reason": "媒体暂时无法读取，请重试。"})
                            if operation == "preview":
                                self._trim_chat_media_cache(state)
                        if state.queue:
                            state.wake.set()
        finally:
            if resolver is not None:
                resolver.close()
            if keys is not None:
                keys.clear()
            if decoder is not None:
                decoder.close()
            with state.lock:
                for item in [*state.items.values(), *state.open_items.values()]:
                    if item["status"] == "loading":
                        item["cancel"].set()
                        item.pop("record", None)
                        item.update(status="cancelled", reason="已停止读取此图片。")

    def export_chat(self, params):
        from chat_archive_formats import FORMAT_FILENAMES
        with self._lock:
            value = self._chat_bound_locked(params)
            self._require_idle()
            selected = params.get("selected_ids")
            scope = params.get("scope", "selected" if isinstance(selected, list) and len(selected) > 1 else "current")
            if not isinstance(scope, str) or scope not in {"current", "selected", "all"}:
                _error("invalid_scope", "请选择当前会话、勾选会话或全部会话。")
            if scope == "all":
                if selected not in (None, []):
                    _error("invalid_scope", "全部导出直接使用完整缓存，无需同时传入所选会话。")
                selected = []
                offset = 0
                while True:
                    rows = value.cache.list_conversations(offset=offset, limit=10000)
                    selected.extend(row["id"] for row in rows)
                    if len(rows) < 10000:
                        break
                    offset += len(rows)
            if (not isinstance(selected, list) or not selected or (scope != "all" and len(selected) > 10000)
                    or any(not isinstance(identifier, str) for identifier in selected)):
                _error("empty_selection" if selected == [] else "invalid_scope", "请明确选择要导出的会话。")
            selected = tuple(dict.fromkeys(selected))
            if scope == "current" and len(selected) != 1:
                _error("invalid_scope", "导出当前只支持一个明确打开的会话。")
            if scope != "all":
                for identifier in selected:
                    value.cache.conversation(identifier)
            formats = params.get("formats", ["html"])
            if not isinstance(formats, list) or not formats or any(not isinstance(fmt, str) or fmt not in FORMAT_FILENAMES for fmt in formats):
                _error("unsupported_format", "请选择 HTML、JSON、JSONL、TXT、CSV 或 Markdown。")
            formats = tuple(dict.fromkeys(formats))
            record_scope = params.get("record_scope", "all")
            if not isinstance(record_scope, str) or record_scope not in {"all", "range"}:
                _error("invalid_params", "请选择完整记录或当前时间范围。")
            if record_scope == "all" and (params.get("date_from") is not None or params.get("date_to") is not None):
                _error("invalid_params", "按日期导出时，请明确选择当前时间范围。")
            date_from, date_to = validate_date_range(params.get("date_from"), params.get("date_to"),
                                                     required=record_scope == "range")
            output = params.get("output", self.settings.get("output") or self.default_output)
            _text(output, "保存位置", maximum=32700)
            output = str(Path(output).expanduser().resolve())
            binding = self._binding
            if (not self.demo and (Path(output) == Path(binding.account_path)
                                  or Path(output).is_relative_to(Path(binding.account_path)))):
                _error("invalid_output", "请在微信数据目录之外选择保存位置。")
            if Path(output) == self.data_dir or Path(output).is_relative_to(self.data_dir / "desktop-cache"):
                _error("invalid_output", "请在临时缓存目录之外选择保存位置。")
            if Path(output) == self.cache_dir or Path(output).is_relative_to(self.cache_dir):
                _error("invalid_output", "请在数据库缓存目录之外选择保存位置。")
            plan = ChatJobPlan(binding.account_id, binding.account_path, binding.pid, binding.generation,
                               "export_conversations", cache_revision=value.metadata["cache_revision"],
                               selected_ids=selected, output=output, formats=formats, exported_at=_now(), scope=scope,
                               record_scope=record_scope, date_from=date_from, date_to=date_to)
            return self._launch(plan, self._run_export_chat)

    def _run_export_chat(self, plan, cancel):
        from chat_archive import export_conversations
        from chat_media import ChatMediaResolver
        from chat_image_key import ValidatedImageKeyProvider
        from chat_media_keys import LocalMediaKeyHints
        with self._lock:
            self._ensure_binding(plan)
            value = self._chat_revision
            if value is None or value.metadata["cache_revision"] != plan.cache_revision:
                _error("stale_cache", "待导出的缓存已更新，请重新选择会话。")
        self._detail_progress({"phase": "exporting", "stage": "chat-export", "detail": "正在生成独立会话目录",
                               "unit": "conversations", "completed": 0, "total": len(plan.selected_ids)})

        media_sources = {}

        def media_database(original, cancel=None):
            """Open optional media databases only when the chosen export needs them."""
            original = Path(original).absolute()
            account_root = (value.root / "demo-media" if self.demo else Path(plan.account_path)).absolute()
            if (original.resolve() != original or not original.is_relative_to(account_root / "db_storage")
                    or not original.is_file()):
                _error("unsafe_media_source", "媒体来源不属于当前账号的本地数据库。")
            key = str(original).casefold()
            if key in media_sources:
                return media_sources[key]
            check_cancel(cancel)
            with self._lock:
                self._ensure_binding(plan)
            self._detail_progress({"phase": "reading", "stage": "chat-media-source",
                                   "detail": "正在读取当前导出需要的媒体信息", "unit": "items",
                                   "completed": 0, "total": None})
            if self.demo:
                decoded = original
            else:
                context = {"stage": "chat-media-source", "current_item": "聊天媒体来源"}
                self._chat_source_progress = context
                try:
                    decoded = self._service.open(original, cancel=cancel)
                finally:
                    self._chat_source_progress = None
            media_sources[key] = decoded
            return decoded

        media_root = value.root / "demo-media" if self.demo else Path(plan.account_path)
        def image_binding_check():
            with self._lock:
                self._ensure_binding(plan)

        image_keys = (None if self.demo else ValidatedImageKeyProvider(plan.pid,
                      progress=self._detail_progress, binding_check=image_binding_check,
                      local_hints=LocalMediaKeyHints(media_root, account_username=value.account.get("source_username"))))
        media = ChatMediaResolver(media_root, media_database, progress=self._detail_progress,
                                  bundle_dir=self.bundle_dir, image_key_provider=image_keys, index_dir=value.root)

        def sources():
            for identifier in plan.selected_ids:
                check_cancel(cancel)
                value.cache.ensure_conversation(identifier, cancel=cancel,
                                                detail_progress=self._detail_progress)
                conversation = value.cache.conversation(identifier)
                bundle = value.profiles.bundle(value.cache.participant_usernames(identifier),
                                                conversation_username=conversation["username"],
                                                is_group=conversation["is_group"], cancel=cancel)
                if plan.record_scope == "range":
                    conversation = {**conversation, "full_message_count": conversation["message_count"],
                                    "message_count": value.cache.range_count(identifier, date_from=plan.date_from,
                                                                             date_to=plan.date_to)}

                def iter_records(cancel=None, key=identifier):
                    for index, entry in enumerate(value.cache.iter_messages(key, cancel, date_from=plan.date_from,
                                                                           date_to=plan.date_to)):
                        yield ({**entry, "source_record_index": entry["record_index"], "record_index": index}
                               if plan.record_scope == "range" else entry)

                yield {"conversation": conversation, **bundle,
                       "resolve_media": media.resolve,
                       "record_scope": plan.record_scope, "date_from": plan.date_from, "date_to": plan.date_to,
                       "iter_messages": iter_records}

        def publishing(active):
            with self._lock:
                if active:
                    check_cancel(cancel)
                self._update_job(phase="publishing" if active else "exporting", can_cancel=not active,
                                 message="正在保存会话文件与媒体" if active else "正在生成所选格式的会话文件")

        def progress(done, _total):
            self._detail_progress({"phase": "exporting", "stage": "chat-export", "detail": "正在生成独立会话目录",
                                   "unit": "conversations", "completed": done, "total": len(plan.selected_ids)})

        try:
            result = export_conversations(plan.output, sources(), account=value.account,
                                          cache=value.metadata, exported_at=plan.exported_at,
                                          formats=plan.formats, cancel=cancel,
                                          progress=progress, publishing=publishing)
        finally:
            media.close()
            if image_keys is not None:
                image_keys.clear()
        cache_counts = value.cache.summary()
        with self._lock:
            value.metadata["counts"] = {key: cache_counts[key] for key in ("conversations", "messages", "participants", "decode_errors")}
            value.metadata["counts_exact"] = cache_counts.get("counts_exact", True)
            value.metadata["indexed_conversations"] = cache_counts.get("indexed_conversations", cache_counts["conversations"])
        counts = result["counts"]
        resources = result.get("resource_counts", {})
        warnings = list(result.get("warnings", []))
        if resources.get("media_unavailable", 0):
            labels = {"image": "图片", "sticker": "表情", "voice": "语音", "video": "视频", "file": "文件"}
            reasons = {"image_key_unavailable": "未取得图片密钥", "image_decode_failed": "解密校验未通过",
                       "image_key_not_resident": "微信当前未驻留图片密钥", "image_key_process_unreadable": "微信进程暂时不可读",
                       "image_key_scan_limit": "图片密钥查找达到上限", "image_xor_key_unavailable": "图片尾段信息未取得",
                       "sticker_key_unavailable": "表情缓存已找到，密钥未验证", "sticker_decode_failed": "表情缓存解密未通过",
                       "image_thumbnail_only": "仅恢复缩略图", "media_file_missing": "未找到本机媒体文件",
                       "voice_database_missing": "本机缺少语音缓存库", "voice_message_missing": "本机未保存该语音",
                       "media_reference_missing": "缺少资源关联", "media_reference_invalid": "资源关联格式异常",
                       "media_schema_unsupported": "媒体索引格式暂不支持", "voice_schema_unsupported": "语音库格式暂不支持",
                       "image_converter_unavailable": "图片转换组件不可用", "image_conversion_failed": "图片格式转换失败",
                       "image_conversion_limit": "图片超出转换上限", "image_invalid": "图片缓存不完整",
                       "media_identity_mismatch": "资源校验不符", "media_ambiguous": "资源关联冲突",
                       "video_format_unsupported": "视频格式暂不支持", "voice_format_unsupported": "语音格式暂不支持",
                       "voice_decoder_unavailable": "语音转换组件不可用", "voice_decode_failed": "语音转换失败",
                       "media_size_limit": "媒体超过处理上限", "media_lookup_limit": "媒体查找达到上限",
                       "media_database_unavailable": "媒体库读取失败"}
            summary_counts = {}
            for issue in result.get("media_issues", []):
                key = (labels.get(issue["kind"], "媒体"), reasons.get(issue["error_code"], "请查看消息旁的原因"))
                summary_counts[key] = summary_counts.get(key, 0) + issue["count"]
            parts = [f"{kind} {count} 项（{reason}）" for (kind, reason), count in summary_counts.items()]
            message = ("媒体未完整恢复：" + "；".join(parts[:6]) + ("等" if len(parts) > 6 else "")
                       + "。消息旁和 JSON 中已记录具体原因。") if parts else (
                       f"{resources['media_unavailable']} 项媒体需要补全，消息旁和 JSON 中已记录原因。")
            warnings.append({"code": "chat_media_incomplete", "message":
                message})
            result["partial"] = True
        result["warnings"] = warnings
        result.update(summary=f"已导出 {counts['conversations']} 个会话、{counts['messages']} 条消息、{counts['files']} 个文件",
                      account_id=plan.account_id, source_generation=plan.generation,
                      cache_revision=plan.cache_revision, exported_at=plan.exported_at, scope=plan.scope,
                      format="html" if "html" in plan.formats else plan.formats[0], formats=list(plan.formats),
                      record_scope=plan.record_scope, date_from=plan.date_from, date_to=plan.date_to,
                      time=plan.exported_at, demo=self.demo)
        if len(result.get("groups", [])) == 1:
            result["output_root"] = result["output"]
            result["output"] = result["groups"][0]["path"]
        self.settings["output"] = plan.output
        self._finish_export_metadata(plan, result)
        return result

    @staticmethod
    def _demo_chat_sources(directory, cancel):
        """Small real SQLite samples; demo reads use the production cache path."""
        from PIL import Image, ImageDraw
        import chat_export
        check_cancel(cancel)
        peers = (("demo-pine@chatroom", "演示 · 松风小组"),
                 ("demo-ran", "演示 · 林然"), ("demo-qing", "演示 · 许清"))
        people = (("demo-self", "演示 · 我", "我"), ("demo-ran", "林然", "朋友"),
                  ("demo-qing", "许清", "阅读搭档"), ("demo-zhou", "周远", ""),
                  ("demo-pine@chatroom", "演示 · 松风小组", ""))
        contact, avatar, message = (directory / name for name in ("contact.sqlite", "head_image.sqlite", "message_0.sqlite"))
        with closing(sqlite3.connect(contact)) as connection:
            connection.executescript("""
                CREATE TABLE contact(id INTEGER PRIMARY KEY, username TEXT, alias TEXT, remark TEXT, nick_name TEXT,
                                     delete_flag INTEGER, is_in_chat_room INTEGER, extra_buffer BLOB);
                CREATE TABLE chat_room(id INTEGER PRIMARY KEY, username TEXT, owner TEXT);
                CREATE TABLE chatroom_member(room_id INTEGER, member_id INTEGER);
            """)
            for index, (username, nickname, remark) in enumerate(people, 1):
                connection.execute("INSERT INTO contact VALUES(?,?,?,?,?,0,0,NULL)",
                                   (index, username, "", remark, nickname))
            connection.execute("INSERT INTO chat_room VALUES(1,?,?)", (peers[0][0], "demo-self"))
            connection.executemany("INSERT INTO chatroom_member VALUES(1,?)", ((index,) for index in (1, 2, 3, 4)))
            connection.commit()
        with closing(sqlite3.connect(avatar)) as connection:
            connection.execute("CREATE TABLE head_image(username TEXT PRIMARY KEY,image_buffer BLOB,update_time INTEGER)")
            palettes = (
                ((232, 234, 239), (124, 134, 150)),
                ((239, 236, 231), (138, 128, 114)),
                ((230, 236, 242), (112, 132, 154)),
                ((239, 235, 240), (134, 120, 140)),
            )
            for index, username in enumerate(("demo-self", "demo-ran", "demo-qing", "demo-pine@chatroom")):
                bg, fg = palettes[index % len(palettes)]
                image = Image.new("RGB", (64, 64), bg)
                draw = ImageDraw.Draw(image)
                draw.rounded_rectangle((16, 16, 48, 48), radius=10, fill=fg)
                output = io.BytesIO()
                image.save(output, format="PNG")
                connection.execute("INSERT INTO head_image VALUES(?,?,?)", (username, output.getvalue(), 1))
            connection.commit()
        names = [person[0] for person in people]
        with closing(sqlite3.connect(message)) as connection:
            connection.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY)")
            connection.executemany("INSERT INTO Name2Id(rowid,user_name) VALUES(?,?)", enumerate(names, 1))
            start = 1794009600  # Deterministic synthetic timestamp, not account history.
            for index, (username, _title) in enumerate(peers):
                table = "Msg_" + hashlib.md5(username.encode("utf-8")).hexdigest()
                connection.execute(f'CREATE TABLE "{table}"(local_id INTEGER PRIMARY KEY,server_id INTEGER,local_type INTEGER,sort_seq INTEGER,real_sender_id INTEGER,create_time INTEGER,message_content,WCDB_CT_message_content INTEGER)')
                for ordinal in range(4):
                    sender = "demo-self" if ordinal % 2 else ("demo-zhou" if index == 0 else username)
                    local_type = 1
                    content = ("合成示例：先查看缓存中的完整会话，再按需要导出。",
                               "合成回复：网页方便阅读，JSON 保留结构化记录。",
                               "合成示例：未取得的头像会保留缺失状态。",
                               "合成回复：日期查找不会缩小导出范围。")[ordinal]
                    if ordinal == 2:
                        local_type = 10002
                        content = ('<sysmsg type="revokemsg"><revokemsg><newmsgid>synthetic-protocol-id</newmsgid>'
                                   '<replacemsg><![CDATA[合成系统通知：小林撤回了一条消息。]]></replacemsg>'
                                   '</revokemsg></sysmsg>')
                    elif ordinal == 3:
                        local_type = 49
                        content = ('<msg><appmsg><type>57</type><title><![CDATA[' + content + ']]></title>'
                                   '<refermsg><type>1</type><displayname>合成小林</displayname>'
                                   '<content><![CDATA[原消息：普通正文 A < B & C\n🌿]]></content>'
                                   '<svrid>' + str((index + 1) * 100) + '</svrid></refermsg></appmsg></msg>')
                    if index == 0:
                        content = sender + ":\n" + content
                    timestamp = start + index * 86400 + ordinal * 120
                    if index == 0 and ordinal == 0:
                        timestamp -= 86400
                    connection.execute(f'INSERT INTO "{table}" VALUES(?,?,?,?,?,?,?,0)',
                                       (ordinal + 1, (index + 1) * 100 + ordinal, local_type, ordinal,
                                        names.index(sender) + 1, timestamp, content))
            connection.commit()
        check_cancel(cancel)
        return [message], contact, avatar
