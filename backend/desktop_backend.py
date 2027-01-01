"""Headless application adapter used by the MyGO desktop helper.

The public values in this module are JSON data, never Tk objects or decrypted
database paths.  Existing extractors retain responsibility for WeChat formats.
One background job owns a bound account/PID and its cancellation event; changing
the visible page cannot change that job's inputs.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, replace
import copy
import datetime as dt
import hashlib
import html
import json
import os
from pathlib import Path
import re
import shutil
import sys
import threading
import time
from urllib.parse import quote
import uuid

from version import APP_NAME, APP_VERSION
from desktop_chat import ChatBackendMixin
from desktop_moments import MomentsBackendMixin


PROTOCOL_VERSION = 1
ACTIVE_DOMAINS = ("moments", "chat")
DOMAIN_TITLES = {"moments": "朋友圈", "chat": "聊天记录", "full": "全部归档"}
DOMAIN_FORMATS = {"moments": ("html",), "chat": ("html", "markdown", "json"),
                  "full": ("html",)}
SELECTABLE = {"moments", "chat", "full"}
MEDIA_TITLES = {"images": "图片", "videos": "视频", "files": "文件"}
FINAL_STATES = {"succeeded", "partial", "failed", "cancelled"}
OWNER_FILE = ".desktop-archive.json"
PRODUCT_FILE = ".desktop-product.json"
MOMENTS_PRODUCT_PATTERN = re.compile(r"朋友圈_.+_\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}(?:_\d{2,})?$")
PHASE_MESSAGES = {
    "connecting": "正在连接所选微信账号", "snapshot": "正在读取并校验本机缓存",
    "profiles": "正在整理相册列表", "connected": "账号已连接",
    "reading": "正在读取本机内容", "decrypt": "正在读取并校验本机缓存",
    "exporting": "正在整理归档内容", "preparing": "正在准备归档副本",
    "publishing": "正在保存完整归档，请稍候", "watch": "正在自动补充新动态",
    "watching": "正在自动补充新动态", "cleanup": "正在释放临时数据",
    "download": "正在保存相册媒体", "parse": "正在整理动态记录",
    "analysis": "正在生成结构化数据与离线分析页",
    "verify": "正在校验本次数据库快照", "key": "正在验证本机数据库读取信息",
    "wal": "正在合并已提交的数据库增量", "indexing": "正在完成聊天查找索引",
}
PRODUCT_NAMES = {title + ("-" + fmt.upper() if fmt != "html" else ""): (domain, fmt)
                 for domain, title in DOMAIN_TITLES.items() if domain != "full"
                 for fmt in DOMAIN_FORMATS[domain]}
# Interrupted journals belong to already-created user archives. Their recovery
# vocabulary must outlive the desktop features that originally created them.
COMPAT_PRODUCT_NAMES = {**PRODUCT_NAMES,
    "联系人": ("contacts", "html"), "联系人-JSON": ("contacts", "json"),
    "收藏": ("favorites", "html"), "收藏-JSON": ("favorites", "json"),
    "媒体库": ("media", "html")}


class BackendError(Exception):
    """An intentional, safe-to-display failure; never wrap raw database errors."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message

    def public(self):
        return {"code": self.code, "message": self.message}


class JobCancelled(Exception):
    pass


class _JobTiming:
    """Measure one job and one explicitly counted stage with a monotonic clock."""

    def __init__(self, now):
        self.started = self.stage_started = self.last_advance = now
        self.key = None
        self.baseline = self.completed = 0
        self.total = None
        self.finished = None

    def observe(self, detail, now):
        key = (detail.get("stage"), detail.get("unit"))
        completed, total = detail.get("completed", 0), detail.get("total")
        if self.key != key or completed < self.completed or total != self.total:
            self.stage_started = self.last_advance = now
            self.baseline = completed
        elif completed > self.completed:
            self.last_advance = now
        self.key, self.completed, self.total = key, completed, total

    def values(self, now, terminal=False):
        terminal = terminal or self.finished is not None
        if terminal and self.finished is None:
            self.finished = now
        now = self.finished if self.finished is not None else now
        elapsed = max(0.0, now - self.started)
        stage_elapsed = max(0.0, now - self.stage_started)
        processed = self.completed - self.baseline
        rate = eta = None
        # A countable stage needs a sample before estimates are meaningful.
        # Stalled I/O, validation and unknown totals do not invent a countdown.
        if (not terminal and stage_elapsed >= 1.0 and processed > 0
                and self.total is not None and self.total > self.completed
                and now - self.last_advance <= 3.0):
            rate = processed / stage_elapsed
            eta = (self.total - self.completed) / rate
        return {"elapsed_seconds": round(elapsed, 1),
                "stage_elapsed_seconds": round(stage_elapsed, 1),
                "rate_per_second": round(rate, 2) if rate is not None else None,
                "eta_seconds": round(eta, 1) if eta is not None else None}


@dataclass(frozen=True)
class SourceBinding:
    account_id: str
    account_path: str
    pid: int
    generation: int


@dataclass(frozen=True)
class JobPlan:
    account_id: str
    account_path: str
    pid: int
    generation: int
    action: str
    domain: str
    scope: str = "current"
    selected_ids: tuple[str, ...] = ()
    output: str = ""
    format: str = "html"
    watch: bool = False
    analysis: bool = True
    exported_at: str = ""

    def public(self):
        return {"account_id": self.account_id, "pid": self.pid,
                "source_generation": self.generation,
                "action": self.action, "domain": self.domain, "scope": self.scope,
                "selected_ids": list(self.selected_ids), "output": self.output,
                "format": self.format, "watch": self.watch, "analysis": self.analysis,
                "exported_at": self.exported_at}


def _now():
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def _check_cancel(cancel):
    if cancel.is_set():
        raise JobCancelled()


def _identity(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:24]


def _item_id(domain, value):
    return f"{domain}:{_identity(str(value))}"


def _counts(value):
    return {str(k): int(v) for k, v in value.items()
            if isinstance(v, (int, float)) and not isinstance(v, bool)}


def _summary_metrics(domain, counts):
    if not isinstance(counts, dict):
        return []
    keys = {"moments": ("albums", "posts", "media"),
            "chat": ("conversations", "messages", "decode_errors"),
            "contacts": ("contacts", "groups", "officials"),
            "favorites": ("items", "exported", "placeholder"),
            "media": tuple(kind + "_" + suffix for kind in MEDIA_TITLES
                           for suffix in ("total", "exported", "placeholder", "missing", "mismatch"))}
    basis = "archive_total" if domain == "chat" else "current_export"
    return [{"domain": domain, "key": key, "value": counts[key], "basis": basis}
            for key in keys.get(domain, ())
            if isinstance(counts.get(key), int) and not isinstance(counts[key], bool) and counts[key] >= 0]


def _full_result_summary(results, total, *, stopped=False):
    """Describe only products actually published by this export, never a
    possibly older account analysis dataset or illustrative list counts."""
    published = [row for row in results if row.get("state") in {"succeeded", "partial"}]
    metrics, details, warnings = [], [], []
    for row in published:
        domain = row.get("domain")
        values = _summary_metrics(domain, row.get("counts") or {})
        metrics.extend(values)
        counts = {metric["key"]: metric["value"] for metric in values}
        if domain == "moments" and {"albums", "posts"} <= counts.keys():
            details.append(f"朋友圈 {counts['albums']} 个相册、{counts['posts']} 条动态")
        elif domain == "chat" and {"conversations", "messages"} <= counts.keys():
            details.append(f"聊天累计 {counts['conversations']} 个会话、{counts['messages']} 条消息")
        elif domain == "contacts" and {"contacts", "groups"} <= counts.keys():
            details.append(f"联系人 {counts['contacts']} 位、群 {counts['groups']} 个")
        elif domain == "favorites" and "items" in counts:
            details.append(f"收藏 {counts['items']} 条")
        elif domain == "media":
            details.extend(f"{title}已保存 {counts[kind + '_exported']}"
                           for kind, title in MEDIA_TITLES.items() if kind + "_exported" in counts)
    for row in results:
        title = DOMAIN_TITLES.get(row.get("domain"), "归档")
        if row.get("state") == "failed":
            warnings.append({"code": "domain_export_failed", "message": title + "未完成；其他已发布归档可以继续查看。"})
        for warning in row.get("warnings") or []:
            if isinstance(warning, dict) and isinstance(warning.get("message"), str):
                warnings.append({"code": str(warning.get("code") or "export_notice"),
                                 "message": title + "：" + warning["message"]})
    summary = ("已停止 · " if stopped else "") + f"已保存 {len(published)}/{total} 个数据类型"
    if details:
        summary += " · " + "；".join(details)
    result = {"summary": summary, "counts": {"domains": len(published)}, "summary_metrics": metrics}
    if warnings:
        result["warnings"] = warnings
    return result


def _date(value):
    try:
        return dt.datetime.fromtimestamp(float(value), dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M") if value else ""
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def _timestamp(value):
    try:
        if value is None or isinstance(value, bool) or value == "":
            return 0
        if isinstance(value, str) and not value.isdigit():
            moment = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=dt.timezone(dt.timedelta(hours=8)))
            return max(0, int(moment.timestamp()))
        return max(0, int(value))
    except (ValueError, TypeError, OverflowError, OSError):
        return 0


def _read_json(path, default=None):
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        return value if isinstance(value, dict) else copy.deepcopy(default or {})
    except (OSError, ValueError):
        return copy.deepcopy(default or {})


def _atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".part")
    try:
        with temporary.open("w", encoding="utf-8", newline="\n") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _atomic_text(path, value):
    path = Path(path)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".part")
    try:
        with temporary.open("w", encoding="utf-8", newline="\n") as stream:
            stream.write(value)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def public_error(error):
    if isinstance(error, BackendError):
        return error.public()
    from chat_cache import CacheError
    from chat_profiles import ProfileError
    from chat_archive import ArchiveError
    from chat_source_cache import SourceCacheError
    if isinstance(error, (CacheError, ProfileError, ArchiveError, SourceCacheError)):
        return {"code": error.code, "message": error.message}
    from analysis_export import AnalysisError
    if isinstance(error, AnalysisError):
        return {"code": error.code, "message": error.message}
    if isinstance(error, PermissionError):
        return {"code": "permission_denied", "message": "读取或保存被拒绝，请检查账号权限和文件占用。"}
    if isinstance(error, OSError) and (error.errno == 28 or getattr(error, "winerror", None) == 112):
        return {"code": "disk_full", "message": "保存位置空间不足，原已发布归档已保留。"}
    if isinstance(error, FileNotFoundError):
        return {"code": "source_missing", "message": "所需本机文件不存在，请重新读取或检查保存位置。"}
    # Source exceptions can contain decrypted paths, SQL, keys or message text.
    return {"code": "operation_failed", "message": "本次操作未完成，请检查微信登录状态与保存位置后重试。"}


