"""Bounded, connection-scoped Moments reading and explicit thumbnail loading."""
from __future__ import annotations

from collections import OrderedDict, deque
from contextlib import closing
from dataclasses import dataclass, field
import base64
import copy
import datetime as dt
import hashlib
import hmac
import io
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import stat
import threading
import time
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
import uuid
import warnings

from PIL import Image, ImageDraw, ImageOps, UnidentifiedImageError

from batch_sns_export import TENCENT_CDN, cdn_url, decrypt, file_type, parse_post
from desktop_chat import _marked_directory, _plain_tree
from sns_snapshot import SnapshotCancelled, check_cancel


MAX_PAGE_ITEMS = 50
MAX_PAGE_BYTES = 512 * 1024
MAX_QUERY_CHARS = 512
MAX_MONTH_ITEMS = 2400
MAX_TEXT_CHARS = 12000
MAX_NAME_CHARS = 512
MAX_MEDIA_ITEMS = 9
MAX_LIKES = 50
MAX_COMMENTS = 30
MAX_INTERACTION_BYTES = 32 * 1024
MAX_ASSET_CHARS = 65536
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_IMAGE_DIMENSION = 8192
MAX_IMAGE_PIXELS = 16 * 1024 * 1024
MAX_PNG_BYTES = 2 * 1024 * 1024
MAX_PREVIEW_DIMENSION = 1280
MAX_PENDING = 8
MAX_CACHE_ITEMS = 32
MAX_CACHE_BYTES = 32 * 1024 * 1024
REMOTE_SECONDS = 15
SOCKET_SECONDS = 5
REVISION_KIND = "moments-desktop-preview-revision"
TIMEZONE = dt.timezone(dt.timedelta(hours=8))


def _error(code, message):
    from desktop_backend import BackendError
    raise BackendError(code, message)


def _integer(value, name, minimum=0, maximum=2 ** 63 - 1):
    if type(value) is not int or not minimum <= value <= maximum:
        _error("invalid_params", name + "参数无效。")
    return value


def _text(value, name, maximum=512):
    if not isinstance(value, str) or not value or len(value) > maximum:
        _error("invalid_params", name + "参数无效。")
    try:
        value.encode("utf-8")
    except UnicodeError:
        _error("invalid_params", name + "必须使用有效文字。")
    return value


def _clip(value, maximum=MAX_NAME_CHARS):
    return value[:maximum] if isinstance(value, str) else ""