class DesktopBackend(ChatBackendMixin, MomentsBackendMixin):
    def __init__(self, *, demo=False, event_sink=None, data_dir=None, bundle_dir=None, cache_dir=None):
        from _paths import runtime_root
        self.demo = bool(demo)
        self.bundle_dir = runtime_root(bundle_dir)
        source = runtime_root()
        explicit_data_dir = data_dir is not None
        if data_dir is None:
            data_dir = (Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "MomentsArchive"
                        if getattr(sys, "frozen", False) else source / ".local")
            if self.demo:
                data_dir = Path(data_dir) / "desktop-demo"
        self.data_dir = Path(data_dir).resolve()
        if cache_dir is None:
            if explicit_data_dir:
                cache_dir = self.data_dir / "desktop-cache" / "persistent-databases"
            elif getattr(sys, "frozen", False):
                software = Path(sys.executable).resolve().parent
                if software.name.casefold() == "backend":
                    software = software.parent
                cache_dir = software / "cache"
            else:
                cache_dir = source / "cache"
        self.cache_dir = Path(cache_dir).expanduser().absolute()
        if self.demo and not explicit_data_dir:
            self.cache_dir = self.cache_dir / "demo"
        self.settings_path = self.data_dir / "settings.json"
        self.settings = _read_json(self.settings_path)
        self.default_output = str(self.data_dir / "演示导出" if self.demo else
                                  (Path.home() / "Documents" / APP_NAME if getattr(sys, "frozen", False) else source / "导出文件"))
        self.settings.setdefault("output", self.default_output)
        self.settings.setdefault("watch", False)
        self.settings.setdefault("analysis", True)
        if not isinstance(self.settings["analysis"], bool):
            self.settings["analysis"] = True
        self.settings.setdefault("last_exports", {})
        self._sink = event_sink
        self._lock = threading.RLock()
        self._accounts = {}
        self._selected_account_id = ""
        self._binding = None
        self._generation = 0
        self._service = None
        self._service_root = None
        self._engine = None
        self._items = {}
        self._records = {}
        self._jobs = {}
        self._job_id = ""
        self._thread = None
        self._cancel = threading.Event()
        self._closed = False
        self._last_progress = 0.0
        self._job_timing = {}
        self._chat_source_progress = None
        self._watch_output = None
        self._watch_plan = None
        self._watch_result = None
        self._init_chat_state()
        self._init_moments_state()
        if self.demo:
            for identifier, title in (("demo-personal", "演示 · 个人账号"), ("demo-work", "演示 · 工作账号")):
                self._accounts[identifier] = {"id": identifier, "path": "", "title": title,
                                               "domains": list(DOMAIN_TITLES)[:-1], "demo": True}
            self._selected_account_id = "demo-personal"
        elif self.settings.get("account"):
            self._register_account(Path(str(self.settings["account"])))

    def dispatch(self, method, params=None):
        if not isinstance(params, dict) and params is not None:
            raise BackendError("invalid_params", "请求参数必须是对象。")
        methods = {"describe": self.describe, "status": self.status, "discover": self.discover,
                   "connect": self.connect, "list": self.list_items, "start_job": self.start_job,
                   "get_job": self.get_job, "cancel": self.cancel, "disconnect": self.disconnect,
                   "open_archive_info": self.open_archive_info, "set_settings": self.set_settings,
                   "select_account": self.select_account, "shutdown": self.shutdown}
        methods.update(self._chat_methods())
        methods.update(self._moments_methods())
        if method not in methods:
            raise BackendError("unknown_method", "无法识别此后台操作。")
        with self._lock:
            if self._closed and method != "shutdown":
                raise BackendError("closed", "后台已关闭。")
        return methods[method](copy.deepcopy(params or {}))

    def describe(self, _params=None):
        from chat_archive_formats import FORMAT_FILENAMES
        return {"protocol_version": PROTOCOL_VERSION, "version": APP_VERSION, "demo": self.demo,
                "domains": [{"id": name, "title": title, "formats": list(DOMAIN_FORMATS[name]),
                             "supports_selection": name in SELECTABLE}
                            for name, title in DOMAIN_TITLES.items()],
                "settings": self._public_settings(), "default_output": self.default_output,
                "features": {"moments_reader": {"version": 1, "on_demand": True, "catalog_avatars": True,
                                                 "search": True, "date_range": True, "months": True, "anchor_navigation": True,
                                                 "methods": list(self._moments_methods()), "max_page_items": 50,
                                                 "max_page_bytes": 512 * 1024, "max_asset_chars": 65536,
                                                 "max_preview_dimension": 1280, "max_preview_bytes": 2 * 1024 * 1024},
                             "chat_reader": {"version": 1, "methods": list(self._chat_methods()),
                                               "max_page_items": 200, "max_page_bytes": 512 * 1024,
                                               "max_asset_chars": 65536,
                                              "formats": list(FORMAT_FILENAMES), "cache_lifetime": "current_connection",
                                              "source_cache_lifetime": "persistent", "on_demand": True,
                                              "date_range": True, "record_scopes": ["all", "range"],
                                              "quote_navigation": True,
                                              "message_cards": ["link", "mini_program", "quote", "forward"]}}}

    def _public_settings(self):
        return {"output": str(self.settings.get("output") or self.default_output),
                "watch": bool(self.settings.get("watch", False)),
                "analysis": bool(self.settings.get("analysis", True))}

    def _account_public(self, account):
        domains = self._active_domains(account)
        return {"id": account["id"], "title": account["title"],
                "subtitle": "合成演示数据 · 不连接微信" if self.demo else "本机账号目录",
                "counts": {"domains": len(domains)},
                "domains": list(domains), "demo": self.demo}

    @staticmethod
    def _active_domains(account):
        available = account.get("domains", ())
        return tuple(domain for domain in ACTIVE_DOMAINS if domain in available)

    def status(self, params=None):
        with self._lock:
            identifier = self._captured_account_id(params or {})
            self._check_source_generation(params or {})
            account = self._accounts.get(identifier)
            job = self._jobs.get(self._job_id)
            return {"demo": self.demo, "connected": bool(self._binding),
                    "account_id": self._selected_account_id,
                    "source_generation": self._generation,
                    "account": self._account_public(account) if account else None,
                    "pid": self._binding.pid if self._binding else 0,
                    "busy": bool(job and job["state"] not in FINAL_STATES),
                    "job": copy.deepcopy(job), "settings": self._public_settings(),
                    "loaded_domains": {name: len(items) for name, items in self._items.items() if name in DOMAIN_TITLES},
                    "last_exports": self._last_exports(account),
                    "chat_cache": self._chat_public_status_locked(),
                    "moments_preview": self._moments_public_status_locked()}

    @staticmethod
    def _available_domains(path):
        storage = path / "db_storage"
        domains = []
        if (storage / "sns" / "sns.db").is_file():
            domains.append("moments")
        if any(re.fullmatch(r"message_\d+\.db", p.name) for p in (storage / "message").glob("message_*.db") if p.is_file()):
            domains.append("chat")
        return domains

    def _register_account(self, path):
        try:
            path = path.expanduser().resolve()
            if path.name == "db_storage":
                path = path.parent
            if not (path / "db_storage").is_dir():
                return None
            identifier = "account:" + _identity(str(path).casefold())
            account = {"id": identifier, "path": str(path), "title": path.name,
                       "domains": self._available_domains(path), "demo": False}
            self._accounts[identifier] = account
            if not self._selected_account_id or str(path) == str(self.settings.get("account", "")):
                self._selected_account_id = identifier
            return account
        except OSError:
            return None

    @staticmethod
    def _process_public(info):
        version = str(info.get("version") or "未识别版本")
        return {"pid": int(info["pid"]), "title": f"微信 · {version} · PID {int(info['pid'])}",
                "version": version, "hook_supported": bool(info.get("hook_supported"))}

    def discover(self, params=None):
        params = params or {}
        with self._lock:
            self._require_idle()
            if self.demo:
                return {"items": [self._account_public(a) for a in self._accounts.values()],
                        "processes": [{"pid": 0, "title": "演示进程", "version": "演示", "hook_supported": False}],
                        "selected_account_id": self._selected_account_id, "demo": True}
        from engine import MomentsEngine, WeixinProcessSelectionRequired
        found = MomentsEngine.discover_accounts()
        roots = {Path(a["path"]).parent for a in found}
        roots.update((Path.home() / "Documents" / "xwechat_files", Path.home() / "Documents" / "WeChat Files"))
        explicit = params.get("path")
        with self._lock:
            for item in found:
                self._register_account(Path(item["path"]))
            if explicit:
                if not isinstance(explicit, str) or not self._register_account(Path(explicit)):
                    raise BackendError("invalid_account", "请选择含 db_storage 的微信账号目录。")
            # Legacy discovery requires SNS. Include siblings containing other
            # supported domains so a chat-only account can still connect.
            for root in roots:
                try:
                    for child in root.iterdir():
                        if child.is_dir():
                            self._register_account(child)
                except OSError:
                    continue
        process_error, processes = None, []
        try:
            info = MomentsEngine.detect_weixin()
            if info:
                processes = [self._process_public(info)]
        except WeixinProcessSelectionRequired as error:
            processes = [self._process_public(info) for info in error.candidates]
        except Exception as error:
            process_error = public_error(error)
        with self._lock:
            return {"items": [self._account_public(a) for a in self._accounts.values()],
                    "processes": processes, "process_error": process_error,
                    "selected_account_id": self._selected_account_id, "demo": False}

    def _require_idle(self):
        job = self._jobs.get(self._job_id)
        if job and job["state"] not in FINAL_STATES:
            raise BackendError("busy", "当前任务尚未结束，请先停止或等待完成。")

    def _captured_account_id(self, params):
        identifier = params.get("account_id", self._selected_account_id)
        if identifier != self._selected_account_id:
            raise BackendError("stale_account", "此操作属于切换前的账号，请在当前账号下重新操作。")
        return identifier

    def _check_source_generation(self, params):
        # Omission keeps the v1 API compatible. Native requests capture even
        # generation zero, so reconnecting the same account cannot revive an
        # old list or a previously checked export plan.
        if "source_generation" not in params:
            return
        generation = params["source_generation"]
        if not isinstance(generation, int) or isinstance(generation, bool) or generation < 0:
            raise BackendError("invalid_params", "账号连接状态参数无效。")
        if generation != self._generation:
            raise BackendError("stale_source", "账号连接已更新，请重新加载当前账号列表后再操作。")

    def select_account(self, params):
        identifier = params.get("account_id")
        with self._lock:
            self._require_idle()
            if identifier not in self._accounts:
                raise BackendError("invalid_account", "请先选择已发现的账号。")
            if identifier != self._selected_account_id:
                self._close_session()
                self._selected_account_id = identifier
                self._items.clear()
                self._records.clear()
            return self.status()

    def set_settings(self, params):
        with self._lock:
            self._captured_account_id(params)
            self._check_source_generation(params)
            updated = copy.deepcopy(self.settings)
            if "output" in params:
                if not isinstance(params["output"], str) or not params["output"].strip():
                    raise BackendError("invalid_output", "请选择有效的保存位置。")
                updated["output"] = str(Path(params["output"]).expanduser().resolve())
            for name, title in (("watch", "自动补充"), ("analysis", "分析数据")):
                if name in params:
                    if not isinstance(params[name], bool):
                        raise BackendError("invalid_params", title + "选项必须为布尔值。")
                    updated[name] = params[name]
            _atomic_json(self.settings_path, updated)
            self.settings = updated
            return self._public_settings()

    def connect(self, params):
        with self._lock:
            self._require_idle()
            identifier = params.get("account_id") or self._selected_account_id
            account = self._accounts.get(identifier)
            if not account:
                raise BackendError("invalid_account", "请先发现并选择账号。")
            pid = params.get("pid", 0)
            if not isinstance(pid, int) or isinstance(pid, bool) or pid < 0:
                raise BackendError("invalid_params", "微信进程编号无效。")
            # Accepting a reconnect immediately retires the old source. The
            # worker still owns resource cleanup, but even a queued connect
            # cannot label the preceding account's rows as the new account.
            self._binding = None
            self._items.clear()
            self._records.clear()
            self._generation += 1
            plan = JobPlan(identifier, account["path"], pid, self._generation, "connect", "full")
            self._selected_account_id = identifier
            return self._launch(plan, self._run_connect)

    def _run_connect(self, plan, cancel):
        self._close_session()
        self._update_job(phase="connecting", message=PHASE_MESSAGES["connecting"])
        _check_cancel(cancel)
        if self.demo:
            self._demo_pause(cancel)
            info, service = {"pid": 0, "version": "演示", "hook_supported": False}, None
        else:
            from engine import MomentsEngine, WeixinProcessSelectionRequired
            try:
                info = MomentsEngine.detect_weixin(pid=plan.pid or None)
            except WeixinProcessSelectionRequired:
                raise BackendError("process_selection_required", "发现多个微信进程，请在账号区选择具体进程。") from None
            if not info:
                raise BackendError("wechat_not_running", "请打开并登录 Windows 微信后连接。")
            path = Path(plan.account_path)
            if not self._active_domains(self._accounts[plan.account_id]):
                raise BackendError("source_missing", "此账号目录没有可读取的朋友圈或聊天记录来源。")
            candidates = [path / "db_storage" / relative
                          for relative in ("sns/sns.db", "contact/contact.db", "session/session.db")
                          if (path / "db_storage" / relative).is_file()]
            candidates += [p for p in path.joinpath("db_storage", "message").glob("message_*.db")
                           if p.is_file() and re.fullmatch(r"message_\d+\.db", p.name)]
            if not candidates:
                raise BackendError("source_missing", "此账号目录没有可读取的已支持数据库。")
            service = self._new_service(info["pid"])
            self._service = service
            # Prove this PID can authenticate a database in the selected
            # account; connect has no implicit dependency on SNS. The job's
            # failure path also closes a service that has not bound yet.
            proof = min(candidates, key=lambda p: p.stat().st_size)
            service.open(proof, cancel=cancel)
            _check_cancel(cancel)
        with self._lock:
            self._generation += 1
            self._service = service
            self._binding = SourceBinding(plan.account_id, plan.account_path, int(info["pid"]), self._generation)
            self._items.clear()
            self._records.clear()
            self._jobs[self._job_id]["plan"]["pid"] = int(info["pid"])
            self._jobs[self._job_id]["plan"]["source_generation"] = self._generation
            self._jobs[self._job_id]["source_generation"] = self._generation
            if not self.demo:
                self.settings["account"] = plan.account_path
                _atomic_json(self.settings_path, self.settings)
        return {"summary": "演示账号已就绪" if self.demo else "已连接所选本机账号",
                "account_id": plan.account_id, "pid": int(info["pid"]),
                "source_generation": self._generation,
                "version": str(info.get("version") or ""), "hook_supported": bool(info.get("hook_supported")),
                "domains": list(self._active_domains(self._accounts[plan.account_id])), "demo": self.demo}

    def list_items(self, params):
        domain = params.get("domain", "moments")
        if domain not in DOMAIN_TITLES:
            raise BackendError("invalid_domain", "当前只支持朋友圈、聊天记录和全部归档。")
        try:
            offset, limit = max(0, int(params.get("offset", 0))), min(10000, max(1, int(params.get("limit", 2000))))
        except (ValueError, TypeError):
            raise BackendError("invalid_params", "列表分页参数无效。") from None
        query = str(params.get("query") or "").casefold().strip()
        with self._lock:
            self._captured_account_id(params)
            self._check_source_generation(params)
            items = copy.deepcopy(self._items.get(domain, []))
            loaded = domain in self._items
            if query:
                items = [item for item in items if query in (item["title"] + " " + item["subtitle"]).casefold()]
            result = {"items": items[offset:offset + limit], "total": len(items), "loaded": loaded,
                      "account_id": self._selected_account_id, "source_generation": self._generation,
                      "domain": domain, "demo": self.demo}
            if domain == "moments":
                result["preview_revision"] = self._moments_public_status_locked()["preview_revision"]
            return result

    def _active_reusable_job_locked(self, *, kind, account_id, generation, domain=None, predicate=None):
        """若当前正在执行同一只读准备任务且未被取消，返回可幂等复用的任务快照。"""
        job = self._jobs.get(self._job_id)
        if not job or job["state"] in FINAL_STATES or job.get("cancel_requested"):
            return None
        if (job.get("kind") != kind or job.get("account_id") != account_id
                or job.get("source_generation") != generation):
            return None
        if domain is not None and job.get("domain") != domain:
            return None
        if predicate is not None and not predicate(job):
            return None
        return copy.deepcopy(job)

    def start_job(self, params):
        with self._lock:
            # The UI captures this ID when the action is issued. Check it
            # before connection/busy state so a request queued before an
            # account switch cannot bind itself to the newly selected source.
            account_id = self._captured_account_id(params)
            self._check_source_generation(params)
            domain = params.get("domain", "moments")
            action = params.get("action", "export")
            if action == "read" and domain in DOMAIN_TITLES and self._binding is not None and account_id == self._binding.account_id:
                reused = self._active_reusable_job_locked(
                    kind="read", account_id=account_id, generation=self._binding.generation, domain=domain,
                )
                if reused is not None:
                    return reused
            self._require_idle()
            if self._binding is None:
                raise BackendError("not_connected", "请先连接所选账号。")
            binding = self._binding
            if account_id != binding.account_id:
                raise BackendError("source_changed", "当前连接来源与所选账号不同，请重新连接后再操作。")
            if domain not in DOMAIN_TITLES:
                raise BackendError("invalid_domain", "当前只支持朋友圈、聊天记录和全部归档。")
            if action not in {"read", "export"}:
                raise BackendError("invalid_params", "数据类型或任务操作无效。")
            fmt = str(params.get("format", "html")).lower()
            if fmt not in DOMAIN_FORMATS[domain]:
                raise BackendError("unsupported_format", "此数据类型不支持所选导出格式。")
            # The desktop exports one opened album by default. Legacy generic
            # chat/full jobs retain their explicit domain-level contract.
            scope = params.get("scope", "current" if domain == "moments" and action == "export" else "all")
            selected = params.get("selected_ids", [])
            if scope not in {"all", "selected", "current"} or not isinstance(selected, list) or any(not isinstance(x, str) for x in selected):
                raise BackendError("invalid_scope", "请选择当前一项、勾选内容或全部内容。")
            selected = tuple(dict.fromkeys(selected))
            if action == "export" and scope in {"selected", "current"}:
                if domain not in SELECTABLE:
                    raise BackendError("unsupported_selection", "此数据类型目前按全部内容导出。")
                if not selected:
                    raise BackendError("empty_selection", "所选范围为空，请至少选择一项。")
                if scope == "current" and (domain == "full" or len(selected) != 1):
                    raise BackendError("invalid_scope", "导出当前只支持一个明确打开的相册或会话。")
                known = set(ACTIVE_DOMAINS) if domain == "full" else set(self._records.get(domain, {}))
                if set(selected) - known:
                    raise BackendError("stale_selection", "所选内容不在当前账号列表中，请重新读取并选择。")
            elif action == "export" and domain in ACTIVE_DOMAINS and domain in self._records:
                selected = tuple(self._records[domain])
            else:
                selected = ()
            watch = params.get("watch", False)
            if not isinstance(watch, bool):
                raise BackendError("invalid_params", "自动补充选项必须为布尔值。")
            if watch and (domain != "moments" or scope not in {"current", "selected"} or len(selected) != 1 or action != "export"):
                raise BackendError("invalid_watch_scope", "自动补充只支持一个明确选中的朋友圈相册。")
            analysis = params.get("analysis", self.settings.get("analysis", True))
            if not isinstance(analysis, bool):
                raise BackendError("invalid_params", "分析数据选项必须为布尔值。")
            if domain == "moments":
                analysis = False
            output = params.get("output") or self.settings.get("output") or self.default_output
            if not isinstance(output, str) or not output.strip():
                raise BackendError("invalid_output", "请选择有效的保存位置。")
            output = str(Path(output).expanduser().resolve())
            if not self.demo and (Path(output) == Path(binding.account_path) or Path(output).is_relative_to(Path(binding.account_path))):
                raise BackendError("invalid_output", "请在微信数据目录之外选择保存位置。")
            if action == "export" and (Path(output) == self.data_dir or Path(output).is_relative_to(self.data_dir / "desktop-cache")):
                raise BackendError("invalid_output", "请在临时缓存目录之外选择保存位置。")
            if action == "export" and (Path(output) == self.cache_dir or Path(output).is_relative_to(self.cache_dir)):
                raise BackendError("invalid_output", "请在数据库缓存目录之外选择保存位置。")
            plan = JobPlan(account_id, binding.account_path, binding.pid, binding.generation,
                           action, domain, scope, selected, output, fmt, watch, analysis,
                           _now() if action == "export" else "")
            if action == "export":
                self.settings["output"], self.settings["watch"] = output, watch
                if domain != "moments":
                    self.settings["analysis"] = analysis
                _atomic_json(self.settings_path, self.settings)
            return self._launch(plan, self._run_read if action == "read" else self._run_export)

    def _launch(self, plan, runner):
        identifier = uuid.uuid4().hex
        job = {"id": identifier, "kind": plan.action, "domain": plan.domain,
               "source_generation": plan.generation,
               "account_id": plan.account_id, "state": "queued", "phase": "queued",
               "message": "任务已准备", "completed": 0, "total": 0, "progress": 0.0,
               "can_cancel": True, "cancel_requested": False, "started_at": _now(), "finished_at": "",
               "plan": plan.public(), "result": None, "error": None, "demo": self.demo}
        self._job_id, self._cancel = identifier, threading.Event()
        self._jobs[identifier] = job
        self._job_timing[identifier] = _JobTiming(time.monotonic())
        if len(self._jobs) > 32:
            previous_id = next(iter(self._jobs))
            self._jobs.pop(previous_id)
            self._job_timing.pop(previous_id, None)
        self._last_progress = 0.0
        cancel = self._cancel
        self._thread = threading.Thread(target=self._execute_job, args=(identifier, plan, cancel, runner),
                                        name="desktop-" + plan.action, daemon=False)
        initial = copy.deepcopy(job)
        self._thread.start()
        return initial

    def _execute_job(self, identifier, plan, cancel, runner):
        self._update_job(job_id=identifier, state="running", phase=plan.action, message="正在准备任务")
        heartbeat_done = threading.Event()

        def heartbeat():
            while not heartbeat_done.wait(0.5):
                self._update_job(job_id=identifier)

        ticker = threading.Thread(target=heartbeat, name="desktop-progress-" + identifier[:8], daemon=True)
        ticker.start()
        terminal = {}
        try:
            _check_cancel(cancel)
            result = runner(plan, cancel)
            state = "cancelled" if cancel.is_set() else ("partial" if result.get("partial") else "succeeded")
            message = ("已停止；已完成保存的归档仍可阅读" if result.get("output") else "任务已取消") if state == "cancelled" else result.get("summary", "任务完成")
            terminal = {"state": state, "message": message, "result": result,
                        "progress": 1.0 if state == "succeeded" else self._jobs[identifier]["progress"]}
        except BaseException as error:
            cancelled = isinstance(error, JobCancelled) or type(error).__name__ in {"SnapshotCancelled", "ExportCancelled"}
            if cancelled:
                saved = (self._jobs[identifier].get("result") or {}).get("output")
                terminal = {"state": "cancelled", "message": "已停止；已完成保存的归档仍可阅读" if saved
                            else "任务已取消，未发布的准备内容已清理"}
            else:
                safe = public_error(error)
                print(f"desktop job failed: {type(error).__name__} ({safe['code']})", file=sys.stderr, flush=True)
                terminal = {"state": "failed", "message": safe["message"], "error": safe}
        finally:
            if plan.action == "connect" and terminal.get("state") != "succeeded":
                try:
                    self._close_session()
                except Exception:
                    terminal = {"state": "failed", "message": "连接未完成，临时会话释放失败，请关闭后台后重试。",
                                "error": {"code": "cleanup_failed", "message": "临时会话释放失败，请关闭后台后重试。"}}
            # A terminal event makes the UI free to launch another job. Clear
            # job-owned state first, so the old thread cannot erase the next
            # job's watcher after delivering that event.
            self._watch_output = self._watch_plan = self._watch_result = None
            heartbeat_done.set()
            ticker.join(timeout=1)
        self._update_job(job_id=identifier, **terminal, phase="done", finished_at=_now(), can_cancel=False)

    def _update_job(self, *, job_id=None, **changes):
        with self._lock:
            job = self._jobs.get(job_id or self._job_id)
            if not job:
                return
            phase_changed = "phase" in changes and changes["phase"] != job.get("phase")
            terminal = changes.get("state", job["state"]) in FINAL_STATES
            if "progress_detail" not in changes and not terminal and (phase_changed or "completed" in changes or "total" in changes):
                detail = {} if phase_changed else dict(job.get("progress_detail") or {})
                detail.update(stage=str(changes.get("phase", job.get("phase", "preparing"))),
                              detail=str(changes.get("message", job.get("message", ""))),
                              unit=detail.get("unit", "items"),
                              completed=max(0, int(changes.get("completed", 0 if phase_changed else job.get("completed", 0)))),
                              total=max(0, int(changes.get("total", 0 if phase_changed else job.get("total", 0)))) or None)
                changes["progress_detail"] = detail
                if phase_changed:
                    changes.setdefault("completed", 0)
                    changes.setdefault("total", 0)
            job.update(changes)
            if "completed" in changes or "total" in changes:
                job["progress"] = min(1.0, max(0.0, job["completed"] / job["total"])) if job["total"] else 0.0
            timing = self._job_timing.get(job["id"])
            if timing is not None:
                now = time.monotonic()
                detail = job.setdefault("progress_detail", {"stage": job["phase"], "detail": job["message"],
                                                              "unit": "items", "completed": 0, "total": None})
                if "progress_detail" in changes:
                    timing.observe(detail, now)
                detail.update(timing.values(now, job["state"] in FINAL_STATES))
            value = copy.deepcopy(job)
        if self._sink:
            try:
                self._sink({"event": "job", "data": value})
            except Exception:
                # A closed desktop pipe cannot corrupt an export. Shutdown/EOF
                # owns cancellation, not the event writer.
                pass

    def _progress(self, completed, total):
        _check_cancel(self._cancel)
        now = time.monotonic()
        if completed == total or now - self._last_progress >= 0.08:
            self._last_progress = now
            self._update_job(completed=max(0, int(completed)), total=max(0, int(total)))

    def _detail_progress(self, detail):
        """Publish counted work only, with safe labels and stage-local estimates."""
        _check_cancel(self._cancel)
        detail = dict(detail)
        completed = detail.get("completed", 0)
        total = detail.get("total")
        completed = completed if type(completed) is int and completed >= 0 else 0
        total = total if type(total) is int and total >= 0 else None
        phase = detail.pop("phase", None)
        with self._lock:
            current = self._jobs.get(self._job_id, {}).get("phase", "reading")
        phase = phase if phase in PHASE_MESSAGES else current
        unit = detail.get("unit")
        unit = unit if unit in {"messages", "bytes", "pages", "conversations", "albums", "items"} else "items"
        public = {"stage": str(detail.get("stage") or phase + "-" + unit)[:160],
                  "detail": str(detail.get("detail") or PHASE_MESSAGES.get(phase, "正在处理内容"))[:160],
                  "unit": unit, "completed": completed, "total": total,
                  "current_item": str(detail.get("current_item") or "")[:120]}
        for key in ("items_completed", "items_total", "records_saved", "duplicates_skipped"):
            value = detail.get(key)
            if type(value) is int and value >= 0:
                public[key] = value
        self._update_job(phase=phase, message=public["detail"], completed=completed,
                         total=total or 0, progress_detail=public)

    def _engine_event(self, event):
        kind = event.get("type")
        if kind == "phase":
            phase = event.get("phase", "reading")
            self._update_job(phase=phase if phase in PHASE_MESSAGES else "reading",
                             message=PHASE_MESSAGES.get(phase, PHASE_MESSAGES["reading"]))
        elif kind == "progress":
            # No database paths, raw messages or engine reports cross the pipe.
            context = self._chat_source_progress
            if context is not None:
                self._detail_progress({**event, **context,
                    "phase": event.get("phase", "decrypt"),
                    "stage": context["stage"] + "-" + event.get("phase", "decrypt"),
                    "detail": PHASE_MESSAGES.get(event.get("phase"), "正在读取本次数据库")})
            elif event.get("unit"):
                self._detail_progress(event)
            else:
                self._progress(event.get("completed", event.get("current", 0)), event.get("total", 0))
        elif (kind == "complete" and self._watch_output and not event.get("cancelled")
              and isinstance(event.get("report"), dict)):
            self._record_watch_report(event["report"])

    def get_job(self, params=None):
        with self._lock:
            identifier = (params or {}).get("job_id") or self._job_id
            if identifier not in self._jobs:
                raise BackendError("job_not_found", "尚无此任务记录。")
            return copy.deepcopy(self._jobs[identifier])

    def cancel(self, params=None):
        with self._lock:
            job = self.get_job(params)
            if job["id"] != self._job_id or job["state"] in FINAL_STATES:
                return job
            if not job["can_cancel"]:
                raise BackendError("commit_in_progress", "正在保存完整归档，完成此步骤后即可退出。")
            self._cancel.set()
            self._update_job(state="cancelling", cancel_requested=True, message="正在停止并保留已发布归档")
            return self.get_job(params)

    def _ensure_binding(self, plan):
        binding = self._binding
        if binding is None or (binding.account_id, binding.pid, binding.generation) != (plan.account_id, plan.pid, plan.generation):
            raise BackendError("account_changed", "来源会话已改变，请重新连接并开始任务。")

    def _snapshot(self, relative, cancel, *, optional=False):
        path = Path(self._binding.account_path) / "db_storage" / relative
        if optional and not path.is_file():
            return None
        _check_cancel(cancel)
        return self._service.open(path, cancel=cancel)

    def _new_service(self, pid):
        from decrypt_service import DecryptService, _process_alive
        from chat_source_cache import DatabaseSnapshotCache
        root = self.data_dir / "desktop-cache" / "decrypt-sessions"
        if root.resolve() != root:
            raise BackendError("unsafe_cache", "临时数据目录含外部引用，请选择新的程序数据目录。")
        root.mkdir(parents=True, exist_ok=True)
        for child in root.glob("session-*"):
            if not re.fullmatch(r"session-\d+-[0-9a-f]{32}", child.name) or child.resolve() != child:
                continue
            owner = _read_json(child / "owner.json")
            owner_pid = owner.get("pid")
            if (owner.get("kind") == "moments-desktop-decrypt" and isinstance(owner_pid, int)
                    and owner_pid > 0 and not _process_alive(owner_pid)):
                self._remove_service_session(child)
        session = root / f"session-{os.getpid()}-{uuid.uuid4().hex}"
        session.mkdir()
        self._service_root = session
        _atomic_json(session / "owner.json", {"kind": "moments-desktop-decrypt", "pid": os.getpid()})
        persistent = DatabaseSnapshotCache(self.cache_dir / "databases", self._selected_account_id)
        return DecryptService(pid, workdir=session, callback=self._engine_event, persistent_cache=persistent)

    def _remove_service_session(self, session):
        root = self.data_dir / "desktop-cache" / "decrypt-sessions"
        if (session.parent != root or session.resolve() != session or root.resolve() != root
                or not re.fullmatch(r"session-\d+-[0-9a-f]{32}", session.name)):
            raise BackendError("unsafe_cache", "临时会话路径不在程序数据目录内，已保留现场。")
        if session.exists():
            shutil.rmtree(session)

    def _chat_sources(self, cancel):
        import chat_export
        paths = chat_export.message_shards(Path(self._binding.account_path) / "db_storage" / "message")
        if not paths:
            raise BackendError("source_missing", "此账号没有聊天消息分片。")
        return [self._service.open(path, cancel=cancel) for path in paths]

    def _moments(self, plan, cancel, refresh=False):
        from engine import MomentsEngine
        self._ensure_binding(plan)
        if self._engine is None:
            session = self._service_root
            if session is None or session.resolve() != session or not session.is_dir():
                raise BackendError("unsafe_cache", "当前临时会话不可用，请重新连接所选账号。")
            # SNS snapshots and diagnostics share the marked PID session with
            # DecryptService, so a later process can clean an interrupted run.
            self._engine = MomentsEngine(session, self.bundle_dir, self._engine_event)
        if refresh or self._engine.connection_info is None:
            self._engine.connect(plan.account_path, pid=plan.pid, cancel=cancel)
        _check_cancel(cancel)
        return self._engine

    def _run_read(self, plan, cancel):
        self._ensure_binding(plan)
        if plan.domain == "full":
            account = self._accounts[plan.account_id]
            results = []
            for domain in self._active_domains(account):
                _check_cancel(cancel)
                try:
                    result = self._run_read(replace(plan, domain=domain), cancel)
                    results.append({"domain": domain, "state": "succeeded", "counts": result["counts"]})
                except JobCancelled:
                    raise
                except Exception as error:
                    if type(error).__name__ in {"SnapshotCancelled", "ExportCancelled"}:
                        raise
                    results.append({"domain": domain, "state": "failed", "error": public_error(error)})
            items = [{"id": r["domain"], "title": DOMAIN_TITLES[r["domain"]],
                      "subtitle": "已读取" if r["state"] == "succeeded" else "读取未完成",
                      "counts": r.get("counts", {}), "kind": r["state"], "demo": self.demo} for r in results]
            self._cache_items("full", items, {item["id"]: item for item in items})
            return {"summary": "已读取可用数据类型", "domain_results": results,
                    "counts": {"domains": len(results)}, "partial": any(r["state"] == "failed" for r in results), "demo": self.demo}
        self._update_job(phase="reading", message=f"正在读取{DOMAIN_TITLES[plan.domain]}列表", completed=0, total=0)
        if self.demo:
            self._demo_pause(cancel)
            items, records = self._demo_items(plan.domain)
        else:
            items, records = self._read_domain(plan, cancel)
        _check_cancel(cancel)
        self._cache_items(plan.domain, items, records)
        return {"summary": f"{'演示 · ' if self.demo else ''}已读取 {len(items)} 项{DOMAIN_TITLES[plan.domain]}",
                "counts": {"items": len(items)}, "domain": plan.domain, "demo": self.demo}

    def _cache_items(self, domain, items, records):
        if domain == "moments":
            self._install_moments_source(items, records, self._cancel)
            return
        with self._lock:
            self._items[domain], self._records[domain] = items, records

    def _read_domain(self, plan, cancel):
        domain, items, records = plan.domain, [], {}
        if domain == "moments":
            for p in self._moments(plan, cancel, refresh=True).list_profiles():
                identifier = _item_id(domain, p["username"])
                item = {"id": identifier, "title": p["nickname"], "subtitle": p.get("newest", "")[:16],
                        "counts": {"posts": p["count"], "media": p["media_count"], "images": p["image_count"], "videos": p["video_count"]},
                        "kind": "album", "timestamp": _timestamp(p.get("newest"))}
                avatar = p.get("avatar_path")
                if avatar:
                    path = Path(avatar).resolve()
                    if path.is_file() and path.is_relative_to(self.data_dir / "desktop-cache") and path.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp", ".gif"}:
                        item["avatar"] = str(path)
                items.append(item)
                records[identifier] = p
        elif domain == "chat":
            import chat_export
            import contact_export
            shards = self._chat_sources(cancel)
            contact = self._snapshot("contact/contact.db", cancel, optional=True)
            names = contact_export.display_index(contact, cancel=cancel) if contact else {}
            for row in chat_export.discover_conversations(shards, cancel=cancel):
                identifier = _item_id(domain, row["username"])
                kind = "group" if row["is_group"] else "direct"
                items.append({"id": identifier, "title": names.get(row["username"], row["username"]),
                              "subtitle": f"{'群聊' if row['is_group'] else '单聊'} · {_date(row['last_time'])}",
                              "counts": {"messages": row["message_count"]}, "kind": kind,
                              "timestamp": _timestamp(row["last_time"])})
                records[identifier] = {"username": row["username"]}
        else:
            raise BackendError("invalid_domain", "当前只支持朋友圈和聊天记录。")
        return items, records

    def _run_export(self, plan, cancel):
        self._ensure_binding(plan)
        if plan.domain == "moments":
            return self._run_export_moments(plan, cancel)
        domains = (tuple(domain for domain in plan.selected_ids if domain in ACTIVE_DOMAINS)
                   if plan.scope == "selected" else self._active_domains(self._accounts[plan.account_id])) if plan.domain == "full" else (plan.domain,)
        if not domains:
            raise BackendError("source_missing", "此账号没有可导出的已支持数据。")
        account_root = self._account_root(plan)
        with self._archive_lock(account_root, plan.account_id):
            self._recover_products(account_root, plan.account_id)
            self._recover_analysis(replace(plan, domain="full"), account_root)
            for name, (domain, fmt) in COMPAT_PRODUCT_NAMES.items():
                product = self._owned_child(account_root, name)
                if product.is_dir() and domain != "moments":
                    self._recover_analysis(replace(plan, domain=domain, format=fmt), product)
            return self._run_export_locked(plan, cancel, account_root, domains)

    def _remove_moments_prepared(self, root, path, token, account_id, demo):
        from desktop_chat import _plain_tree
        checked = self._owned_child(root, path.name)
        if checked.name != ".prepare-moments-" + token:
            raise BackendError("invalid_publish_state", "朋友圈准备目录标识无效，已保留现场。")
        if not checked.exists():
            return
        marker = _read_json(checked / PRODUCT_FILE)
        if (marker.get("layout") != "single_album" or marker.get("token") != token
                or marker.get("account_id") != account_id or marker.get("demo") is not demo
                or marker.get("domain") != "moments" or marker.get("format") != "html"):
            raise BackendError("invalid_publish_state", "朋友圈准备目录归属无效，已保留现场。")
        _plain_tree(checked)
        try:
            shutil.rmtree(checked)
        except OSError:
            if checked.is_dir() and not (checked / PRODUCT_FILE).exists():
                _atomic_json(checked / PRODUCT_FILE, marker)
            raise

    def _recover_moments_products(self, root):
        for journal in root.glob(".publish-moments-*.json"):
            journal = self._owned_child(root, journal.name)
            data = _read_json(journal)
            token = data.get("token", "")
            if (data.get("kind") != "moments-single-export" or not isinstance(token, str)
                    or not re.fullmatch(r"[0-9a-f]{32}", token)
                    or journal.name != ".publish-moments-" + token + ".json"
                    or data.get("state") not in {"building", "prepared", "committed"}
                    or not isinstance(data.get("account_id"), str) or type(data.get("demo")) is not bool):
                raise BackendError("invalid_publish_state", "朋友圈恢复记录无效，已保留现场。")
            stage = self._owned_child(root, data.get("stage"))
            target = self._owned_child(root, data.get("destination"))
            if stage.name != ".prepare-moments-" + token or not MOMENTS_PRODUCT_PATTERN.fullmatch(target.name):
                raise BackendError("invalid_publish_state", "朋友圈恢复目录无效，已保留现场。")
            if target.exists():
                marker = _read_json(target / PRODUCT_FILE)
                published = (marker.get("token") == token and marker.get("layout") == "single_album"
                             and marker.get("account_id") == data["account_id"]
                             and marker.get("demo") is data["demo"] and marker.get("domain") == "moments"
                             and marker.get("format") == "html" and target.is_dir())
                if data["state"] == "committed" and not published:
                    raise BackendError("invalid_publish_state", "朋友圈发布目录发生变化，已保留现场。")
                if data["state"] == "prepared" and not published and not stage.exists():
                    raise BackendError("invalid_publish_state", "已发布朋友圈目录发生变化，已保留现场。")
                if published and stage.exists():
                    raise BackendError("invalid_publish_state", "朋友圈恢复记录含重复发布目录，已保留现场。")
            elif data["state"] == "committed":
                raise BackendError("invalid_publish_state", "已发布朋友圈目录缺失，已保留恢复记录。")
            self._remove_moments_prepared(root, stage, token, data["account_id"], data["demo"])
            journal.unlink()

    def _run_export_moments(self, plan, cancel):
        """Publish one complete album per labelled directory, including in batches."""
        from chat_archive import safe_basename
        if "moments" not in self._records:
            self._run_read(replace(plan, action="read"), cancel)
        selected = tuple(self._records["moments"]) if plan.scope == "all" else plan.selected_ids
        if not selected:
            raise BackendError("no_content", "当前没有可导出的朋友圈相册。")
        plan = replace(plan, selected_ids=selected, analysis=False, exported_at=plan.exported_at or _now())
        self._update_job(plan=plan.public())
        root = Path(plan.output).resolve()
        root.mkdir(parents=True, exist_ok=True)
        groups, errors = [], []
        stopped = False
        with self._archive_lock(root, plan.account_id):
            self._recover_moments_products(root)
            for index, identifier in enumerate(selected, 1):
                try:
                    _check_cancel(cancel)
                    profile = self._records["moments"][identifier]
                    title = str(profile.get("nickname") or profile.get("username") or "未命名相册")
                    self._detail_progress({"phase": "exporting", "stage": "moments-export-albums",
                                           "detail": "正在导出独立朋友圈相册", "unit": "albums",
                                           "completed": index - 1, "total": len(selected), "current_item": title,
                                           "items_completed": index - 1, "items_total": len(selected)})
                    basename = "朋友圈_" + safe_basename(title, plan.exported_at)
                    group = self._export_moments_album(replace(plan, selected_ids=(identifier,)), root,
                                                       basename, title, cancel)
                    groups.append(group)
                    partial = self._moments_export_result(plan, groups, errors, stopped=False)
                    self._update_job(result=copy.deepcopy(partial), can_cancel=True)
                    self._detail_progress({"phase": "exporting", "stage": "moments-export-albums",
                                           "detail": "朋友圈相册已保存", "unit": "albums",
                                           "completed": index, "total": len(selected), "current_item": title,
                                           "items_completed": index, "items_total": len(selected)})
                except BaseException as error:
                    if isinstance(error, JobCancelled) or type(error).__name__ in {"SnapshotCancelled", "ExportCancelled"}:
                        if not groups:
                            raise
                        stopped = True
                        break
                    if not isinstance(error, Exception) or len(selected) == 1:
                        raise
                    errors.append({"id": identifier, "error": public_error(error)})
            if not groups:
                raise BackendError("export_failed", "所选相册均未能保存，请检查保存位置后重试。")
            result = self._moments_export_result(plan, groups, errors, stopped=stopped)
            self._finish_export_metadata(plan, result)
            if plan.watch and not cancel.is_set():
                self._watch_output = Path(groups[0]["output"])
                self._watch_plan = plan
                self._watch_result = copy.deepcopy(result)
                self._update_job(phase="watching", message=PHASE_MESSAGES["watching"], can_cancel=True, result=result)
                if self.demo:
                    while not cancel.wait(0.1):
                        pass
                else:
                    username = self._records["moments"][selected[0]]["username"]
                    self._moments(plan, cancel).run_export(username, self._watch_output, watch=True, stop_event=cancel)
                result = self._watch_result or result
                result["summary"] = "已停止自动补充，已保存的相册可以继续阅读"
            return result

    def _moments_export_result(self, plan, groups, errors, *, stopped):
        counts = {key: sum((group.get("counts") or {}).get(key, 0) for group in groups)
                  for key in ("albums", "posts", "media")}
        single = len(groups) == 1 and len(plan.selected_ids) == 1
        result = {"summary": f"已保存 {counts['albums']} 个相册、{counts['posts']} 条动态",
                  "counts": counts, "summary_metrics": _summary_metrics("moments", counts),
                  "domain": "moments", "format": "html", "scope": plan.scope,
                  "output": groups[0]["output"] if single else plan.output, "output_root": plan.output,
                  "html_path": groups[0]["html_path"], "groups": copy.deepcopy(groups), "errors": errors,
                  "account_id": plan.account_id, "time": plan.exported_at, "demo": self.demo,
                  "partial": bool(errors or stopped or any(group.get("partial") for group in groups)),
                  "cancelled": stopped}
        if stopped:
            result["summary"] += " · 已停止，完整保存的相册可以继续查看"
        elif errors:
            result["summary"] += f" · {len(errors)} 个相册未完成"
        return result

    def _export_moments_album(self, plan, root, basename, title, cancel):
        from chat_archive import _publish_directory
        token = uuid.uuid4().hex
        stage = self._owned_child(root, ".prepare-moments-" + token)
        journal = self._owned_child(root, ".publish-moments-" + token + ".json")
        candidate = basename
        ordinal = 1
        while self._owned_child(root, candidate).exists():
            ordinal += 1
            candidate = basename + f"_{ordinal:02d}"
        destination = self._owned_child(root, candidate)
        marker = {"layout": "single_album", "token": token, "account_id": plan.account_id,
                  "domain": "moments", "format": "html", "demo": self.demo}
        data = {"kind": "moments-single-export", "token": token, "state": "building",
                "account_id": plan.account_id, "demo": self.demo,
                "stage": stage.name, "destination": destination.name}
        stage.mkdir()
        try:
            _atomic_json(stage / PRODUCT_FILE, marker)
            _atomic_json(journal, data)
        except BaseException:
            (stage / PRODUCT_FILE).unlink(missing_ok=True)
            stage.rmdir()
            journal.unlink(missing_ok=True)
            raise
        committed = False
        try:
            self._update_job(phase="exporting", message="正在保存当前朋友圈相册")
            if self.demo:
                result = self._demo_export(plan, stage, cancel)
            else:
                identifier = plan.selected_ids[0]
                profile = self._records["moments"][identifier]
                report = self._moments(plan, cancel).run_export(profile["username"], stage, stop_event=cancel)
                if report.get("cancelled"):
                    raise JobCancelled()
                counts = {"albums": 1, **self._moments_counts(report)}
                result = {"summary": f"已保存 {counts['posts']} 条动态", "counts": counts,
                          "summary_metrics": _summary_metrics("moments", counts)}
            _check_cancel(cancel)
            result.update(marker)
            result.update(title=title, basename=destination.name, output=str(destination), path=str(destination),
                          product_path=str(destination), html_path=str(destination / "index.html"),
                          time=plan.exported_at, selected_ids=list(plan.selected_ids))
            _atomic_json(stage / PRODUCT_FILE, result)
            data["state"] = "prepared"
            _atomic_json(journal, data)
            self._update_job(phase="publishing", message="正在保存完整朋友圈目录", can_cancel=False)
            _check_cancel(cancel)
            _publish_directory(stage, destination)
            committed = True
            data["state"] = "committed"
            try:
                _atomic_json(journal, data)
                journal.unlink()
            except OSError:
                self._metadata_warning(result, "publish_cleanup_pending", "相册已保存，恢复记录将在下次导出时清理。")
            return result
        finally:
            if not committed:
                self._remove_moments_prepared(root, stage, token, plan.account_id, self.demo)
                journal.unlink(missing_ok=True)

    def _run_export_locked(self, plan, cancel, account_root, domains):
        results = []
        for domain in domains:
            subplan = replace(plan, domain=domain, scope="all", selected_ids=(), watch=False) if plan.domain == "full" else plan
            if domain == "moments":
                subplan = replace(subplan, analysis=False)
            try:
                _check_cancel(cancel)
                if domain not in self._accounts[plan.account_id]["domains"]:
                    results.append({"domain": domain, "state": "skipped", "summary": "本机来源不可用"})
                    continue
                result = self._export_product(subplan, account_root, cancel)
                results.append({"domain": domain, "state": "partial" if result.get("partial") else "succeeded", **result})
                pending_summary = (_full_result_summary(results, len(domains)) if plan.domain == "full"
                                   else {"summary": result["summary"], "summary_metrics": result.get("summary_metrics", [])})
                self._update_job(result={**pending_summary, "output": str(account_root),
                                         "html_path": self._account_entry(account_root, results),
                                         "domain_results": copy.deepcopy(results)})
            except Exception as error:
                if isinstance(error, JobCancelled) or type(error).__name__ in {"SnapshotCancelled", "ExportCancelled"}:
                    if any(r["state"] in {"succeeded", "partial"} for r in results):
                        return {**_full_result_summary(results, len(domains), stopped=True), "output": str(account_root),
                                "html_path": self._account_entry(account_root, results),
                                "domain_results": results, "demo": self.demo}
                    raise
                if plan.domain != "full":
                    raise
                results.append({"domain": domain, "state": "failed", "error": public_error(error)})
            self._update_job(can_cancel=True)
        successful = [r for r in results if r["state"] in {"succeeded", "partial"}]
        if not successful:
            raise BackendError("export_failed", "所选数据类型均未完成导出，原已发布归档已保留。")
        if plan.domain == "full":
            result = {**_full_result_summary(results, len(domains)),
                      "output": str(account_root), "html_path": self._account_entry(account_root, results),
                      "domain_results": results,
                      "partial": any(r["state"] != "succeeded" for r in results), "demo": self.demo}
            self._refresh_account_analysis(plan, account_root, cancel, result, always=True)
            self._finish_export_metadata(plan, result)
        else:
            result = {**successful[0], "demo": self.demo}
            self._refresh_account_analysis(plan, account_root, cancel, result)
            self._finish_export_metadata(plan, result, account_root)
        if plan.watch and not cancel.is_set():
            self._watch_output = Path(result["output"])
            self._watch_plan = plan
            self._watch_result = copy.deepcopy(result)
            self._update_job(phase="watching", message=PHASE_MESSAGES["watching"], can_cancel=True, result=result)
            if self.demo:
                while not cancel.wait(0.1):
                    pass
            else:
                records = self._records["moments"]
                profile = records[plan.selected_ids[0]]
                album = self._watch_output / "albums" / _identity(profile["username"])
                self._moments(plan, cancel).run_export(profile["username"], album, watch=True, stop_event=cancel)
            result = self._watch_result or result
            result["summary"] = "已停止自动补充，已保存的相册可以继续阅读"
        return result

    @staticmethod
    def _account_entry(root, results):
        entry = root / "index.html"
        if entry.is_file():
            return str(entry)
        return next((r["html_path"] for r in results if r.get("html_path") and Path(r["html_path"]).is_file()), "")

    def _finish_export_metadata(self, plan, result, root=None):
        # The product was already published. A history/index error must not
        # turn its real saved files into an apparent total export failure.
        try:
            self._record_export(plan, result)
        except Exception:
            self._metadata_warning(result, "history_write_failed", "归档已保存，最近导出记录未能更新。")
        if root is not None:
            try:
                self._write_account_page(root, plan.account_id)
            except Exception:
                self._metadata_warning(result, "archive_index_failed", "归档已保存，账号总目录未能更新；可直接打开此归档。")

    @staticmethod
    def _metadata_warning(result, code, message):
        result["partial"] = True
        warnings = result.setdefault("warnings", [])
        if not any(item["code"] == code for item in warnings):
            warnings.append({"code": code, "message": message})
        if "记录更新未完成" not in result["summary"]:
            result["summary"] += " · 部分记录更新未完成"

    def _refresh_account_analysis(self, plan, root, cancel, result, *, always=False):
        """Refresh an existing account dataset after its source products change."""
        if plan.domain == "moments":
            return
        if not always and not (root / "data").exists() and not (root / "analysis.html").exists():
            return
        aggregate_plan = replace(plan, domain="full", scope="all", selected_ids=(), watch=False)
        try:
            if plan.analysis:
                # Full is a compatibility interface. New Moments products have
                # no dataset; aggregate only existing valid per-domain datasets.
                # A Moments-only export must still succeed without inventing
                # analysis or deleting a historical aggregate.
                from analysis_export import AnalysisError, check_dataset
                has_dataset = False
                for name, (domain, _format) in PRODUCT_NAMES.items():
                    product = root / name
                    if not product.is_dir():
                        continue
                    try:
                        check_dataset(product, account_id=plan.account_id, domain=domain, demo=self.demo, cancel=cancel)
                    except AnalysisError:
                        _check_cancel(cancel)
                        continue
                    has_dataset = True
                    break
                if not has_dataset:
                    self._write_account_page(root, plan.account_id, include_analysis=False)
                    return
                analysis = self._build_analysis(aggregate_plan, root, cancel)
                if plan.domain == "full":
                    result.update(analysis)
                else:
                    result["account_analysis_path"] = analysis["analysis_path"]
                    result["account_data_path"] = analysis["data_path"]
                    self._record_export(aggregate_plan, {
                        "output": str(root), "html_path": str(root / "index.html"),
                        "summary": "账号汇总分析已更新", "time": _now(), "demo": self.demo, **analysis,
                    })
            else:
                self._drop_analysis(aggregate_plan, root)
            self._write_account_page(root, plan.account_id)
        except JobCancelled:
            result["account_analysis_stale"] = True
            result["summary"] += " · 汇总分析更新已取消，保留上次分析"
        except Exception:
            result["account_analysis_stale"] = True
            self._metadata_warning(result, "analysis_unavailable", "归档已保存，账号汇总分析未能更新；上次分析仍保留，各类型归档可以继续使用。")

    def _record_watch_report(self, report):
        plan, product = self._watch_plan, self._watch_output
        if plan is None or product is None:
            return
        counts = {"albums": 1, **self._moments_counts(report)}
        result = {**(self._watch_result or {}), "summary": f"已保存 {counts['posts']} 条动态，继续自动补充",
                  "counts": counts, "summary_metrics": _summary_metrics("moments", counts), "time": _now(), "demo": self.demo}
        for key in ("analysis_path", "data_path", "analysis", "account_analysis_path", "account_data_path"):
            result.pop(key, None)
        single_marker = _read_json(product / PRODUCT_FILE)
        if single_marker.get("layout") == "single_album":
            if result.get("groups"):
                result["groups"][0].update(counts=counts)
            try:
                _atomic_json(product / PRODUCT_FILE, {**single_marker, **result})
            except Exception:
                self._metadata_warning(result, "product_index_failed", "新动态已保存，相册记录未能更新。")
            self._finish_export_metadata(plan, result)
            self._watch_result = result
            self._update_job(phase="watching", message=PHASE_MESSAGES["watching"], can_cancel=True, result=result)
            return
        try:
            albums = _read_json(product / "albums.json", {"albums": {}})
            identifier = plan.selected_ids[0]
            profile = self._records["moments"][identifier]
            albums["albums"][identifier] = {"title": profile["nickname"],
                "path": "albums/" + _identity(profile["username"]) + "/index.html", "counts": self._moments_counts(report)}
            _atomic_json(product / "albums.json", albums)
            self._write_product_page(product, plan, [(r["title"], r["path"]) for r in albums["albums"].values()], result["summary"])
            _atomic_json(product / PRODUCT_FILE, result)
        except Exception:
            self._metadata_warning(result, "product_index_failed", "新动态已保存，相册汇总记录未能更新。")
        try:
            _atomic_json(product / PRODUCT_FILE, result)
        except Exception:
            self._metadata_warning(result, "product_index_failed", "新动态已保存，相册汇总记录未能更新。")
        self._finish_export_metadata(plan, result, product.parent)
        self._watch_result = result
        self._update_job(phase="watching", message=PHASE_MESSAGES["watching"], can_cancel=True, result=result)

    def _account_root(self, plan):
        output = Path(plan.output).resolve()
        root = output / ("演示归档_" if self.demo else "账号归档_") / _identity(plan.account_id)
        if root.resolve() != root or not root.resolve().is_relative_to(output):
            raise BackendError("unsafe_archive", "账号归档目录含外部引用，请选择新的保存位置。")
        root.mkdir(parents=True, exist_ok=True)
        owner_path = root / OWNER_FILE
        if owner_path.exists():
            owner = _read_json(owner_path)
            if owner.get("account_id") != plan.account_id or owner.get("demo") is not self.demo:
                raise BackendError("archive_owner_mismatch", "目标归档的账号绑定不符，请选择另一个保存位置。")
        elif any(root.iterdir()):
            raise BackendError("archive_owner_unknown", "目标目录已有来源未确认的内容，请选择新的保存位置。")
        else:
            _atomic_json(owner_path, {"version": 1, "account_id": plan.account_id,
                                      "binding_kind": "demo" if self.demo else "local_account_directory",
                                      "title": self._accounts[plan.account_id]["title"], "demo": self.demo})
        return root

    @contextmanager
    def _archive_lock(self, root, account_id):
        lock = root / ".desktop-write.lock"
        try:
            handle = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            from decrypt_service import _process_alive
            previous = _read_json(lock)
            pid = previous.get("pid")
            if not isinstance(pid, int) or pid <= 0 or _process_alive(pid):
                raise BackendError("archive_busy", "此归档正在由另一任务使用，请稍后重试。") from None
            lock.unlink()
            handle = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as stream:
                json.dump({"pid": os.getpid(), "account_id": account_id}, stream)
            yield
        finally:
            lock.unlink(missing_ok=True)

    @staticmethod
    def _owned_child(root, name):
        if not isinstance(name, str) or not name or Path(name).name != name or name in {".", ".."}:
            raise BackendError("invalid_publish_state", "归档恢复记录无效，请保留现场并检查归档。")
        path = root / name
        if path.is_symlink() or path.resolve() != path.absolute() or path.resolve().parent != root.resolve():
            raise BackendError("invalid_publish_state", "归档恢复路径不在当前归档内。")
        return path

    @classmethod
    def _remove_prepared(cls, root, path):
        checked = cls._owned_child(root, path.name)
        if not checked.name.startswith((".prepare-", ".previous-")):
            raise BackendError("invalid_publish_state", "拒绝清理不属于本次发布的目录。")
        if checked.exists():
            marker = _read_json(checked / PRODUCT_FILE)
            owner = _read_json(root / OWNER_FILE)
            owned_marker = (isinstance(marker.get("account_id"), str)
                            and marker["account_id"] == owner.get("account_id")
                            and (marker.get("domain"), marker.get("format")) in COMPAT_PRODUCT_NAMES.values()
                            and isinstance(owner.get("demo"), bool) and marker.get("demo") is owner["demo"])
            try:
                shutil.rmtree(checked)
            except OSError:
                # rmtree may remove the ownership marker before meeting an
                # in-use file. Preserve its already-validated contents so the
                # retained journal can safely retry cleanup on the next run.
                if owned_marker:
                    checked = cls._owned_child(root, path.name)
                    if checked.is_dir() and not (checked / PRODUCT_FILE).exists():
                        _atomic_json(checked / PRODUCT_FILE, marker)
                raise

    def _recover_products(self, root, account_id):
        for journal in root.glob(".publish-*.json"):
            data = _read_json(journal)
            if data.get("account_id") != account_id or journal.resolve() != journal:
                raise BackendError("invalid_publish_state", "归档恢复记录的账号不符。")
            destination = self._owned_child(root, data.get("destination"))
            stage = self._owned_child(root, data.get("stage"))
            backup = self._owned_child(root, data.get("backup"))
            product = COMPAT_PRODUCT_NAMES.get(destination.name)
            if (product is None or journal.name != ".publish-" + _identity(destination.name) + ".json"
                    or not re.fullmatch(r"\.prepare-[0-9a-f]{32}", stage.name)
                    or not re.fullmatch(r"\.previous-[0-9a-f]{32}", backup.name)):
                raise BackendError("invalid_publish_state", "归档恢复记录包含无效的产品目录。")
            for path in (destination, stage, backup):
                if path.exists():
                    marker = _read_json(path / PRODUCT_FILE)
                    if (not path.is_dir() or marker.get("account_id") != account_id
                            or (marker.get("domain"), marker.get("format")) != product):
                        raise BackendError("invalid_publish_state", "待恢复产品的账号或格式不符，请保留现场。")
            if backup.exists() and not destination.exists():
                backup.rename(destination)
            elif not destination.exists() and stage.exists():
                # No previous version: the interrupted preparation was never
                # published. Discard it, rather than invent a successful job.
                self._remove_prepared(root, stage)
            if backup.exists():
                self._remove_prepared(root, backup)
            if stage.exists():
                self._remove_prepared(root, stage)
            journal.unlink()

    def _copy_product(self, source, target, cancel):
        for directory, children, files in os.walk(source, followlinks=False):
            _check_cancel(cancel)
            directory = Path(directory)
            for child in children:
                if (directory / child).is_symlink():
                    raise BackendError("unsafe_archive", "已有归档含符号链接，请选择新的保存位置。")
            relative = directory.relative_to(source)
            (target / relative).mkdir(parents=True, exist_ok=True)
            for name in files:
                src = directory / name
                if src.is_symlink() or not src.resolve().is_relative_to(source.resolve()):
                    raise BackendError("unsafe_archive", "已有归档含外部文件引用，请选择新的保存位置。")
                dst = target / relative / name
                with src.open("rb") as reader, dst.open("wb") as writer:
                    while block := reader.read(1024 * 1024):
                        _check_cancel(cancel)
                        writer.write(block)
                shutil.copystat(src, dst)

    def _export_product(self, plan, root, cancel):
        if plan.domain == "moments":
            plan = replace(plan, analysis=False)
        if plan.domain not in self._records:
            self._run_read(replace(plan, action="read"), cancel)
        if plan.scope == "all" and not plan.selected_ids and plan.domain in SELECTABLE:
            plan = replace(plan, selected_ids=tuple(self._records[plan.domain]))
            if self._jobs[self._job_id]["domain"] == plan.domain:
                self._update_job(plan=plan.public())
        if plan.domain in ACTIVE_DOMAINS and not plan.selected_ids:
            raise BackendError("no_content", "当前范围没有可导出内容。")
        name = DOMAIN_TITLES[plan.domain] + ("-" + plan.format.upper() if plan.format != "html" else "")
        destination = self._owned_child(root, name)
        if destination.exists():
            previous = _read_json(destination / PRODUCT_FILE)
            if (previous.get("account_id") != plan.account_id or previous.get("domain") != plan.domain
                    or previous.get("format") != plan.format or previous.get("demo") is not self.demo):
                raise BackendError("archive_owner_unknown", "此数据类型目录的来源或格式不符，请选择新的保存位置。")
        stage = root / (".prepare-" + uuid.uuid4().hex)
        stage.mkdir()
        try:
            self._update_job(phase="preparing", message=PHASE_MESSAGES["preparing"], completed=0, total=0)
            if destination.exists():
                self._copy_product(destination, stage, cancel)
            self._write_product_page(stage, plan, [])
            self._update_job(phase="exporting", message=f"正在整理{DOMAIN_TITLES[plan.domain]}归档")
            result = self._demo_export(plan, stage, cancel) if self.demo else self._export_domain(plan, stage, cancel)
            if plan.analysis:
                analysis = self._build_analysis(plan, stage, cancel)
                result.update(analysis)
                self._add_analysis_navigation(stage)
            elif plan.domain != "moments":
                self._drop_analysis(plan, stage)
            _check_cancel(cancel)
            result = {**result, "domain": plan.domain, "format": plan.format,
                      "output": str(destination), "html_path": str(destination / "index.html") if plan.format == "html" else "",
                      "time": _now(), "account_id": plan.account_id, "demo": self.demo}
            if plan.analysis:
                result["analysis_path"] = str(destination / "analysis.html")
                result["data_path"] = str(destination / "data")
            _atomic_json(stage / PRODUCT_FILE, result)
            self._commit_product(plan, root, stage, destination, cancel)
            self._finish_export_metadata(plan, result, root)
            return result
        finally:
            if stage.exists():
                self._remove_prepared(root, stage)

    def _commit_product(self, plan, root, stage, destination, cancel):
        _check_cancel(cancel)
        self._update_job(phase="publishing", message=PHASE_MESSAGES["publishing"], can_cancel=False)
        backup = root / (".previous-" + uuid.uuid4().hex)
        journal = root / (".publish-" + _identity(destination.name) + ".json")
        _atomic_json(journal, {"account_id": plan.account_id, "destination": destination.name,
                              "stage": stage.name, "backup": backup.name})
        try:
            if destination.exists():
                destination.rename(backup)
            try:
                stage.rename(destination)
            except BaseException:
                if backup.exists() and not destination.exists():
                    backup.rename(destination)
                raise
        except BaseException:
            # Keep the journal if restoration itself failed, for the next
            # writer to recover while holding the account lock.
            if destination.exists():
                journal.unlink(missing_ok=True)
            raise
        if backup.exists():
            try:
                self._remove_prepared(root, backup)
            except OSError:
                return  # journal retains safe cleanup work for next launch
        journal.unlink(missing_ok=True)

    @staticmethod
    def _moments_counts(report):
        posts = report.get("posts") or []
        return {"posts": len(posts), "media": sum(len(p.get("media") or []) for p in posts)}

    def _export_domain(self, plan, stage, cancel):
        domain = plan.domain
        entries = []
        if domain == "moments":
            engine = self._moments(plan, cancel)
            previous = _read_json(stage / "albums.json", {"albums": {}}).get("albums", {})
            counts = {"albums": 0, "posts": 0, "media": 0}
            for ordinal, identifier in enumerate(plan.selected_ids, 1):
                _check_cancel(cancel)
                profile = self._records[domain][identifier]
                relative = "albums/" + _identity(profile["username"])
                report = engine.run_export(profile["username"], stage / relative, stop_event=cancel)
                if report.get("cancelled"):
                    raise JobCancelled()
                got = self._moments_counts(report)
                previous[identifier] = {"title": profile["nickname"], "path": relative + "/index.html", "counts": got}
                counts["albums"] += 1
                counts["posts"] += got["posts"]
                counts["media"] += got["media"]
                self._progress(ordinal, len(plan.selected_ids))
            _atomic_json(stage / "albums.json", {"albums": previous})
            entries = [(row["title"], row["path"]) for row in previous.values()]
            summary = f"本次保存 {counts['albums']} 个相册 · {counts['posts']} 条动态"
        elif domain == "chat":
            import chat_export
            shards = self._chat_sources(cancel)
            contact = self._snapshot("contact/contact.db", cancel, optional=True)
            avatars = self._snapshot("head_image/head_image.db", cancel, optional=True) if plan.format == "html" else None
            usernames = [self._records[domain][i]["username"] for i in plan.selected_ids]
            options = {"cancel": cancel, "usernames": usernames, "contact_snapshot": contact, "progress": self._progress}
            if plan.format == "html":
                report = chat_export.export_html(shards, stage / "聊天", avatar_db=avatars, **options)
                entries = [("阅读聊天记录", "聊天/index.html")]
            elif plan.format == "markdown":
                report = chat_export.export_markdown(shards, stage / "聊天", **options)
            else:
                report = chat_export.export_json(shards, stage / "聊天", **options)
            if plan.format != "html":
                manifest = _read_json(stage / "聊天" / "manifest.json")
                extension = "md" if plan.format == "markdown" else "json"
                entries = [(row.get("display_name") or "会话", "聊天/" + row["dir"] + "/messages." + extension)
                           for row in manifest.get("conversations", [])]
            counts = {"selected": len(usernames), **_counts(report)}
            summary = f"本次处理 {len(usernames)} 个会话 · 归档累计 {report['conversations']} 个会话、{report['messages']} 条消息"
        else:
            raise BackendError("invalid_domain", "当前只支持朋友圈和聊天记录。")
        result = {"summary": summary, "counts": counts, "summary_metrics": _summary_metrics(domain, counts)}
        if domain == "chat" and counts.get("decode_errors", 0):
            result["partial"] = True
            result["summary"] += f" · {counts['decode_errors']} 条消息正文无法解码，已保留错误标记"
            result["warnings"] = [{"code": "message_decode_error",
                "message": "部分消息正文无法解码；其余消息已保存，错误标记和恢复字节保留在来源 JSONL 中。"}]
        self._write_product_page(stage, plan, entries, result["summary"])
        return result

    def _write_product_page(self, stage, plan, entries, summary="正在准备本地归档"):
        import page_assets
        title = ("演示 · " if self.demo else "") + DOMAIN_TITLES[plan.domain]
        links = "".join(f'<p><a href="{html.escape(quote(path, safe="/"), quote=True)}">{html.escape(label)}</a></p>' for label, path in entries)
        analysis_navigation = self._analysis_navigation(stage) if plan.domain != "moments" else ""
        body = f'<p>{html.escape(summary)}</p>{links}{analysis_navigation}<p><a href="../index.html">返回账号归档</a></p>'
        if self.demo:
            body = "<p><strong>演示归档：全部内容均为合成数据，未连接微信。</strong></p>" + body
        _atomic_text(stage / "index.html", page_assets.page(title, body, current="home", root=stage,
                                                          prefix="", nav=False))

    @staticmethod
    def _analysis_navigation(root):
        if not (root / "analysis.html").is_file() or not (root / "data" / "dataset.json").is_file():
            return ""
        return ('<section class="report-head" data-analysis-entry><h2>查看与分析</h2>'
                '<p><a href="analysis.html">搜索记录、查看统计与筛选数据</a></p>'
                '<p><a href="data/archive.sqlite" download>SQLite 数据库</a> · '
                '<a href="data/schema.json">字段说明</a> · '
                '<a href="data/dataset.json">数据清单</a></p></section>')

    def _add_analysis_navigation(self, stage):
        page = stage / "index.html"
        text = page.read_text(encoding="utf-8")
        navigation = self._analysis_navigation(stage)
        if navigation and "data-analysis-entry" not in text:
            _atomic_text(page, text.replace("</main>", navigation + "</main>"))

    def _build_analysis(self, plan, root, cancel):
        from analysis_export import AnalysisCancelled, prepare_dataset
        from analysis_view import ExportCancelled, build_analysis_page
        self._recover_analysis(plan, root)
        self._update_job(phase="analysis", message=PHASE_MESSAGES["analysis"], completed=0, total=0)
        prepared_view = self._owned_child(root, ".analysis-view-prepare-" + uuid.uuid4().hex + ".html")
        try:
            with prepare_dataset(root, account_id=plan.account_id, domain=plan.domain, cancel=cancel, demo=self.demo) as (data, stage):
                build_analysis_page(root, data, cancel=cancel, demo=self.demo,
                                    data_directory=stage, output_path=prepared_view)
                self._publish_analysis(plan, root, stage, prepared_view, cancel)
        except (AnalysisCancelled, ExportCancelled):
            raise JobCancelled() from None
        finally:
            if prepared_view.exists():
                self._owned_child(root, prepared_view.name).unlink()
        return {"analysis_path": str(root / "analysis.html"), "data_path": str(root / "data"),
                "analysis": {"schema_version": data["schema_version"], "counts": data["counts"],
                             "coverage": data["coverage"], "source_warnings": data.get("source_warnings", [])}}

    @classmethod
    def _owned_analysis_page(cls, root, path):
        checked = cls._owned_child(root, path.name)
        if checked.exists() and (not checked.is_file() or "analysis-meta" not in checked.read_text(encoding="utf-8")):
            raise BackendError("unsafe_archive", "已有分析页面来源未确认，请保留归档并选择新的保存位置。")
        return checked

    def _remove_analysis_data(self, plan, root, path):
        from analysis_export import _owned_metadata
        checked = self._owned_child(root, path.name)
        if checked.name != "data" and not re.fullmatch(r"\.analysis-(?:prepare|previous)-[0-9a-f]{32}", checked.name):
            raise BackendError("invalid_publish_state", "分析恢复目录名称无效，已保留现场。")
        if checked.exists():
            metadata = _owned_metadata(root, checked, account_id=plan.account_id, domain=plan.domain, demo=self.demo)
            try:
                shutil.rmtree(checked)
            except OSError:
                if checked.is_dir() and checked.resolve() == checked and not (checked / "dataset.json").exists():
                    _atomic_json(checked / "dataset.json", metadata)
                raise

    def _publish_analysis(self, plan, root, stage, prepared_view, cancel):
        """Publish the data and its embedded view as one recoverable update."""
        from analysis_export import _owned_metadata
        destination = self._owned_child(root, "data")
        view = self._owned_analysis_page(root, root / "analysis.html")
        if destination.exists():
            _owned_metadata(root, destination, account_id=plan.account_id, domain=plan.domain, demo=self.demo)
        _check_cancel(cancel)
        self._update_job(phase="publishing", message=PHASE_MESSAGES["publishing"], can_cancel=False)
        token = prepared_view.stem[-32:]
        backup = self._owned_child(root, ".analysis-previous-" + token)
        view_backup = self._owned_child(root, ".analysis-view-previous-" + token + ".html")
        journal = self._owned_child(root, ".analysis-publish.json")
        state = {"version": 1, "account_id": plan.account_id, "domain": plan.domain, "demo": self.demo,
                 "token": token, "data_stage": stage.name, "data_backup": backup.name,
                 "view_stage": prepared_view.name, "view_backup": view_backup.name,
                 "had_data": destination.exists(), "had_view": view.exists(), "state": "preparing",
                 "rollback_data_digest": hashlib.sha256((destination / "dataset.json").read_bytes()).hexdigest() if destination.exists() else None,
                 "rollback_view_digest": hashlib.sha256(view.read_bytes()).hexdigest() if view.exists() else None}
        _atomic_json(journal, state)
        try:
            if destination.exists():
                destination.rename(backup)
            if view.exists():
                view.rename(view_backup)
            stage.rename(destination)
            prepared_view.rename(view)
            _atomic_json(journal, {**state, "state": "committed"})
        except BaseException:
            try:
                self._recover_analysis(plan, root, inside_writer=True)
            except Exception as error:
                raise BackendError("analysis_restore_required", "分析替换受到文件占用或磁盘错误阻止；旧数据与页面保留在分析备份中，请保留现场后重试。") from error
            raise
        try:
            self._recover_analysis(plan, root, inside_writer=True)
        except Exception:
            # Both current files are published. A retained backup/journal can be
            # cleaned on the next write without claiming this update failed.
            pass

    def _recover_analysis(self, plan, root, *, inside_writer=False):
        from analysis_export import _owned_metadata
        journal = self._owned_child(root, ".analysis-publish.json")
        if not journal.exists():
            return
        value = _read_json(journal)
        token = value.get("token", "")
        if (value.get("version") != 1 or value.get("account_id") != plan.account_id
                or value.get("domain") != plan.domain or value.get("demo") is not self.demo
                or not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{32}", token)
                or value.get("state") not in {"preparing", "committed", "rolled_back"}
                or type(value.get("had_data")) is not bool or type(value.get("had_view")) is not bool):
            raise BackendError("invalid_publish_state", "分析恢复记录的归属或状态无效，请保留现场。")
        stage = self._owned_child(root, value.get("data_stage"))
        backup = self._owned_child(root, value.get("data_backup"))
        prepared_view = self._owned_child(root, value.get("view_stage"))
        view_backup = self._owned_child(root, value.get("view_backup"))
        if (not re.fullmatch(r"\.analysis-prepare-[0-9a-f]{32}", stage.name)
                or backup.name != ".analysis-previous-" + token
                or prepared_view.name != ".analysis-view-prepare-" + token + ".html"
                or view_backup.name != ".analysis-view-previous-" + token + ".html"):
            raise BackendError("invalid_publish_state", "分析恢复路径名称无效，请保留现场。")
        destination, view = self._owned_child(root, "data"), self._owned_child(root, "analysis.html")
        lock = self._owned_child(root, ".analysis-write.lock")
        lock_value = _read_json(lock) if lock.exists() else None
        if lock_value is not None:
            pid = lock_value.get("pid")
            if (lock_value.get("account_id") != plan.account_id or lock_value.get("domain") != plan.domain
                    or lock_value.get("token") != stage.name[-32:] or type(pid) is not int or pid <= 0):
                raise BackendError("invalid_publish_state", "分析写入锁与恢复记录不符，请保留现场。")
            from decrypt_service import _process_alive
            if (inside_writer and pid != os.getpid()) or (not inside_writer and _process_alive(pid)):
                raise BackendError("dataset_busy", "此归档的分析数据仍由另一个任务使用，请稍后重试。")
        for path in (destination, backup, stage):
            if path.exists():
                _owned_metadata(root, path, account_id=plan.account_id, domain=plan.domain, demo=self.demo)
        for path in (view, view_backup, prepared_view):
            self._owned_analysis_page(root, path)
        if value["state"] == "preparing":
            # New journals already identify the old pair before publication.
            # Older interrupted journals are upgraded while their prepared
            # files still distinguish untouched current files from new files.
            if "rollback_data_digest" not in value and "rollback_view_digest" not in value:
                previous_data = backup if backup.exists() else destination if stage.exists() else None
                previous_view = view_backup if view_backup.exists() else view if prepared_view.exists() else None
                if value["had_data"] and (previous_data is None or not previous_data.is_dir()):
                    raise BackendError("invalid_publish_state", "旧分析数据的恢复位置无法确认，请保留现有数据与备份。")
                if value["had_view"] and (previous_view is None or not previous_view.is_file()):
                    raise BackendError("invalid_publish_state", "旧分析页面的恢复位置无法确认，请保留现有页面与备份。")
                value = {**value,
                    "rollback_data_digest": hashlib.sha256((previous_data / "dataset.json").read_bytes()).hexdigest() if value["had_data"] else None,
                    "rollback_view_digest": hashlib.sha256(previous_view.read_bytes()).hexdigest() if value["had_view"] else None}
                _atomic_json(journal, value)
            for key, had in (("rollback_data_digest", value["had_data"]), ("rollback_view_digest", value["had_view"])):
                digest = value.get(key)
                if (had and (not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest))) or (not had and digest is not None):
                    raise BackendError("invalid_publish_state", "分析恢复记录的旧文件摘要无效，请保留现场。")
            if value["had_data"]:
                previous_data = backup if backup.exists() else destination
                if (not previous_data.is_dir() or hashlib.sha256((previous_data / "dataset.json").read_bytes()).hexdigest() != value["rollback_data_digest"]):
                    raise BackendError("invalid_publish_state", "待恢复数据与旧分析摘要不符，请保留数据与备份。")
            elif backup.exists():
                raise BackendError("invalid_publish_state", "分析恢复出现未登记的旧数据，请保留现场。")
            if value["had_view"]:
                previous_view = view_backup if view_backup.exists() else view
                if not previous_view.is_file() or hashlib.sha256(previous_view.read_bytes()).hexdigest() != value["rollback_view_digest"]:
                    raise BackendError("invalid_publish_state", "待恢复页面与旧分析摘要不符，请保留页面与备份。")
            elif view_backup.exists():
                raise BackendError("invalid_publish_state", "分析恢复出现未登记的旧页面，请保留现场。")
            if "rollback_started" in value and type(value["rollback_started"]) is not bool:
                raise BackendError("invalid_publish_state", "分析恢复进度无效，请保留现场。")
            if not value.get("rollback_started"):
                value = {**value, "rollback_started": True}
                _atomic_json(journal, value)
            if backup.exists():
                self._remove_analysis_data(plan, root, destination)
                backup.rename(destination)
            elif not value["had_data"]:
                self._remove_analysis_data(plan, root, destination)
            if view_backup.exists():
                self._owned_analysis_page(root, view).unlink(missing_ok=True)
                view_backup.rename(view)
            elif not value["had_view"]:
                self._owned_analysis_page(root, view).unlink(missing_ok=True)
            value = {**value, "state": "rolled_back"}
            _atomic_json(journal, value)
        elif value["state"] == "committed" and (not destination.is_dir() or not view.is_file()):
            raise BackendError("invalid_publish_state", "分析发布记录与现有文件不符，请保留现场。")
        for path in (stage, backup):
            self._remove_analysis_data(plan, root, path)
        for path in (prepared_view, view_backup):
            self._owned_analysis_page(root, path).unlink(missing_ok=True)
        journal.unlink()
        if lock_value is not None and not inside_writer and _read_json(lock).get("token") == lock_value["token"]:
            lock.unlink(missing_ok=True)

    def _drop_analysis(self, plan, root):
        from analysis_export import _owned_metadata
        data = self._owned_child(root, "data")
        analysis = self._owned_analysis_page(root, root / "analysis.html")
        if data.exists():
            _owned_metadata(root, data, account_id=plan.account_id, domain=plan.domain, demo=self.demo)
            self._remove_analysis_data(plan, root, data)
        if analysis.exists():
            analysis.unlink()
        entry = self._owned_child(root, "index.html")
        if entry.is_file():
            text = entry.read_text(encoding="utf-8")
            clean = re.sub(r"<section\b[^>]*\bdata-analysis-entry\b[^>]*>.*?</section>", "", text, flags=re.S)
            if clean != text:
                _atomic_text(entry, clean)

    def _write_account_page(self, root, account_id, *, include_analysis=True):
        import page_assets
        entries = []
        for child in sorted(root.iterdir()):
            if child.is_dir() and not child.name.startswith("."):
                item = _read_json(child / PRODUCT_FILE)
                if (item.get("account_id") == account_id
                        and PRODUCT_NAMES.get(child.name) == (item.get("domain"), item.get("format"))):
                    entries.append((child.name, item.get("summary", ""), child.name + "/index.html"))
        body = "".join(f'<p><a href="{html.escape(quote(path, safe="/"), quote=True)}">{html.escape(title)}</a><br>{html.escape(summary)}</p>' for title, summary, path in entries)
        if include_analysis:
            body += self._analysis_navigation(root)
        title = self._accounts[account_id]["title"] + " · 本地归档"
        if self.demo:
            body = "<p><strong>合成演示数据，未连接微信。</strong></p>" + body
        _atomic_text(root / "index.html", page_assets.page(title, body, current="home", root=root,
                                                         prefix="", nav=False))

    def _record_export(self, plan, result):
        with self._lock:
            record = {"time": result.get("time", _now()), "output": result["output"],
                      "html_path": result.get("html_path", ""), "counts": result.get("summary", ""),
                      "format": result.get("format", getattr(plan, "format", "html")), "demo": self.demo,
                      "analysis_path": result.get("analysis_path", ""), "data_path": result.get("data_path", "")}
            records = self.settings.setdefault("last_exports", {})
            key = f"{plan.account_path if plan.account_path else plan.account_id}|{plan.domain}"
            records[key] = record
            _atomic_json(self.settings_path, self.settings)

    def _last_exports(self, account):
        if not account:
            return {}
        key = account["path"] or account["id"]
        records = self.settings.get("last_exports", {})
        return {name: {"time": row.get("time", ""), "output": row.get("output", ""),
                       "summary": row.get("counts", ""), "format": row.get("format", "")}
                for name in DOMAIN_TITLES if isinstance((row := records.get(f"{key}|{name}")), dict)}

    def open_archive_info(self, params=None):
        params = params or {}
        if params.get("domain", "full") not in DOMAIN_TITLES:
            raise BackendError("invalid_domain", "当前只支持朋友圈、聊天记录和全部归档。")
        record = None
        with self._lock:
            identifier = self._captured_account_id(params)
            if params.get("job_id"):
                job = self._jobs.get(params["job_id"], {})
                if "account_id" in params and job and job.get("account_id") != identifier:
                    raise BackendError("stale_account", "此归档结果属于另一账号，请在对应账号下重新打开。")
                record = job.get("result")
            else:
                account = self._accounts.get(identifier)
                if account:
                    key = account["path"] or account["id"]
                    record = self.settings.get("last_exports", {}).get(f"{key}|{params.get('domain', 'full')}")
            if not isinstance(record, dict) or not record.get("output"):
                return {"exists": False, "path": "", "html_path": "", "demo": self.demo}
            path = Path(record["output"]).resolve()
            declared = record.get("html_path")
            entry = (Path(declared).resolve() if declared else path / "index.html") if str(record.get("format", "html")).lower() in {"html", ""} else None
            if entry is not None and (not entry.is_relative_to(path) or not entry.is_file()):
                entry = None
            analysis_path = path / "analysis.html"
            data_path = path / "data"
            metadata = _read_json(data_path / "dataset.json")
            from analysis_export import DATASET_KIND
            valid_data = bool(record.get("data_path") and data_path.is_dir() and data_path.resolve() == data_path
                              and metadata.get("kind") == DATASET_KIND and metadata.get("account_id") == identifier
                              and metadata.get("demo") is self.demo)
            record_domain = job.get("domain") if params.get("job_id") else params.get("domain", "full")
            if record_domain == "moments":
                valid_data = False
            valid_analysis = bool(valid_data and record.get("analysis_path") and analysis_path.is_file()
                                  and analysis_path.resolve() == analysis_path)
            return {"exists": path.is_dir(), "path": str(path), "html_path": str(entry) if entry else "",
                    "analysis_path": str(analysis_path) if valid_analysis else "", "data_path": str(data_path) if valid_data else "",
                    "format": record.get("format", ""), "demo": bool(record.get("demo", self.demo))}

    def _close_session(self):
        with self._lock:
            engine, service = self._engine, self._service
            session_root = self._service_root
            self._service_root = None
            self._engine = self._service = None
            self._binding = None
            self._generation += 1
            self._items.clear()
            self._records.clear()
        try:
            self._close_chat_session()
        finally:
            try:
                self._close_moments_session()
            finally:
                self._close_source_resources(engine, service, session_root)

    def _close_source_resources(self, engine, service, session_root):
        try:
            if engine is not None:
                engine.disconnect()
        finally:
            try:
                if service is not None:
                    service.close()
            finally:
                if session_root is not None:
                    self._remove_service_session(session_root)

    def disconnect(self, _params=None):
        with self._lock:
            self._require_idle()
            self._close_session()
            self._items.clear()
            self._records.clear()
            return self.status()

    def shutdown(self, _params=None):
        with self._lock:
            self._closed = True
            self._cancel.set()
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join()
        self._close_session()
        with self._lock:
            self._items.clear()
            self._records.clear()
        return {"closed": True}

    @staticmethod
    def _demo_pause(cancel):
        if cancel.wait(0.12):
            raise JobCancelled()

    def _demo_items(self, domain):
        items, records = [], {}
        names = {"moments": ("林间日常", "周末手记", "远方来信", "散步的人", "光影收藏"),
                 "chat": ("家人群", "周末出游", "小林", "项目讨论", "读书会", "阿青")}
        if domain not in names:
            raise BackendError("invalid_domain", "当前只支持朋友圈和聊天记录。")
        names = names[domain]
        for index in range(36 if domain == "chat" else len(names)):
            identifier = f"demo:{domain}:{index}"
            name = names[index % len(names)] + (f" {index // len(names) + 1}" if index >= len(names) else "")
            kind = "group" if domain == "chat" and index % 3 == 0 else {"moments": "album", "chat": "direct"}[domain]
            count = {"posts": 12 + index * 7, "media": 24 + index * 3} if domain == "moments" else {"messages": 120 + index * 29}
            row = {"id": identifier, "title": "演示 · " + name, "subtitle": "2026-11-05 · 合成示例", "counts": count, "kind": kind,
                   "timestamp": 1793836800 + index * 3600, "demo": True}
            items.append(row)
            records[identifier] = {"username": identifier, "nickname": row["title"]}
        return items, records

    def _demo_export(self, plan, stage, cancel):
        items = self._items[plan.domain]
        if plan.domain in SELECTABLE:
            wanted = set(plan.selected_ids)
            items = [row for row in items if row["id"] in wanted]
        for ordinal in range(1, 6):
            self._demo_pause(cancel)
            self._progress(ordinal, 5)
        previous = _read_json(stage / "demo-data.json")
        if previous and (previous.get("demo") is not True or previous.get("domain") != plan.domain):
            raise BackendError("invalid_demo_source", "已有演示来源标记不符，请选择新的演示保存位置。")
        merged = {row["id"]: row for row in previous.get("items", [])}
        merged.update({row["id"]: row for row in items})
        payload = {"demo": True, "note": "全部为合成演示数据，未连接微信；分析按实际合成样本统计，列表数量仅用于演示界面。",
                   "domain": plan.domain, "items": list(merged.values())}
        selected = {item["id"] for item in items}
        rows = [row for row in previous.get("records", []) if row.get("container_id") not in selected]
        replaced_ids = {row["id"] for row in previous.get("records", []) if row.get("container_id") in selected}
        interactions = [row for row in previous.get("interactions", []) if row.get("record_id") not in replaced_ids]
        per_item = {"chat": 3, "moments": 2}[plan.domain]
        for item in items:
            for ordinal in range(per_item):
                identifier = item["id"] + ":record:" + str(ordinal)
                stamp = _timestamp(item.get("timestamp")) + ordinal * 1800
                content = ("合成记录 · " + item["title"] + f" · {ordinal + 1}\n"
                           "讨论周末安排与阅读笔记。这条内容用于演示全文搜索、日期筛选和数据分析。")
                row = {"id": identifier, "container_id": item["id"], "title": item["title"],
                       "sender_username": "demo-me" if ordinal % 2 else "demo:contacts:0",
                       "sender": "演示 · 我" if ordinal % 2 else "演示 · 小林",
                       "time": stamp, "kind": "text", "content": content, "summary": content.splitlines()[0],
                       "sort_seq": str(ordinal), "parse_status": "ok"}
                rows.append(row)
                if plan.domain == "moments":
                    interactions.extend([
                        {"record_id": identifier, "id": identifier + ":comment", "kind": "comment",
                         "username": "demo:contacts:1", "nickname": "演示 · 阿青", "content": "合成评论：周末见。", "create_time": stamp + 60},
                        {"record_id": identifier, "id": identifier + ":like", "kind": "like",
                         "username": "demo-me", "nickname": "演示 · 我", "content": ""},
                    ])
        payload.update(records=rows, interactions=interactions)
        _atomic_json(stage / "demo-data.json", payload)
        if plan.format == "markdown":
            _atomic_text(stage / "演示归档.md", "# 演示归档\n\n全部内容为合成数据。\n\n" + "\n\n".join(
                "## " + row["title"] + "\n\n" + row["content"] for row in payload.get("records", [])))
        if plan.domain == "moments":
            selected = {item["id"] for item in items}
            saved_rows = [row for row in payload["records"] if row["container_id"] in selected]
            counts = {"albums": len(items), "posts": len(saved_rows),
                      "media": sum(len(row.get("media") or []) for row in saved_rows)}
            summary = f"本次保存 {counts['albums']} 个相册、{counts['posts']} 条动态"
        elif plan.domain == "chat":
            counts = {"selected": len(items), "conversations": len(payload["items"]),
                      "messages": len(payload["records"]), "decode_errors": 0}
            summary = f"本次处理 {len(items)} 个会话 · 归档累计 {counts['conversations']} 个会话、{counts['messages']} 条消息"
        else:
            raise BackendError("invalid_domain", "当前只支持朋友圈和聊天记录。")
        summary = "演示完成 · " + summary
        self._write_product_page(stage, plan, [("查看合成数据", "demo-data.json")], summary)
        counts = {"items": len(items), "records": len(payload.get("records", [])), **counts}
        return {"summary": summary, "counts": counts, "summary_metrics": _summary_metrics(plan.domain, counts), "demo": True}