def _wire_size(value):
    return len(json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8"))


def _timestamp(value):
    try:
        return int(dt.datetime.strptime(value, "%Y-%m-%d %H:%M:%S").replace(tzinfo=TIMEZONE).timestamp())
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _post_date(timestamp):
    if type(timestamp) is not int or timestamp <= 0:
        return None
    try:
        return dt.datetime.fromtimestamp(timestamp, TIMEZONE).date().isoformat()
    except (ValueError, OverflowError, OSError):
        return None


def _moments_filters(params):
    query = params.get("query", "")
    if not isinstance(query, str) or len(query) > MAX_QUERY_CHARS:
        _error("invalid_params", "动态关键词参数无效。")
    try:
        query.encode("utf-8")
    except UnicodeError:
        _error("invalid_params", "动态关键词必须使用有效文字。")
    dates = []
    for name in ("date_from", "date_to"):
        date = params.get(name)
        if date is not None:
            try:
                if not isinstance(date, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", date):
                    raise ValueError()
                dt.date.fromisoformat(date)
            except ValueError:
                _error("invalid_params", "请选择有效的朋友圈阅读日期。")
        dates.append(date)
    if dates[0] is not None and dates[1] is not None and dates[0] > dates[1]:
        _error("invalid_params", "开始日期不能晚于结束日期。")
    return {"query": query.strip(), "date_from": dates[0], "date_to": dates[1]}


def _moments_clause(album_id, filters):
    clauses, parameters = ["album_id=?"], [album_id]
    if filters["query"]:
        clauses.append("instr(search_text,?)>0")
        parameters.append(filters["query"].casefold())
    for name, operator in (("date_from", ">="), ("date_to", "<=")):
        if filters[name] is not None:
            clauses.append("post_date" + operator + "?")
            parameters.append(filters[name])
    return " AND ".join(clauses), parameters


def _safe_link(value):
    if not isinstance(value, str) or len(value) > 8192 or re.search(r"[\x00-\x20\x7f]", value):
        return ""
    try:
        parsed = urlsplit(value)
        return value if parsed.scheme in {"http", "https"} and parsed.hostname and not parsed.username and not parsed.password else ""
    except ValueError:
        return ""


def _checked_cdn(value):
    if not isinstance(value, str) or len(value) > 8192 or re.search(r"[\x00-\x20\x7f]", value):
        _error("preview_url_invalid", "此缩略图地址不受支持。")
    try:
        parsed = urlsplit(value)
        host = (parsed.hostname or "").lower()
        valid = (parsed.scheme == "https" and parsed.username is None and parsed.password is None
                 and parsed.port in {None, 443} and not parsed.fragment
                 and any(host == suffix or host.endswith("." + suffix) for suffix in TENCENT_CDN))
    except ValueError:
        valid = False
    if not valid:
        _error("preview_url_invalid", "此缩略图地址不受支持。")
    return value


def _thumb_url(media):
    try:
        if not media.get("thumb"):
            return None
        return _checked_cdn(cdn_url(media["thumb"], media.get("thumb_attributes", {})))
    except Exception:
        return None


class _ThumbnailRedirects(HTTPRedirectHandler):
    def __init__(self, cancel=None):
        super().__init__()
        self.redirects = 0
        self.cancel = cancel

    def redirect_request(self, request, response, code, message, headers, newurl):
        check_cancel(self.cancel)
        self.redirects += 1
        if self.redirects > 3:
            _error("preview_redirect_limit", "缩略图跳转次数过多。")
        target = _checked_cdn(urljoin(request.full_url, newurl))
        if self.cancel is not None and self.cancel.deadline is not None:
            request.timeout = min(SOCKET_SECONDS, max(0.001, self.cancel.deadline - time.monotonic()))
        return super().redirect_request(request, response, code, message, headers, target)


class _AssetCancel:
    def __init__(self, stopped, deadline=None):
        self.stopped, self.deadline = stopped, deadline

    def is_set(self):
        return self.stopped.is_set() or (self.deadline is not None and time.monotonic() >= self.deadline)


def _read_local(path, root, cancel, maximum=MAX_IMAGE_BYTES):
    path, root = Path(path).absolute(), Path(root).absolute()
    if path.resolve() != path or root.resolve() != root or not path.is_relative_to(root):
        _error("preview_path_invalid", "本机图片路径未通过校验。")
    before = path.stat()
    if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= maximum:
        _error("preview_image_limit", "本机图片超过预览限制或暂不可读取。")
    data = bytearray()
    with path.open("rb") as stream:
        while chunk := stream.read(256 * 1024):
            check_cancel(cancel)
            data.extend(chunk)
            if len(data) > maximum:
                _error("preview_image_limit", "本机图片超过预览限制。")
    after = path.stat()
    if (before.st_size, before.st_mtime_ns, before.st_ino) != (after.st_size, after.st_mtime_ns, after.st_ino) or len(data) != before.st_size:
        _error("preview_source_changed", "本机图片已变化，请重试。")
    return bytes(data)


def _read_json(path, maximum=MAX_IMAGE_BYTES):
    try:
        data = _read_local(path, Path(path).parent, None, maximum)
        value = json.loads(data)
        return value if isinstance(value, dict) else {}
    except Exception:
        return {}


def _png(data, dimension, cancel):
    if not isinstance(data, bytes) or not 0 < len(data) <= MAX_IMAGE_BYTES:
        _error("preview_image_limit", "图片超过预览限制。")
    check_cancel(cancel)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as original:
                if (original.format not in {"PNG", "JPEG", "GIF", "WEBP", "BMP"}
                        or original.width > MAX_IMAGE_DIMENSION or original.height > MAX_IMAGE_DIMENSION
                        or original.width * original.height > MAX_IMAGE_PIXELS):
                    _error("preview_image_limit", "图片尺寸超过预览限制。")
                original.seek(0)
                image = ImageOps.exif_transpose(original).convert("RGBA")
                image.info.clear()
                image.thumbnail((dimension, dimension), Image.Resampling.LANCZOS)
                while True:
                    check_cancel(cancel)
                    output = io.BytesIO()
                    image.save(output, format="PNG")
                    encoded = output.getvalue()
                    check_cancel(cancel)
                    if len(encoded) <= MAX_PNG_BYTES:
                        return encoded, image.width, image.height
                    if min(image.size) < 128:
                        _error("preview_image_limit", "图片超过预览限制。")
                    image.thumbnail((max(1, image.width * 3 // 4), max(1, image.height * 3 // 4)), Image.Resampling.LANCZOS)
    except (UnidentifiedImageError, Image.DecompressionBombError, Image.DecompressionBombWarning, OSError, SyntaxError, ValueError):
        _error("preview_image_invalid", "本机图片暂时无法预览。")


def _synthetic_png(identifier, avatar=False):
    """生成演示模式用的柔和莫兰迪抽象几何占位图（零人形剪影）。"""
    digest = hashlib.sha256(identifier.encode()).digest()
    if avatar:
        palettes = (
            ((232, 234, 239), (186, 193, 206), (112, 122, 138)),
            ((239, 236, 231), (206, 198, 186), (132, 122, 108)),
            ((230, 236, 242), (184, 198, 214), (104, 124, 146)),
            ((236, 236, 237), (196, 198, 204), (118, 122, 130)),
            ((239, 235, 240), (204, 194, 208), (128, 114, 134)),
        )
        bg, soft, tone = palettes[digest[0] % len(palettes)]
        image = Image.new("RGB", (256, 256), bg)
        draw = ImageDraw.Draw(image)
        draw.rounded_rectangle((36, 36, 220, 220), radius=48, fill=soft)
        draw.rounded_rectangle((74, 74, 182, 182), radius=30, fill=tone)
    else:
        image = Image.new("RGB", (720, 480), (235, 236, 240))
        draw = ImageDraw.Draw(image)
        top = (212 + digest[3] % 22, 218 + digest[4] % 18, 226 + digest[5] % 16)
        bot = (176 + digest[1] % 24, 184 + digest[2] % 22, 196 + digest[0] % 20)
        for y in range(480):
            t = y / 479
            col = (
                int(top[0] * (1 - t) + bot[0] * t),
                int(top[1] * (1 - t) + bot[1] * t),
                int(top[2] * (1 - t) + bot[2] * t),
            )
            draw.line([(0, y), (720, y)], fill=col)
        draw.rounded_rectangle((48, 360, 320, 424), radius=14, fill=(248, 249, 250))
        draw.text((68, 386), "SYNTHETIC PREVIEW", fill=(78, 84, 96))
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


@dataclass
class _Asset:
    album_id: str
    asset_id: str
    reference: dict
    allow_remote: bool
    status: str = "loading"
    reason: str = "正在读取本机缩略图"
    asset: dict | None = None
    text: str = ""
    deadline: float | None = None


@dataclass
class _Revision:
    root: Path
    binding: dict
    read_at: str
    albums: dict
    records: dict
    source: Path | None
    source_root: Path | None
    account_root: Path | None
    archive_paths: tuple
    synthetic: bool
    secret: bytes = field(default_factory=lambda: secrets.token_bytes(32))
    prepared: dict = field(default_factory=dict)
    lock: object = field(default_factory=threading.RLock)
    stopped: object = field(default_factory=threading.Event)
    wake: object = field(default_factory=threading.Event)
    queue: object = field(default_factory=deque)
    assets: object = field(default_factory=OrderedDict)
    thread: object = None

    @property
    def database(self):
        return self.root / "records.sqlite"


class MomentsBackendMixin:
    def _init_moments_state(self):
        self._moments_revision = None

    def _moments_methods(self):
        return {"moments.prepare_album": self.prepare_moments_album,
                "moments.posts": self.moments_posts, "moments.months": self.moments_months,
                "moments.asset": self.moments_asset}

    def _moments_public_status_locked(self):
        value = self._moments_revision if self._binding else None
        return {"account_id": self._selected_account_id, "source_generation": self._generation,
                "ready": value is not None, "preview_revision": value.binding["preview_revision"] if value else None,
                "read_at": value.read_at if value else None, "lifetime": "current_connection", "synthetic": self.demo}

    def _moments_bound_locked(self, params, revision=False):
        identifier = _text(params.get("account_id"), "账号")
        generation = _integer(params.get("source_generation"), "连接代次")
        if self._binding is None:
            _error("not_connected", "请先连接所选账号。")
        if identifier != self._selected_account_id or identifier != self._binding.account_id:
            _error("stale_account", "此预览属于另一账号，请重新选择相册。")
        if generation != self._binding.generation or generation != self._generation:
            _error("stale_source", "朋友圈来源已切换，请重新选择相册。")
        value = self._moments_revision
        if value is None:
            _error("preview_not_ready", "请先读取朋友圈相册列表。")
        if revision and _text(params.get("preview_revision"), "预览版本") != value.binding["preview_revision"]:
            _error("stale_preview", "朋友圈预览已更新，请重新选择相册。")
        album_id = _text(params.get("album_id"), "相册")
        if album_id not in value.albums:
            _error("album_not_found", "此相册不属于当前朋友圈来源。")
        return value, album_id

    def _moments_current(self, value):
        # Cleanup can join this worker while the caller owns the backend lock.
        binding = self._binding
        return (not value.stopped.is_set() and self._moments_revision is value and binding is not None
                and binding.account_id == value.binding["account_id"]
                and binding.generation == value.binding["source_generation"])

    def _check_moments_current(self, value, cancel=None):
        check_cancel(cancel)
        if not self._moments_current(value):
            raise SnapshotCancelled("朋友圈来源已切换。")

    @staticmethod
    def _moments_asset_id(value, album_id, post_id=None, index=None):
        identity = json.dumps([album_id, post_id, index], separators=(",", ":"))
        digest = hmac.new(value.secret, identity.encode(), hashlib.sha256).hexdigest()
        return ("moments-avatar:" if post_id is None else "moments-thumb:") + digest

    def _install_moments_source(self, items, records, cancel):
        with self._lock:
            binding = self._binding
            if binding is None:
                _error("not_connected", "请先连接所选账号。")
            captured = {"account_id": binding.account_id, "source_generation": binding.generation,
                        "preview_revision": "moments-" + uuid.uuid4().hex}
            source = self._engine.snapshot_path if self._engine else None
            source_root = self._service_root
            account_root = Path(binding.account_path) if binding.account_path else None
            account = self._accounts.get(binding.account_id)
            last = self._last_exports(account).get("moments", {})
            paths = [last["output"]] if last.get("output") else []
            for job in reversed(tuple(self._jobs.values())):
                if job.get("domain") == "moments" and job.get("account_id") == binding.account_id:
                    result = job.get("result") or {}
                    paths.extend(group.get("path") for group in result.get("groups", []) if group.get("path"))
            archive_paths = tuple(dict.fromkeys(paths))[:32]
        check_cancel(cancel)
        base = self.data_dir / "desktop-cache" / "moments-preview"
        if base.resolve() != base:
            _error("unsafe_cache", "朋友圈预览临时目录含外部引用。")
        base.mkdir(parents=True, exist_ok=True)
        root = _marked_directory(base, "revision-" + uuid.uuid4().hex,
                                 {"kind": REVISION_KIND, "pid": os.getpid(), **captured})
        value = _Revision(root, captured, dt.datetime.now(TIMEZONE).isoformat(timespec="seconds"), {},
                          copy.deepcopy(records), Path(source) if source else None, source_root,
                          account_root, archive_paths, self.demo)
        catalog = copy.deepcopy(items)
        try:
            with closing(sqlite3.connect(value.database)) as connection:
                connection.executescript("""
                    PRAGMA journal_mode=WAL;
                    CREATE TABLE posts(album_id TEXT,post_id TEXT,source_tid TEXT,timestamp INTEGER,body TEXT,
                                       search_text TEXT,post_date TEXT,
                                       PRIMARY KEY(album_id,post_id));
                    CREATE INDEX posts_order ON posts(album_id,timestamp DESC,source_tid,post_id);
                    CREATE INDEX posts_dates ON posts(album_id,post_date);
                    CREATE TABLE assets(asset_id TEXT PRIMARY KEY,album_id TEXT,reference TEXT);
                """)
            for item in catalog:
                album_id = item["id"]
                record = value.records[album_id]
                if record.get("avatar_path") and not self.demo:
                    try:
                        data = _read_local(record["avatar_path"], source_root, cancel, 512 * 1024)
                        pinned = value.root / ("avatar-" + hashlib.sha256(album_id.encode()).hexdigest() + ".png")
                        pinned.write_bytes(data)
                        record["avatar_path"] = str(pinned)
                    except Exception:
                        check_cancel(cancel)
                        record["avatar_path"] = None
                avatar_id = self._moments_asset_id(value, album_id)
                has_avatar = self.demo or bool(record.get("avatar_path"))
                count = record.get("count", item.get("counts", {}).get("posts", 0))
                value.albums[album_id] = {"id": album_id, "username": record["username"], "title": _clip(item["title"]),
                    "post_count": count, "media_count": 0, "first_time": _timestamp(record.get("oldest")),
                    "last_time": _timestamp(record.get("newest")), "read_at": value.read_at,
                    "avatar": {"status": "pending" if has_avatar else "missing",
                               "asset_id": avatar_id if has_avatar else None, "reason": "" if has_avatar else "本机尚未取得头像。"},
                    "avatar_asset_id": avatar_id if has_avatar else None}
                item["moments_avatar"] = copy.deepcopy(value.albums[album_id]["avatar"])
                item["avatar_asset_id"] = value.albums[album_id]["avatar_asset_id"]
            with closing(sqlite3.connect(value.database)) as connection:
                for album_id, album in value.albums.items():
                    check_cancel(cancel)
                    if album["avatar_asset_id"]:
                        reference = {"kind": "avatar", "path": value.records[album_id].get("avatar_path"),
                                     "synthetic": value.synthetic}
                        connection.execute("INSERT INTO assets VALUES(?,?,?)", (
                            album["avatar_asset_id"], album_id, json.dumps(reference)))
                connection.commit()
            if not self.demo:
                self._pin_moments_source(value, cancel, installing=True)
            with self._lock:
                check_cancel(cancel)
                if self._binding != binding:
                    raise SnapshotCancelled("朋友圈来源已切换。")
                previous = self._moments_revision
                self._moments_revision = value
                self._items["moments"], self._records["moments"] = catalog, records
        except BaseException:
            self._close_moments_revision(value)
            raise
        if previous is not None:
            self._close_moments_revision(previous)

    def _close_moments_revision(self, value):
        value.stopped.set()
        value.wake.set()
        if value.thread is not None and value.thread is not threading.current_thread():
            value.thread.join()
        with value.lock:
            value.queue.clear()
            value.assets.clear()
        root = value.root
        base = self.data_dir / "desktop-cache" / "moments-preview"
        if root.parent != base or root.resolve() != root or not root.name.startswith("revision-"):
            _error("unsafe_cache", "朋友圈预览临时目录未通过校验，已保留现场。")
        if root.exists():
            owner = _read_json(root / "owner.json", 65536)
            if owner != {"kind": REVISION_KIND, "pid": os.getpid(), **value.binding}:
                _error("unsafe_cache", "朋友圈预览目录归属已变化，已保留现场。")
            _plain_tree(root)
            if any(not child.is_file() or not re.fullmatch(
                    r"owner\.json|records\.sqlite(?:-wal|-shm)?|source(?:\.part)?\.sqlite|avatar-[a-f0-9]{64}\.png", child.name)
                   for child in root.iterdir()):
                _error("unsafe_cache", "朋友圈预览目录出现未知内容，已保留现场。")
            shutil.rmtree(root)

    def _close_moments_session(self):
        with self._lock:
            value, self._moments_revision = self._moments_revision, None
        if value is not None:
            self._close_moments_revision(value)

    def prepare_moments_album(self, params):
        from desktop_backend import JobPlan
        with self._lock:
            value, album_id = self._moments_bound_locked(params)
            with value.lock:
                ready = album_id in value.prepared
                album = copy.deepcopy(value.prepared.get(album_id, value.albums[album_id]))
            response = {**value.binding, "album_id": album_id, "ready": ready, "album": album, "job": None}
            if ready:
                return response
            binding = self._binding
            preview_rev = value.binding["preview_revision"]
            # 同一相册正在准备时直接复用现有任务，避免双击或切页并发触发 busy
            reused = self._active_reusable_job_locked(
                kind="prepare_moments_album",
                account_id=binding.account_id,
                generation=binding.generation,
                domain="moments",
                predicate=lambda j: (
                    (j.get("plan") or {}).get("preview_revision") == preview_rev
                    and (j.get("plan") or {}).get("album_id") == album_id
                ),
            )
            if reused is not None:
                response["job"] = reused
                return response
            self._require_idle()
            plan = JobPlan(binding.account_id, binding.account_path, binding.pid, binding.generation,
                           "prepare_moments_album", "moments", selected_ids=(album_id,))
            response["job"] = self._launch(plan, lambda _plan, cancel: self._prepare_moments_album(value, album_id, cancel))
            response["job"]["plan"].update(preview_revision=preview_rev, album_id=album_id)
            return response

    def _pin_moments_source(self, value, cancel, installing=False):
        destination = value.root / "source.sqlite"
        if destination.exists():
            return destination
        if value.source is None or value.source_root is None or value.source.resolve() != value.source or not value.source.is_relative_to(value.source_root):
            _error("preview_source_unavailable", "当前朋友圈快照暂不可读取，请刷新相册列表。")
        candidate = value.root / "source.part.sqlite"
        def current(*_):
            check_cancel(cancel)
            binding = self._binding
            if value.stopped.is_set() or binding is None or binding.account_id != value.binding["account_id"] or binding.generation != value.binding["source_generation"]:
                raise SnapshotCancelled("朋友圈来源已切换。")
            if not installing:
                self._check_moments_current(value, cancel)
        try:
            with closing(sqlite3.connect(value.source.as_uri() + "?mode=ro&immutable=1", uri=True)) as source:
                with closing(sqlite3.connect(candidate)) as target:
                    source.backup(target, pages=256, progress=current)
                    target.set_progress_handler(lambda: int(cancel is not None and cancel.is_set()), 1000)
                    try:
                        integrity = target.execute("PRAGMA quick_check").fetchall()
                    finally:
                        current()
                    if integrity != [("ok",)]:
                        _error("preview_source_invalid", "朋友圈快照校验失败，请刷新相册列表。")
            current()
            candidate.replace(destination)
            return destination
        finally:
            candidate.unlink(missing_ok=True)

    def _synthetic_moments_posts(self, value, album_id):
        album = value.albums[album_id]
        for index in range(album["post_count"]):
            stamp = 0 if index == 3 else 1793836800 - index * 86400
            body = f"合成演示 · 第 {index + 1} 条动态。慢慢散步，记下路上看到的光影与风景。"
            if index == 0:
                body += "\n<script>synthetic_only</script>\n" + "这是合成长文。" * 2200
            interaction = lambda number: {"username": f"synthetic-peer-{number}", "nickname": "演示 · " + ("阿宁" if number % 2 else "小林"),
                "content": "合成评论：这一天的光线很好。", "to_username": "", "to_nickname": "", "create_time": stamp + number + 1}
            yield str(index), {"id": "synthetic-post-" + str(index), "tid": str(index), "author": album["title"],
                "username": album["username"], "timestamp": stamp, "datetime": "", "text": body,
                "kind": 1, "is_private": index == 2, "link_title": "合成阅读笔记" if index % 5 == 2 else "",
                "shared_link": "https://example.com/synthetic-notes" if index % 5 == 2 else "",
                "likes": [interaction(number) for number in range(60 if index == 0 else 3)],
                "comments": [interaction(number) for number in range(40 if index == 0 else 2)],
                "_media": [{"index": 0, "id": str(index), "type": "6" if index % 5 == 4 else "2", "synthetic": True},
                           {"index": 1, "id": str(index), "type": "2", "synthetic": True, "synthetic_missing": index == 0}]
                          + ([{"index": 2, "id": str(index), "type": "2", "synthetic": True}] if index == 1 else [])}

    def _saved_moments_media(self, value, username):
        found = {}
        for directory in value.archive_paths:
            self._check_moments_current(value)
            root = Path(directory).absolute()
            if root.resolve() != root:
                continue
            marker = _read_json(root / ".desktop-product.json", 65536)
            if marker.get("account_id") != value.binding["account_id"] or marker.get("domain") != "moments" or marker.get("demo") is not value.synthetic:
                continue
            manifest = _read_json(root / "manifest.json")
            if manifest.get("profile_username") != username:
                continue
            for post in manifest.get("posts", []):
                if not isinstance(post, dict) or post.get("username") != username:
                    continue
                for index, media in enumerate(post.get("media", [])):
                    if not isinstance(media, dict) or media.get("status") != "saved":
                        continue
                    relative = media.get("path")
                    if not isinstance(relative, str) or not relative.startswith("media/") or ".." in relative.split("/") or "\\" in relative or ":" in relative:
                        continue
                    if type(media.get("size")) is not int or not 0 < media["size"] <= MAX_IMAGE_BYTES or not re.fullmatch(r"[a-f0-9]{64}", str(media.get("sha256", ""))):
                        continue
                    found.setdefault((str(post.get("tid")), str(post.get("id")), post.get("timestamp"),
                                      hashlib.sha256(str(post.get("text", "")).encode()).hexdigest(), index),
                                     {"root": str(root), "path": relative, "size": media["size"], "sha256": media["sha256"]})
        return found

    def _prepare_moments_album(self, value, album_id, cancel):
        self._check_moments_current(value, cancel)
        album = copy.deepcopy(value.albums[album_id])
        saved = self._saved_moments_media(value, album["username"]) if not value.synthetic else {}
        self._update_job(phase="preparing", message="正在准备相册预览", completed=0, total=0)
        source_connection = None
        try:
            if value.synthetic:
                rows = ((tid, tid, post) for tid, post in self._synthetic_moments_posts(value, album_id))
                total = album["post_count"]
            else:
                snapshot = self._pin_moments_source(value, cancel)
                source_connection = sqlite3.connect(snapshot.as_uri() + "?mode=ro&immutable=1", uri=True)
                total = source_connection.execute("SELECT COUNT(*) FROM SnsTimeLine WHERE user_name=?", (album["username"],)).fetchone()[0]
                try:
                    rows = source_connection.execute("SELECT rowid,tid,substr(CAST(content AS BLOB),1,2000001) FROM SnsTimeLine WHERE user_name=?", (album["username"],))
                except sqlite3.OperationalError:
                    source_rows = source_connection.execute("SELECT tid,substr(CAST(content AS BLOB),1,2000001) FROM SnsTimeLine WHERE user_name=? ORDER BY tid", (album["username"],))
                    rows = ((ordinal, tid, content) for ordinal, (tid, content) in enumerate(source_rows))
            count = media_count = omitted = 0
            first = last = None
            with closing(sqlite3.connect(value.database)) as target:
                target.execute("BEGIN IMMEDIATE")
                try:
                    target.execute("DELETE FROM posts WHERE album_id=?", (album_id,))
                    target.execute("DELETE FROM assets WHERE album_id=? AND asset_id LIKE 'moments-thumb:%'", (album_id,))
                    for scanned, (source_row, tid, content) in enumerate(rows, 1):
                        self._check_moments_current(value, cancel)
                        try:
                            post = content if value.synthetic else parse_post(tid, content)
                            if post["username"] != album["username"]:
                                omitted += 1
                                continue
                            if post["kind"] == 7:
                                continue
                        except Exception:
                            omitted += 1
                            continue
                        post_id = "moments-post:" + hashlib.sha256(json.dumps([album["username"], str(tid), str(source_row)], ensure_ascii=False).encode()).hexdigest()
                        target.execute("INSERT INTO posts VALUES(?,?,?,?,?,?,?)", (
                            album_id, post_id, str(tid), post["timestamp"], json.dumps(post, ensure_ascii=False),
                            post["text"].casefold(), _post_date(post["timestamp"])))
                        for index, media in enumerate(post.get("_media", [])[:MAX_MEDIA_ITEMS]):
                            reference = {"kind": "thumb", "post_id": post_id, "media_index": index, "media": media,
                                         "saved": saved.get((str(tid), str(post["id"]), post["timestamp"],
                                                             hashlib.sha256(post["text"].encode()).hexdigest(), index))}
                            target.execute("INSERT INTO assets VALUES(?,?,?)", (self._moments_asset_id(value, album_id, post_id, index), album_id,
                                                                               json.dumps(reference, ensure_ascii=False)))
                        count += 1
                        media_count += len(post.get("_media", []))
                        if post["timestamp"]:
                            first = post["timestamp"] if first is None else min(first, post["timestamp"])
                            last = post["timestamp"] if last is None else max(last, post["timestamp"])
                        if scanned % 100 == 0 or scanned == total:
                            self._update_job(phase="reading", message="正在整理动态、点赞与评论", completed=scanned, total=total)
                    self._check_moments_current(value, cancel)
                    target.commit()
                except BaseException:
                    target.rollback()
                    raise
            album.update(post_count=count, media_count=media_count, first_time=first, last_time=last, omitted_records=omitted)
            with value.lock:
                self._check_moments_current(value, cancel)
                value.prepared[album_id] = album
            return {**value.binding, "album_id": album_id, "ready": True, "album": album,
                    "summary": f"已准备 {count} 条动态", "demo": value.synthetic}
        finally:
            if source_connection is not None:
                source_connection.close()

    @staticmethod
    def _moments_cursor_payload(value, album_id, offset, limit, filters, direction):
        filtered = hashlib.sha256(json.dumps(filters, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        return {**value.binding, "album_id": album_id, "offset": offset, "limit": limit,
                "order": "timestamp_desc_tid", "filters": filtered, "direction": direction}

    def _moments_cursor(self, value, album_id, offset, limit, filters, direction="forward"):
        payload = self._moments_cursor_payload(value, album_id, offset, limit, filters, direction)
        body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        signature = hmac.new(value.secret, body, hashlib.sha256).digest()
        return base64.urlsafe_b64encode(body + signature).decode().rstrip("=")

    def _moments_offset(self, value, album_id, cursor, limit, filters):
        if cursor is None:
            return 0, "forward"
        _text(cursor, "预览分页", 4096)
        try:
            data = base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
            body, signature = data[:-32], data[-32:]
            if not hmac.compare_digest(signature, hmac.new(value.secret, body, hashlib.sha256).digest()):
                raise ValueError()
            payload = json.loads(body)
            offset = _integer(payload.get("offset"), "预览分页")
            direction = payload.get("direction")
            if direction not in {"forward", "backward"} or payload != self._moments_cursor_payload(
                    value, album_id, offset, limit, filters, direction):
                raise ValueError()
            return offset, direction
        except (ValueError, TypeError, KeyError):
            _error("invalid_cursor", "预览分页位置已失效，请重新选择相册。")

    @staticmethod
    def _moments_interactions(entries, maximum):
        result, size = [], 0
        for entry in entries[:maximum]:
            item = {key: _clip(entry.get(key), 1000 if key == "content" else MAX_NAME_CHARS)
                    for key in ("username", "nickname", "content", "to_username", "to_nickname")}
            item["create_time"] = entry.get("create_time", 0)
            cost = _wire_size(item) + 1
            if size + cost > MAX_INTERACTION_BYTES:
                break
            result.append(item)
            size += cost
        return result

    def moments_posts(self, params):
        limit = _integer(params.get("limit", 20), "预览条数", 1, MAX_PAGE_ITEMS)
        filters = _moments_filters(params)
        anchor_id = params.get("anchor_id")
        if anchor_id is not None:
            _text(anchor_id, "动态位置", 256)
            if params.get("cursor") is not None:
                _error("invalid_params", "动态位置与预览分页不能同时使用。")
        with self._lock:
            value, album_id = self._moments_bound_locked(params, True)
        with value.lock:
            if album_id not in value.prepared:
                _error("preview_not_ready", "请先准备所选相册的预览。")
            post_count = value.prepared[album_id]["post_count"]
        offset, direction = self._moments_offset(value, album_id, params.get("cursor"), limit, filters)
        clause, parameters = _moments_clause(album_id, filters)
        self._check_moments_current(value)
        with closing(sqlite3.connect(value.database.as_uri() + "?mode=ro", uri=True)) as connection:
            total = connection.execute("SELECT COUNT(*) FROM posts WHERE " + clause, parameters).fetchone()[0]
            if anchor_id is not None:
                anchor = connection.execute("SELECT timestamp,source_tid,post_id FROM posts WHERE " + clause + " AND post_id=?",
                                            [*parameters, anchor_id]).fetchone()
                if anchor is None:
                    _error("post_not_found", "这条动态不在当前阅读范围中，请重新选择位置。")
                offset = connection.execute("SELECT COUNT(*) FROM posts WHERE " + clause
                    + " AND (timestamp>? OR (timestamp=? AND (source_tid<? OR (source_tid=? AND post_id<?))))",
                    [*parameters, anchor[0], anchor[0], anchor[1], anchor[1], anchor[2]]).fetchone()[0]
            if offset > total or (direction == "backward" and offset == 0):
                _error("invalid_cursor", "预览分页位置已失效，请重新选择相册。")
            result = {**value.binding, "album_id": album_id, "items": [], "total": total,
                      "post_count": post_count, **filters, "next_cursor": None, "previous_cursor": None}
            if anchor_id is not None:
                result["anchor_id"] = anchor_id
            size = _wire_size(result) + 4096
            order = "timestamp DESC,source_tid,post_id" if direction == "forward" else "timestamp ASC,source_tid DESC,post_id DESC"
            rows = connection.execute("SELECT post_id,body FROM posts WHERE " + clause + " ORDER BY " + order + " LIMIT ? OFFSET ?",
                                      [*parameters, limit, offset if direction == "forward" else total - offset])
            for ordinal, (post_id, body) in enumerate(rows):
                self._check_moments_current(value)
                index = offset + ordinal if direction == "forward" else offset - ordinal - 1
                post = json.loads(body)
                likes = self._moments_interactions(post.get("likes", []), MAX_LIKES)
                comments = self._moments_interactions(post.get("comments", []), MAX_COMMENTS)
                media = [{"index": media_index, "type": "video" if entry.get("type") == "6" else "image",
                          "status": "pending", "asset_id": self._moments_asset_id(value, album_id, post_id, media_index),
                          "width": None, "height": None, "reason": "",
                          "can_load_remote": bool(entry.get("synthetic_missing") or _thumb_url(entry))}
                         for media_index, entry in enumerate(post.get("_media", [])[:MAX_MEDIA_ITEMS])]
                item = {"post_id": post_id, "record_index": index, "author": _clip(post["author"]), "username": _clip(post["username"], 4096),
                        "timestamp": post["timestamp"], "text": _clip(post["text"], MAX_TEXT_CHARS),
                        "text_total_chars": len(post["text"]), "text_truncated": len(post["text"]) > MAX_TEXT_CHARS,
                        "kind": post["kind"], "is_private": post["is_private"], "link_title": _clip(post["link_title"]),
                        "shared_link": _safe_link(post["shared_link"]), "media": media, "media_total": len(post.get("_media", [])),
                        "likes": likes, "likes_total": len(post.get("likes", [])), "likes_truncated": len(likes) < len(post.get("likes", [])),
                        "comments": comments, "comments_total": len(post.get("comments", [])),
                        "comments_truncated": len(comments) < len(post.get("comments", [])), "synthetic": value.synthetic}
                cost = _wire_size(item) + 1
                if result["items"] and size + cost > MAX_PAGE_BYTES:
                    break
                if size + cost > MAX_PAGE_BYTES:
                    _error("preview_record_limit", "这条动态超过预览限制，可导出后查看。")
                result["items"].append(item)
                size += cost
        self._check_moments_current(value)
        start_offset = offset if direction == "forward" else offset - len(result["items"])
        next_offset = offset + len(result["items"]) if direction == "forward" else offset
        if direction == "backward":
            result["items"].reverse()
        if next_offset < total:
            result["next_cursor"] = self._moments_cursor(value, album_id, next_offset, limit, filters)
        if start_offset > 0:
            result["previous_cursor"] = self._moments_cursor(value, album_id, start_offset, limit, filters, "backward")
        return result

    def moments_months(self, params):
        with self._lock:
            value, album_id = self._moments_bound_locked(params, True)
        with value.lock:
            if album_id not in value.prepared:
                _error("preview_not_ready", "请先准备所选相册的预览。")
            post_count = value.prepared[album_id]["post_count"]
        self._check_moments_current(value)
        with closing(sqlite3.connect(value.database.as_uri() + "?mode=ro", uri=True)) as connection:
            first, last, unknown = connection.execute(
                "SELECT MIN(post_date),MAX(post_date),COUNT(*)-COUNT(post_date) FROM posts WHERE album_id=?", (album_id,)).fetchone()
            rows = connection.execute("SELECT substr(post_date,1,7),COUNT(*) FROM posts WHERE album_id=? AND post_date IS NOT NULL "
                                      "GROUP BY substr(post_date,1,7) ORDER BY 1 DESC LIMIT ?", (album_id, MAX_MONTH_ITEMS + 1)).fetchall()
        self._check_moments_current(value)
        return {**value.binding, "album_id": album_id,
                "items": [{"month": month, "post_count": count} for month, count in rows[:MAX_MONTH_ITEMS]],
                "months_complete": len(rows) <= MAX_MONTH_ITEMS, "post_count": post_count,
                "unknown_time_count": unknown, "first_date": first, "last_date": last, "timezone": "UTC+08:00"}

    def _moments_asset_response(self, value, item, offset, limit):
        self._check_moments_current(value)
        if offset and (item.status != "available" or offset > len(item.text)):
            _error("invalid_params", "图片片段位置无效。")
        text = item.text[offset:offset + limit] if item.status == "available" else ""
        return {**value.binding, "album_id": item.album_id, "asset_id": item.asset_id,
                "status": item.status, "queued": item.status == "loading", "reason": item.reason,
                "can_load_remote": bool(item.reference.get("kind") == "thumb" and (
                    item.reference.get("media", {}).get("synthetic_missing") or _thumb_url(item.reference.get("media", {})))),
                "asset": copy.deepcopy(item.asset), "offset": offset, "text": text,
                "total_chars": len(item.text), "next_offset": offset + len(text) if item.status == "available" and offset + len(text) < len(item.text) else None,
                "demo": value.synthetic}

    def moments_asset(self, params):
        offset = _integer(params.get("offset", 0), "图片位置")
        limit = _integer(params.get("limit", MAX_ASSET_CHARS), "图片长度", 1, MAX_ASSET_CHARS)
        allow_remote, retry = params.get("allow_remote", False), params.get("retry", False)
        if type(allow_remote) is not bool or type(retry) is not bool:
            _error("invalid_params", "缩略图加载与重试选项无效。")
        asset_id = _text(params.get("asset_id"), "预览图片", 256)
        with self._lock:
            value, album_id = self._moments_bound_locked(params, True)
        catalog_avatar = asset_id == value.albums[album_id].get("avatar_asset_id")
        if catalog_avatar:
            allow_remote = False
        with value.lock:
            if album_id not in value.prepared and not catalog_avatar:
                _error("preview_not_ready", "请先准备所选相册的预览。")
            item = value.assets.get(asset_id)
            if item is not None and item.album_id != album_id:
                _error("asset_not_found", "此图片不属于当前相册。")
            restart = item is not None and item.status != "loading" and item.status != "available" and (retry or allow_remote and not item.allow_remote)
            if item is not None and not restart:
                value.assets.move_to_end(asset_id)
                return self._moments_asset_response(value, item, offset, limit)
        if offset:
            _error("invalid_params", "请从图片首段开始读取。")
        with closing(sqlite3.connect(value.database.as_uri() + "?mode=ro", uri=True)) as connection:
            row = connection.execute("SELECT reference FROM assets WHERE asset_id=? AND album_id=?", (asset_id, album_id)).fetchone()
        if row is None:
            _error("asset_not_found", "此图片不属于当前相册。")
        reference = json.loads(row[0])
        with value.lock:
            self._check_moments_current(value)
            existing = value.assets.get(asset_id)
            if existing is not None and existing.status in {"loading", "available"}:
                return self._moments_asset_response(value, existing, offset, limit)
            pending = sum(item.status == "loading" for item in value.assets.values())
            if pending >= MAX_PENDING:
                response = self._moments_asset_response(value, _Asset(album_id, asset_id, reference, allow_remote), 0, limit)
                response.update(queued=False, reason="图片队列繁忙，请稍后重试。")
                return response
            item = _Asset(album_id, asset_id, reference, allow_remote)
            value.assets[asset_id] = item
            value.queue.append(item)
            if value.thread is None:
                value.thread = threading.Thread(target=self._run_moments_assets, args=(value,), name="moments-preview-assets", daemon=False)
                value.thread.start()
            value.wake.set()
            return self._moments_asset_response(value, item, 0, limit)

    def _decode_moments_payload(self, value, media, payload, cancel):
        if file_type(payload[:32]) is None:
            seed = media.get("thumb_attributes", {}).get("key")
            if not seed:
                _error("preview_image_invalid", "此缩略图暂时无法解码。")
            payload = decrypt(payload, seed, False, cancel=cancel)
        check_cancel(cancel)
        return payload

    def _download_moments_thumb(self, media, cancel):
        check_cancel(cancel)
        target = _thumb_url(media)
        if target is None:
            _error("preview_url_invalid", "此动态没有可加载的缩略图。")
        request = Request(target, headers={"User-Agent": "MicroMessenger Client", "Referer": "https://weixin.qq.com/", "Accept": "image/*"})
        opener = build_opener(_ThumbnailRedirects(cancel))
        remaining = cancel.deadline - time.monotonic() if cancel.deadline is not None else SOCKET_SECONDS
        with opener.open(request, timeout=min(SOCKET_SECONDS, max(0.001, remaining))) as response:
            _checked_cdn(response.geturl())
            length = response.headers.get("Content-Length")
            if length is not None and (not str(length).isdigit() or int(length) > MAX_IMAGE_BYTES):
                _error("preview_image_limit", "缩略图超过预览限制。")
            payload = bytearray()
            reader = getattr(response, "read1", response.read)
            while True:
                check_cancel(cancel)
                if cancel.deadline is not None:
                    remaining = max(0.001, cancel.deadline - time.monotonic())
                    try:
                        response.fp.raw._sock.settimeout(min(SOCKET_SECONDS, remaining))
                    except AttributeError:
                        pass
                chunk = reader(65536)
                if not chunk:
                    break
                check_cancel(cancel)
                payload.extend(chunk)
                if len(payload) > MAX_IMAGE_BYTES:
                    _error("preview_image_limit", "缩略图超过预览限制。")
            check_cancel(cancel)
            if length is not None and len(payload) != int(length):
                _error("preview_image_invalid", "缩略图未完整加载，请重试。")
            return bytes(payload)

    def _local_moments_thumb(self, value, reference, cancel):
        media = reference["media"]
        saved = reference.get("saved")
        if saved:
            try:
                root = Path(saved["root"])
                payload = _read_local(root / saved["path"], root, cancel)
                if (len(payload) == saved["size"] and hashlib.sha256(payload).hexdigest() == saved["sha256"]
                        and file_type(payload[:32]) in {"jpg", "png", "gif", "webp", "bmp"}):
                    return payload, "saved_archive"
            except Exception:
                check_cancel(cancel)
                pass
        checksum = media.get("thumb_attributes", {}).get("md5", "").lower()
        if value.account_root is not None and re.fullmatch(r"[a-f0-9]{32}", checksum):
            for relative in ("cache", "sns"):
                root = value.account_root / relative
                for folder in (root, root / checksum[:2]):
                    for suffix in ("", ".jpg", ".png", ".jpeg", ".webp", ".gif", ".dat", "_t.dat"):
                        candidate = folder / (checksum + suffix)
                        try:
                            payload = _read_local(candidate, root, cancel)
                            payload = self._decode_moments_payload(value, media, payload, cancel)
                            if hashlib.md5(payload).hexdigest() == checksum:
                                return payload, "local_cache"
                        except Exception:
                            check_cancel(cancel)
                            continue
        return None, None

    def _load_moments_asset(self, value, item):
        cancel = _AssetCancel(value.stopped)
        reference = item.reference
        if reference["kind"] == "avatar":
            if reference.get("synthetic"):
                return _synthetic_png(item.album_id, True), "local_avatar", 256
            if not reference.get("path"):
                return None, None, 256
            return _read_local(reference["path"], value.root, cancel, 512 * 1024), "local_avatar", 256
        media = reference["media"]
        if media.get("synthetic"):
            if media.get("synthetic_missing") and not item.allow_remote:
                return None, None, MAX_PREVIEW_DIMENSION
            identity = f"{value.binding['account_id']}:{item.album_id}:{reference['post_id']}:{reference['media_index']}"
            return _synthetic_png(identity), "remote_thumbnail" if media.get("synthetic_missing") else "local_cache", MAX_PREVIEW_DIMENSION
        payload, source = self._local_moments_thumb(value, reference, cancel)
        if payload is None and item.allow_remote:
            item.deadline = time.monotonic() + REMOTE_SECONDS
            cancel = _AssetCancel(value.stopped, item.deadline)
            payload = self._download_moments_thumb(media, cancel)
            payload = self._decode_moments_payload(value, media, payload, cancel)
            source = "remote_thumbnail"
        return payload, source, MAX_PREVIEW_DIMENSION

    def _run_moments_assets(self, value):
        while not value.stopped.is_set():
            value.wake.wait(0.2)
            with value.lock:
                if not value.queue:
                    value.wake.clear()
                    continue
                item = value.queue.popleft()
            try:
                self._check_moments_current(value)
                payload, source, dimension = self._load_moments_asset(value, item)
                if payload is None:
                    status, reason, asset, text = "missing", "本机尚未取得缩略图。" if item.reference["kind"] == "thumb" else "本机尚未取得头像。", None, ""
                else:
                    data, width, height = _png(payload, dimension, _AssetCancel(value.stopped, item.deadline))
                    asset = {"id": item.asset_id, "mime_type": "image/png", "sha256": hashlib.sha256(data).hexdigest(),
                             "byte_length": len(data), "width": width, "height": height, "quality": "preview", "source": source,
                             "synthetic": value.synthetic}
                    status, reason, text = "available", "", "data:image/png;base64," + base64.b64encode(data).decode("ascii")
            except BaseException:
                status, reason, asset, text = ("cancelled" if value.stopped.is_set() else "error"), "缩略图暂时无法加载，可重试。", None, ""
            with value.lock:
                if not self._moments_current(value) or value.assets.get(item.asset_id) is not item:
                    continue
                item.status, item.reason, item.asset, item.text = status, reason, asset, text
                value.assets.move_to_end(item.asset_id)
                while (len(value.assets) > MAX_CACHE_ITEMS or sum(entry.asset["byte_length"] for entry in value.assets.values() if entry.asset) > MAX_CACHE_BYTES):
                    evict = next((key for key, entry in value.assets.items() if entry.status != "loading"), None)
                    if evict is None:
                        break
                    value.assets.pop(evict)
