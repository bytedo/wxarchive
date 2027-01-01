"""高并发本地 HTTP + SSE + 二进制流桌面后台服务。

在完全复用现有 ``DesktopBackend`` 业务核心（账号发现、解密快照、聊天缓存、
朋友圈预览与多格式导出）的前提下，提供比单线程 JSONL 管道高一个数量级的
桌面端通信体验：

1. 并发 JSON RPC（``POST /api/rpc/<method>``）：基于 ``ThreadingHTTPServer``
   多线程分发，消除单线程读写阻塞。
2. SSE 实时任务推送（``GET /api/events``）：后端任务进度毫秒级推送，替代高频轮询。
3. 原生二进制图片/头像直出（``GET /api/binary/*``）：服务端直接解码并流式输出
   ``image/png`` 二进制字节，附带 ``ETag`` 与 ``Cache-Control: immutable``，
   彻底消灭 64KB Base64 文本分片、前端字符串拼接与重复校验开销。

安全边界：
- 仅绑定本机回环地址 ``127.0.0.1``（默认 OS 随机空闲端口）。
- 启动时生成 256 位随机鉴权令牌，通过 stdout 首行 JSON 移交桌面宿主。
- 仅放行受信任本地 Origin，不向渲染层泄露解密路径或原始异常。
"""
from __future__ import annotations

import argparse
import base64
from collections import OrderedDict
from contextlib import closing, redirect_stdout
import ctypes
import hashlib
import hmac
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import os
from pathlib import Path
import queue
import re
import secrets
import sqlite3
import sys
import threading
import time
from urllib.parse import parse_qs, unquote, urlparse
from urllib.request import Request, build_opener

from batch_sns_export import allowed_cdn, cdn_url, decrypt as decrypt_sns_media, file_type as sns_file_type
from desktop_backend import BackendError, DesktopBackend, PROTOCOL_VERSION, public_error
from desktop_moments import _AssetCancel, _ThumbnailRedirects, _checked_cdn, _read_local
from updater import UpdateError, UpdateManager
from version import APP_NAME, APP_VERSION


MAX_BODY_BYTES = 1024 * 1024
MAX_FULL_IMAGE_BYTES = 24 * 1024 * 1024
IMAGE_MIME_BY_EXT = {
    "jpg": "image/jpeg",
    "png": "image/png",
    "gif": "image/gif",
    "webp": "image/webp",
    "bmp": "image/bmp",
}
DATA_URI_PREFIX = "data:image/png;base64,"
SESSION_COOKIE_NAME = "archive_v2_sid"
STATIC_CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".json": "application/json; charset=utf-8",
    ".woff2": "font/woff2",
    ".woff": "font/woff",
    ".webp": "image/webp",
}
BINARY_CACHE_MAX_ITEMS = 256
BINARY_CACHE_MAX_BYTES = 64 * 1024 * 1024
ASSET_WAIT_TIMEOUT_SECONDS = 25.0
ASSET_POLL_INTERVAL_SECONDS = 0.05

ALLOWED_METHODS = frozenset({
    "describe",
    "discover",
    "select_account",
    "connect",
    "status",
    "list",
    "start_job",
    "get_job",
    "cancel",
    "open_archive_info",
    "set_settings",
    "disconnect",
    "shutdown",
    "chat.prepare_cache",
    "chat.prepare_conversation",
    "chat.status",
    "chat.conversations",
    "chat.conversation",
    "chat.dates",
    "chat.media_list",
    "chat.messages",
    "chat.search",
    "chat.locate",
    "chat.profile",
    "chat.asset",
    "chat.media",
    "chat.media.open",
    "chat.media.cancel",
    "chat.record",
    "chat.export",
    "moments.prepare_album",
    "moments.posts",
    "moments.months",
    "moments.asset",
    "update.status",
    "update.check",
    "update.apply",
    "update.install_restart",
    "update.rollback_ui",
    "update.cancel",
})


class EventHub:
    """线程安全的 SSE 事件广播中心。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._subscribers: set[queue.Queue] = set()
        self._closed = False

    def subscribe(self) -> queue.Queue:
        """注册一个新的 SSE 订阅队列。"""
        subscriber: queue.Queue = queue.Queue(maxsize=256)
        with self._lock:
            if self._closed:
                subscriber.put_nowait(None)
            else:
                self._subscribers.add(subscriber)
        return subscriber

    def unsubscribe(self, subscriber: queue.Queue) -> None:
        """移除已断开的 SSE 订阅队列。"""
        with self._lock:
            self._subscribers.discard(subscriber)

    def publish(self, packet: dict) -> None:
        """向所有在线订阅者广播一条事件消息。"""
        payload = json.dumps(packet, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        with self._lock:
            if self._closed:
                return
            subscribers = list(self._subscribers)
        for subscriber in subscribers:
            try:
                subscriber.put_nowait(payload)
            except queue.Full:
                # 队列已满时丢弃最旧一条进度事件，避免阻塞后台工作线程
                try:
                    subscriber.get_nowait()
                except queue.Empty:
                    pass
                try:
                    subscriber.put_nowait(payload)
                except queue.Full:
                    pass

    def close(self) -> None:
        """关闭广播中心并通知所有订阅协程退出。"""
        with self._lock:
            self._closed = True
            subscribers = list(self._subscribers)
            self._subscribers.clear()
        for subscriber in subscribers:
            try:
                subscriber.put_nowait(None)
            except queue.Full:
                pass


class BinaryAssetCache:
    """有界内存 LRU 缓存，存放已解码的 PNG 二进制字节，避免重复 Base64 解码。"""

    def __init__(self, max_items: int = BINARY_CACHE_MAX_ITEMS, max_bytes: int = BINARY_CACHE_MAX_BYTES):
        self._lock = threading.Lock()
        self._entries: OrderedDict[tuple, tuple[bytes, dict]] = OrderedDict()
        self._total_bytes = 0
        self._max_items = max_items
        self._max_bytes = max_bytes

    def get(self, key: tuple) -> tuple[bytes, dict] | None:
        """命中缓存时刷新 LRU 位置并返回二进制与元数据。"""
        with self._lock:
            value = self._entries.get(key)
            if value is not None:
                self._entries.move_to_end(key)
            return value

    def put(self, key: tuple, payload: bytes, meta: dict) -> None:
        """写入缓存并在超出项数或字节预算时淘汰最旧条目。"""
        size = len(payload)
        if size > self._max_bytes:
            return
        with self._lock:
            previous = self._entries.pop(key, None)
            if previous is not None:
                self._total_bytes -= len(previous[0])
            self._entries[key] = (payload, meta)
            self._total_bytes += size
            while len(self._entries) > self._max_items or self._total_bytes > self._max_bytes:
                _, evicted = self._entries.popitem(last=False)
                self._total_bytes -= len(evicted[0])

    def clear(self) -> None:
        """清空全部缓存字节。"""
        with self._lock:
            self._entries.clear()
            self._total_bytes = 0


def _decode_png_data_uri(uri: str) -> bytes:
    """将后端内部 ``data:image/png;base64,...`` 解码为原始 PNG 字节流。"""
    if not isinstance(uri, str) or not uri.startswith(DATA_URI_PREFIX):
        raise BackendError("asset_invalid", "图片资源格式无效。")
    raw = base64.b64decode(uri[len(DATA_URI_PREFIX):], validate=True)
    if len(raw) < 24 or raw[:8] != b"\x89PNG\r\n\x1a\n":
        raise BackendError("asset_invalid", "图片二进制头未通过校验。")
    return raw


def _parse_int(value: str | None, name: str) -> int:
    """安全解析必需的整数查询参数。"""
    if value is None or not str(value).strip().lstrip("-").isdigit():
        raise BackendError("invalid_params", f"参数 {name} 必须是整数。")
    return int(value)


def _parse_bool(value: str | None) -> bool:
    """解析布尔查询参数（支持 1/true/yes）。"""
    return str(value or "").strip().lower() in {"1", "true", "yes"}


def _is_trusted_origin(origin: str, extra_origins: frozenset[str]) -> bool:
    """判断请求 Origin 是否属于受信任的本机桌面或开发源。"""
    if not origin:
        return False
    if origin in extra_origins:
        return True
    parsed = urlparse(origin)
    if parsed.scheme in {"tauri", "app", "archive-v2"}:
        return True
    if parsed.scheme in {"http", "https"} and parsed.hostname in {"127.0.0.1", "localhost", "::1", "tauri.localhost"}:
        return True
    return False


class ArchiveHTTPServer(ThreadingHTTPServer):
    """持有 ``DesktopBackend``、事件中心与二进制缓存的多线程本地服务。"""

    daemon_threads = True
    allow_reuse_address = False

    def __init__(
        self,
        server_address: tuple[str, int],
        *,
        backend: DesktopBackend,
        token: str,
        allowed_origins: frozenset[str] = frozenset(),
        static_dir: Path | None = None,
        app_dir: Path | None = None,
        parent_pid: int = 0,
        updater: UpdateManager | None = None,
    ):
        self.backend = backend
        self.token = token
        self.allowed_origins = allowed_origins
        self._static_lock = threading.Lock()
        self.static_dir = static_dir.resolve() if static_dir is not None else None
        self.parent_pid = parent_pid
        # 仅在启用原生宿主静态托管模式时签发一次性引导码，用于换取 HttpOnly 同源会话 Cookie
        self._boot_lock = threading.Lock()
        self.boot_code: str | None = secrets.token_urlsafe(32) if self.static_dir is not None else None
        self.events = EventHub()
        self.binary_cache = BinaryAssetCache()
        # 控制朋友圈二进制预览并发水位在后端 MAX_PENDING(8) 安全线内，防止首屏多图并发打爆队列
        self._moments_media_slots = threading.BoundedSemaphore(6)
        self.stop_event = threading.Event()
        self._shutdown_once = threading.Lock()
        self._shutting_down = False
        backend._sink = self.events.publish
        self.updater = updater or UpdateManager(
            data_dir=backend.data_dir,
            bundled_static_dir=self.static_dir,
            app_dir=app_dir,
            core_version=APP_VERSION,
            protocol_version=PROTOCOL_VERSION,
            demo=bool(backend.demo),
            on_event=self.events.publish,
            on_static_dir_changed=self.set_active_static_dir,
        )
        # 若本地存在已验证的前端热更目录，启动即无缝接管静态服务路径
        active_hot = self.updater.active_static_dir()
        if active_hot is not None:
            self.static_dir = active_hot
        super().__init__(server_address, ArchiveRequestHandler)

    def get_active_static_dir(self) -> Path | None:
        """线程安全获取当前生效的静态前端目录（热更新完成后立即切换至新目录）。"""
        with self._static_lock:
            return self.static_dir

    def set_active_static_dir(self, new_dir: Path) -> None:
        """原子切换本地静态托管目录（用于前端热更新与一键回滚）。"""
        resolved = Path(new_dir).resolve()
        if (resolved / "index.html").is_file():
            with self._static_lock:
                self.static_dir = resolved

    def handle_update_rpc(self, method: str, params: dict) -> dict:
        """处理应用内更新检测、热更新下载、全量自更新与回滚 RPC（独立于主任务锁）。"""
        if method == "update.status":
            return self.updater.status()
        if method == "update.check":
            return self.updater.check(force=bool(params.get("force", False)))
        if method == "update.apply":
            return self.updater.apply()
        if method == "update.install_restart":
            return self.updater.launch_full_install(
                parent_pid=self.parent_pid,
                host_managed=bool(params.get("host_managed", False)),
            )
        if method == "update.rollback_ui":
            return self.updater.rollback_hot_ui()
        if method == "update.cancel":
            return self.updater.cancel()
        raise UpdateError("unknown_method", "不支持的更新操作。")

    def consume_boot_code(self, candidate: str) -> bool:
        """原子校验并作废一次性引导码，避免本机其他进程复用。"""
        if not candidate:
            return False
        with self._boot_lock:
            expected = self.boot_code
            if not expected or not hmac.compare_digest(candidate, expected):
                return False
            self.boot_code = None
            return True

    def resolve_chat_avatar_binary(self, query: dict[str, list[str]]) -> tuple[bytes, dict]:
        """直接获取并解码指定聊天人物的本机头像 PNG 二进制字节。"""
        account_id = (query.get("account_id") or [""])[0]
        generation = _parse_int((query.get("source_generation") or [None])[0], "source_generation")
        cache_revision = (query.get("cache_revision") or [""])[0]
        conversation_id = (query.get("conversation_id") or [""])[0]
        source_username = (query.get("source_username") or [""])[0]
        asset_id = (query.get("asset_id") or [""])[0]

        cache_key = ("chat-avatar", account_id, generation, cache_revision, source_username, asset_id)
        cached = self.binary_cache.get(cache_key)
        if cached is not None:
            return cached

        binding = {
            "account_id": account_id,
            "source_generation": generation,
            "cache_revision": cache_revision,
            "conversation_id": conversation_id,
            "source_username": source_username,
        }
        with self.backend._lock:
            value = self.backend._chat_bound_locked(binding)
            conversation = self.backend._chat_conversation_locked(value, binding)
            username = self.backend._chat_person_locked(value, conversation, binding)
            # 先触发按需人物资料解析，确保本机头像缓存已加载
            value.profiles.profile(username, is_group_context=conversation["is_group"])
            asset = value.profiles.avatar_asset(username)
            if asset is None or (asset_id and asset.get("id") != asset_id):
                raise BackendError("asset_not_found", "本机未取得此头像。")
            data_uri = asset.get("data_uri", "")
            sha256 = str(asset.get("sha256") or "")
            width = asset.get("width")
            height = asset.get("height")

        payload = _decode_png_data_uri(data_uri)
        digest = sha256 or hashlib.sha256(payload).hexdigest()
        meta = {"etag": digest, "width": width, "height": height, "source": "local_avatar"}
        self.binary_cache.put(cache_key, payload, meta)
        return payload, meta

    def resolve_chat_media_binary(self, query: dict[str, list[str]]) -> tuple[bytes, dict]:
        """在服务端等待聊天图片预览或高清原图就绪并直接返回原生二进制图像流。"""
        account_id = (query.get("account_id") or [""])[0]
        generation = _parse_int((query.get("source_generation") or [None])[0], "source_generation")
        cache_revision = (query.get("cache_revision") or [""])[0]
        conversation_id = (query.get("conversation_id") or [""])[0]
        message_id = (query.get("message_id") or [""])[0]
        retry = _parse_bool((query.get("retry") or [""])[0])
        full = _parse_bool((query.get("full") or [""])[0])

        if full:
            full_payload = self._resolve_chat_media_full(
                account_id, generation, cache_revision, conversation_id, message_id, retry=retry,
            )
            if full_payload is not None:
                return full_payload

        cache_key = ("chat-media", account_id, generation, cache_revision, conversation_id, message_id)
        if not retry:
            cached = self.binary_cache.get(cache_key)
            if cached is not None:
                return cached

        params = {
            "account_id": account_id,
            "source_generation": generation,
            "cache_revision": cache_revision,
            "conversation_id": conversation_id,
            "message_id": message_id,
            "offset": 0,
            "limit": 65536,
            "retry": retry,
        }
        deadline = time.monotonic() + ASSET_WAIT_TIMEOUT_SECONDS
        first = True
        while not self.stop_event.is_set():
            current_params = params if first else {**params, "retry": False}
            first = False
            result = self.backend.chat_media(current_params)
            status = result.get("status")
            if status == "available":
                # 从已验证的内存项中直接取出完整 data_uri，避免 64KB 切片循环
                data_uri = self._extract_chat_media_uri(params, conversation_id, message_id)
                payload = _decode_png_data_uri(data_uri)
                asset = result.get("asset") or {}
                digest = str(asset.get("sha256") or hashlib.sha256(payload).hexdigest())
                meta = {
                    "etag": digest,
                    "width": asset.get("width"),
                    "height": asset.get("height"),
                    "animated": bool(asset.get("animated")),
                    "source": str(asset.get("source_quality") or "local_cache"),
                }
                self.binary_cache.put(cache_key, payload, meta)
                return payload, meta
            if status != "loading":
                code = str(result.get("error_code") or f"media_{status or 'unavailable'}")
                message = str(result.get("reason") or "此图片暂不可用。")
                raise BackendError(code, message)
            if time.monotonic() >= deadline:
                raise BackendError("media_timeout", "图片正在恢复中，请稍后重试。")
            time.sleep(ASSET_POLL_INTERVAL_SECONDS)
        raise BackendError("server_stopping", "后台服务正在关闭。")

    def _extract_chat_media_uri(self, binding: dict, conversation_id: str, message_id: str) -> str:
        """从已就绪的聊天媒体缓存项直接读取完整 PNG Data URI。"""
        with self.backend._lock:
            value = self.backend._chat_bound_locked(binding)
            with self.backend._chat_media_guard:
                state = self.backend._chat_media_state
                if state is not None and state.value is value:
                    with state.lock:
                        item = state.items.get((conversation_id, message_id))
                        if item and item.get("status") == "available" and item.get("data_uri"):
                            return item["data_uri"]
        raise BackendError("asset_not_found", "图片预览缓存已过期，请重试。")

    def _resolve_chat_media_full(
        self,
        account_id: str,
        generation: int,
        cache_revision: str,
        conversation_id: str,
        message_id: str,
        *,
        retry: bool = False,
    ) -> tuple[bytes, dict] | None:
        """优先读取聊天消息对应的本机完整无损原图（含动态 GIF），失败时返回 None 由调用方回落缩略图。"""
        cache_key = ("chat-media-full", account_id, generation, cache_revision, conversation_id, message_id)
        if not retry:
            cached = self.binary_cache.get(cache_key)
            if cached is not None:
                return cached
        params = {
            "account_id": account_id,
            "source_generation": generation,
            "cache_revision": cache_revision,
            "conversation_id": conversation_id,
            "message_id": message_id,
            "retry": retry,
        }
        deadline = time.monotonic() + ASSET_WAIT_TIMEOUT_SECONDS
        first = True
        try:
            while not self.stop_event.is_set():
                current = params if first else {**params, "retry": False}
                first = False
                result = self.backend.open_chat_media(current)
                status = result.get("status")
                if status == "available":
                    raw_path = result.get("path")
                    if not isinstance(raw_path, str) or not raw_path:
                        return None
                    file_path = Path(raw_path)
                    if not file_path.is_file() or file_path.stat().st_size > MAX_FULL_IMAGE_BYTES:
                        return None
                    payload = file_path.read_bytes()
                    ext = sns_file_type(payload[:32])
                    mime = IMAGE_MIME_BY_EXT.get(ext or "")
                    if not mime:
                        return None
                    asset_info = result.get("asset") or {}
                    digest = str(asset_info.get("sha256") or hashlib.sha256(payload).hexdigest())
                    meta = {
                        "etag": digest,
                        "mime_type": mime,
                        "source": "local_full",
                        "animated": bool(asset_info.get("animated") or ext == "gif"),
                    }
                    self.binary_cache.put(cache_key, payload, meta)
                    return payload, meta
                if status != "loading" or time.monotonic() >= deadline:
                    return None
                time.sleep(ASSET_POLL_INTERVAL_SECONDS)
        except Exception:
            return None
        return None

    def _download_moments_full_url(self, media: dict, cancel) -> bytes | None:
        """仅针对腾讯 CDN 合法图片原图地址下载并解密高清原图字节（跳过视频与外部链接）。"""
        if media.get("type") == "6":
            return None
        raw_url = str(media.get("url") or "").strip()
        if not raw_url or not allowed_cdn(raw_url):
            return None
        if any(token in raw_url.lower() for token in ("snsvideodownload", ".mp4", "/video")):
            return None
        attrs = media.get("url_attributes") or {}
        target = _checked_cdn(cdn_url(raw_url, attrs))
        req = Request(
            target,
            headers={
                "User-Agent": "MicroMessenger Client",
                "Referer": "https://weixin.qq.com/",
                "Accept": "image/*,*/*;q=0.8",
            },
        )
        opener = build_opener(_ThumbnailRedirects(cancel))
        with opener.open(req, timeout=15) as resp:
            _checked_cdn(resp.geturl())
            length = resp.headers.get("Content-Length")
            if length is not None and (not str(length).isdigit() or int(length) > MAX_FULL_IMAGE_BYTES):
                return None
            payload = bytearray()
            reader = getattr(resp, "read1", None) or resp.read
            while True:
                if cancel.is_set():
                    return None
                chunk = reader(131072)
                if not chunk:
                    break
                payload.extend(chunk)
                if len(payload) > MAX_FULL_IMAGE_BYTES:
                    return None
            if length is not None and len(payload) != int(length):
                return None
            data = bytes(payload)
        if sns_file_type(data[:32]) is None:
            seed = attrs.get("key") or (media.get("thumb_attributes") or {}).get("key")
            if not seed:
                return None
            data = decrypt_sns_media(data, seed, False, cancel=cancel)
        return data if sns_file_type(data[:32]) in IMAGE_MIME_BY_EXT else None

    def _resolve_moments_full_image(
        self,
        account_id: str,
        generation: int,
        preview_revision: str,
        album_id: str,
        asset_id: str,
        *,
        allow_remote: bool,
        retry: bool,
    ) -> tuple[bytes, dict] | None:
        """优先返回朋友圈原图（本机已导出原图 -> 微信本地缓存原图 -> 腾讯 CDN 解密原图），不可用时返回 None 回落缩略图。"""
        cache_key = ("moments-full", account_id, generation, preview_revision, album_id, asset_id)
        if not retry:
            cached = self.binary_cache.get(cache_key)
            if cached is not None:
                return cached
        binding = {
            "account_id": account_id,
            "source_generation": generation,
            "preview_revision": preview_revision,
            "album_id": album_id,
        }
        try:
            with self.backend._lock:
                value, bound_album_id = self.backend._moments_bound_locked(binding, True)
            if value.synthetic:
                return None
            with closing(sqlite3.connect(value.database.as_uri() + "?mode=ro", uri=True)) as conn:
                row = conn.execute(
                    "SELECT reference FROM assets WHERE asset_id=? AND album_id=?",
                    (asset_id, bound_album_id),
                ).fetchone()
            if row is None:
                return None
            reference = json.loads(row[0])
            if reference.get("kind") != "thumb":
                return None
            media = reference.get("media") or {}
            if media.get("synthetic") or media.get("type") == "6":
                return None

            cancel = _AssetCancel(value.stopped, time.monotonic() + 20.0)
            payload: bytes | None = None
            source_label = ""

            # 1. 优先复用本机已导出归档中的完整原图
            saved = reference.get("saved")
            if isinstance(saved, dict) and saved.get("root") and saved.get("path"):
                try:
                    root_path = Path(saved["root"])
                    candidate = _read_local(root_path / saved["path"], root_path, cancel, MAX_FULL_IMAGE_BYTES)
                    if (
                        len(candidate) == saved.get("size")
                        and hashlib.sha256(candidate).hexdigest() == saved.get("sha256")
                        and sns_file_type(candidate[:32]) in IMAGE_MIME_BY_EXT
                    ):
                        payload = candidate
                        source_label = "saved_archive_full"
                except Exception:
                    pass

            # 2. 其次查找本机微信缓存中原图 MD5 匹配文件
            attrs = media.get("url_attributes") or {}
            checksum = str(attrs.get("md5") or "").lower()
            if payload is None and value.account_root is not None and re.fullmatch(r"[a-f0-9]{32}", checksum):
                for relative in ("cache", "sns"):
                    base_dir = value.account_root / relative
                    for folder in (base_dir, base_dir / checksum[:2]):
                        for suffix in ("", ".jpg", ".png", ".jpeg", ".webp", ".gif", ".dat"):
                            candidate_path = folder / (checksum + suffix)
                            try:
                                raw = _read_local(candidate_path, base_dir, cancel, MAX_FULL_IMAGE_BYTES)
                                seed = attrs.get("key") or (media.get("thumb_attributes") or {}).get("key")
                                if sns_file_type(raw[:32]) is None and seed:
                                    raw = decrypt_sns_media(raw, seed, False, cancel=cancel)
                                if hashlib.md5(raw).hexdigest() == checksum and sns_file_type(raw[:32]) in IMAGE_MIME_BY_EXT:
                                    payload = raw
                                    source_label = "local_cache_full"
                                    break
                            except Exception:
                                continue
                        if payload is not None:
                            break
                    if payload is not None:
                        break

            # 3. 本机未缓存且允许远端时，从腾讯 CDN 拉取并纯 Python 解密完整原图
            if payload is None and allow_remote:
                payload = self._download_moments_full_url(media, cancel)
                if payload is not None:
                    source_label = "remote_full"

            if payload is None:
                return None
            ext = sns_file_type(payload[:32])
            mime = IMAGE_MIME_BY_EXT.get(ext or "")
            if not mime:
                return None
            digest = hashlib.sha256(payload).hexdigest()
            meta = {
                "etag": digest,
                "mime_type": mime,
                "source": source_label,
                "can_load_remote": True,
            }
            self.binary_cache.put(cache_key, payload, meta)
            return payload, meta
        except Exception:
            return None

    def resolve_moments_asset_binary(self, query: dict[str, list[str]]) -> tuple[bytes, dict]:
        """在服务端等待朋友圈头像、缩略图或高清原图就绪并直接返回原生图像二进制流。"""
        account_id = (query.get("account_id") or [""])[0]
        generation = _parse_int((query.get("source_generation") or [None])[0], "source_generation")
        preview_revision = (query.get("preview_revision") or [""])[0]
        album_id = (query.get("album_id") or [""])[0]
        asset_id = (query.get("asset_id") or [""])[0]
        allow_remote = _parse_bool((query.get("allow_remote") or [""])[0])
        retry = _parse_bool((query.get("retry") or [""])[0])
        full = _parse_bool((query.get("full") or [""])[0])

        if full:
            full_result = self._resolve_moments_full_image(
                account_id, generation, preview_revision, album_id, asset_id,
                allow_remote=allow_remote, retry=retry,
            )
            if full_result is not None:
                return full_result

        cache_key = ("moments-asset", account_id, generation, preview_revision, album_id, asset_id)
        if not retry:
            cached = self.binary_cache.get(cache_key)
            if cached is not None:
                return cached

        params = {
            "account_id": account_id,
            "source_generation": generation,
            "preview_revision": preview_revision,
            "album_id": album_id,
            "asset_id": asset_id,
            "offset": 0,
            "limit": 65536,
            "allow_remote": allow_remote,
            "retry": retry,
        }
        deadline = time.monotonic() + ASSET_WAIT_TIMEOUT_SECONDS
        acquired = False
        while not self.stop_event.is_set():
            if self._moments_media_slots.acquire(timeout=0.1):
                acquired = True
                break
            if time.monotonic() >= deadline:
                raise BackendError("media_timeout", "图片加载超时，请重试。")
        if not acquired:
            raise BackendError("server_stopping", "后台服务正在关闭。")
        try:
            # 排队后二次检查缓存，避免同图并发请求重复进入后端解码
            if not retry:
                cached = self.binary_cache.get(cache_key)
                if cached is not None:
                    return cached
            first = True
            while not self.stop_event.is_set():
                current_params = params if first else {**params, "retry": False}
                first = False
                result = self.backend.moments_asset(current_params)
                status = result.get("status")
                if status == "available":
                    data_uri = self._extract_moments_asset_uri(params, asset_id)
                    payload = _decode_png_data_uri(data_uri)
                    asset = result.get("asset") or {}
                    digest = str(asset.get("sha256") or hashlib.sha256(payload).hexdigest())
                    meta = {
                        "etag": digest,
                        "width": asset.get("width"),
                        "height": asset.get("height"),
                        "source": str(asset.get("source") or "local_cache"),
                        "can_load_remote": bool(result.get("can_load_remote")),
                    }
                    self.binary_cache.put(cache_key, payload, meta)
                    return payload, meta
                if status != "loading":
                    can_remote = bool(result.get("can_load_remote"))
                    error = BackendError(
                        "asset_missing" if status == "missing" else f"asset_{status or 'error'}",
                        str(result.get("reason") or "本机暂未取得此图片。"),
                    )
                    error.can_load_remote = can_remote  # type: ignore[attr-defined]
                    raise error
                if time.monotonic() >= deadline:
                    raise BackendError("media_timeout", "图片加载超时，请重试。")
                time.sleep(ASSET_POLL_INTERVAL_SECONDS)
            raise BackendError("server_stopping", "后台服务正在关闭。")
        finally:
            self._moments_media_slots.release()

    def _extract_moments_asset_uri(self, binding: dict, asset_id: str) -> str:
        """从朋友圈预览资产表直接读取完整 PNG Data URI。"""
        with self.backend._lock:
            value, album_id = self.backend._moments_bound_locked(binding, True)
        with value.lock:
            item = value.assets.get(asset_id)
            if item is not None and item.album_id == album_id and item.status == "available" and item.text:
                return item.text
        raise BackendError("asset_not_found", "图片预览缓存已过期，请重试。")

    def request_shutdown(self) -> None:
        """异步触发 HTTP 服务停止与后台资源安全释放。"""
        with self._shutdown_once:
            if self._shutting_down:
                return
            self._shutting_down = True
        self.stop_event.set()
        self.events.close()
        self.binary_cache.clear()
        threading.Thread(target=self._finish_shutdown, name="desktop-server-shutdown", daemon=True).start()

    def _finish_shutdown(self) -> None:
        try:
            self.shutdown()
        finally:
            self.backend.shutdown()


class ArchiveRequestHandler(BaseHTTPRequestHandler):
    """处理并发 JSON RPC、SSE 事件流与二进制图片直出的 HTTP 处理器。"""

    protocol_version = "HTTP/1.1"
    server: ArchiveHTTPServer

    def log_message(self, format: str, *args) -> None:
        # 静默默认访问日志，避免污染标准错误或造成 I/O 损耗
        return

    def _apply_cors_headers(self) -> None:
        origin = self.headers.get("Origin", "")
        if _is_trusted_origin(origin, self.server.allowed_origins):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Archive-Token")
            self.send_header("Access-Control-Expose-Headers", "ETag, X-Media-Width, X-Media-Height, X-Media-Source, X-Media-Animated, X-Media-Can-Remote")

    def _same_origin_url(self) -> str:
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}"

    def _has_session_cookie(self) -> bool:
        raw_cookie = self.headers.get("Cookie", "")
        if not raw_cookie or SESSION_COOKIE_NAME not in raw_cookie:
            return False
        jar = SimpleCookie()
        try:
            jar.load(raw_cookie)
        except Exception:
            return False
        morsel = jar.get(SESSION_COOKIE_NAME)
        return bool(morsel is not None and morsel.value and hmac.compare_digest(morsel.value, self.server.token))

    def _authorized(
        self,
        query: dict[str, list[str]] | None = None,
        allow_query_token: bool = False,
        *,
        require_same_origin_for_cookie: bool = False,
    ) -> bool:
        header_token = self.headers.get("X-Archive-Token", "")
        if header_token and hmac.compare_digest(header_token, self.server.token):
            return True
        if allow_query_token and query:
            query_token = (query.get("token") or [""])[0]
            if query_token and hmac.compare_digest(query_token, self.server.token):
                return True
        if self.server.static_dir is not None and self._has_session_cookie():
            if require_same_origin_for_cookie:
                origin = self.headers.get("Origin", "")
                if origin and origin != self._same_origin_url():
                    return False
                fetch_site = self.headers.get("Sec-Fetch-Site", "").lower()
                if fetch_site and fetch_site not in {"same-origin", "none"}:
                    return False
            return True
        return False

    def _handle_static_file(self, url_path: str) -> None:
        """向已通过一次性引导认证的本地原生宿主提供静态前端文件（自动跟随热更新目录）。"""
        static_root = self.server.get_active_static_dir()
        if static_root is None:
            self._send_json(404, {"ok": False, "error": {"code": "not_found", "message": "未找到请求的接口。"}})
            return
        if not self._has_session_cookie():
            self._send_json(403, {"ok": False, "error": {"code": "unauthorized", "message": "缺少有效会话凭据。"}})
            return
        rel = unquote(url_path).lstrip("/")
        if not rel or rel.endswith("/"):
            rel = "index.html"
        if "\x00" in rel or "\\" in rel or ".." in Path(rel).parts:
            self._send_json(403, {"ok": False, "error": {"code": "forbidden", "message": "路径无效。"}})
            return
        try:
            target = (static_root / rel).resolve()
        except (OSError, ValueError):
            self._send_json(404, {"ok": False, "error": {"code": "not_found", "message": "文件不存在。"}})
            return
        if not target.is_relative_to(static_root) or not target.is_file():
            # SPA 路由回落至 index.html（仅限不含扩展名的路径）
            if "." not in Path(rel).name and (static_root / "index.html").is_file():
                target = (static_root / "index.html").resolve()
            else:
                self._send_json(404, {"ok": False, "error": {"code": "not_found", "message": "文件不存在。"}})
                return
        payload = target.read_bytes()
        suffix = target.suffix.lower()
        content_type = STATIC_CONTENT_TYPES.get(suffix) or (mimetypes.guess_type(target.name)[0] or "application/octet-stream")
        cache_control = "no-store" if suffix == ".html" else "public, max-age=31536000, immutable"
        try:
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", cache_control)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            self.close_connection = True
            return
        self._safe_write(payload)

    def _safe_write(self, data: bytes) -> None:
        """安全写出响应体，客户端主动取消或滚动断开连接时静默忽略。"""
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            self.close_connection = True

    def _send_json(self, status_code: int, payload: dict, extra_headers: dict[str, str] | None = None) -> None:
        body = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
        try:
            self.send_response(status_code)
            self._apply_cors_headers()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if extra_headers:
                for key, value in extra_headers.items():
                    self.send_header(key, value)
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            self.close_connection = True
            return
        self._safe_write(body)

    def _send_binary_png(self, payload: bytes, meta: dict) -> None:
        etag = f'"{meta["etag"]}"' if meta.get("etag") else ""
        try:
            if etag and self.headers.get("If-None-Match") == etag:
                self.send_response(304)
                self._apply_cors_headers()
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", "private, max-age=3600, immutable")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self._apply_cors_headers()
            self.send_header("Content-Type", str(meta.get("mime_type") or "image/png"))
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "private, max-age=3600, immutable")
            self.send_header("X-Content-Type-Options", "nosniff")
            if etag:
                self.send_header("ETag", etag)
            if meta.get("width"):
                self.send_header("X-Media-Width", str(meta["width"]))
            if meta.get("height"):
                self.send_header("X-Media-Height", str(meta["height"]))
            if meta.get("source"):
                self.send_header("X-Media-Source", str(meta["source"]))
            if meta.get("animated"):
                self.send_header("X-Media-Animated", "1")
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            self.close_connection = True
            return
        self._safe_write(payload)

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self._apply_cors_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query, keep_blank_values=True)

        if parsed.path == "/api/health":
            self._send_json(200, {"ok": True})
            return

        if parsed.path == "/api/events":
            if not self._authorized(query, allow_query_token=True):
                self._send_json(401, {"ok": False, "error": {"code": "unauthorized", "message": "缺少有效访问令牌。"}})
                return
            self._handle_sse()
            return

        if parsed.path.startswith("/api/binary/"):
            if not self._authorized(query, allow_query_token=True):
                self._send_json(401, {"ok": False, "error": {"code": "unauthorized", "message": "缺少有效访问令牌。"}})
                return
            self._handle_binary(parsed.path, query)
            return

        if self.server.static_dir is not None and not parsed.path.startswith("/api/"):
            if parsed.path == "/" and "boot" in query:
                boot_candidate = (query.get("boot") or [""])[0]
                if self.server.consume_boot_code(boot_candidate):
                    try:
                        self.send_response(302)
                        self.send_header("Location", "/")
                        self.send_header(
                            "Set-Cookie",
                            f"{SESSION_COOKIE_NAME}={self.server.token}; HttpOnly; SameSite=Strict; Path=/",
                        )
                        self.send_header("Cache-Control", "no-store")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                        self.close_connection = True
                    return
                self._send_json(403, {"ok": False, "error": {"code": "unauthorized", "message": "引导凭据无效或已失效。"}})
                return
            self._handle_static_file(parsed.path)
            return

        self._send_json(404, {"ok": False, "error": {"code": "not_found", "message": "未找到请求的接口。"}})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        if not parsed.path.startswith("/api/rpc/"):
            self._send_json(404, {"ok": False, "error": {"code": "not_found", "message": "未找到请求的接口。"}})
            return
        if not self._authorized(require_same_origin_for_cookie=True):
            self._send_json(401, {"ok": False, "error": {"code": "unauthorized", "message": "缺少有效访问令牌。"}})
            return

        method = parsed.path[len("/api/rpc/"):]
        if method not in ALLOWED_METHODS:
            self._send_json(404, {"ok": False, "error": {"code": "unknown_method", "message": "无法识别此后台操作。"}})
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(400, {"ok": False, "error": {"code": "invalid_request", "message": "请求长度无效。"}})
            return
        if length < 0 or length > MAX_BODY_BYTES:
            self._send_json(413, {"ok": False, "error": {"code": "request_too_large", "message": "请求内容过长。"}})
            return

        raw_body = self.rfile.read(length) if length > 0 else b"{}"
        try:
            params = json.loads(raw_body.decode("utf-8")) if raw_body.strip() else {}
        except (UnicodeError, ValueError, RecursionError):
            self._send_json(400, {"ok": False, "error": {"code": "invalid_json", "message": "请求不是有效的 JSON。"}})
            return
        if not isinstance(params, dict):
            self._send_json(400, {"ok": False, "error": {"code": "invalid_params", "message": "请求参数必须是对象。"}})
            return

        if method == "shutdown":
            self._send_json(200, {"ok": True, "value": {"closed": True}})
            self.server.request_shutdown()
            return

        if method.startswith("update."):
            try:
                result = self.server.handle_update_rpc(method, params)
                self._send_json(200, {"ok": True, "value": result})
            except UpdateError as err:
                self._send_json(200, {"ok": False, "error": {"code": err.code, "message": err.message}})
            except Exception as error:
                self._send_json(200, {"ok": False, "error": public_error(error)})
            return

        try:
            cache_reset_method = method in {"disconnect", "connect", "select_account"}
            if cache_reset_method:
                self.server.binary_cache.clear()
            result = self.server.backend.dispatch(method, params)
            if cache_reset_method:
                self.server.binary_cache.clear()
            self._send_json(200, {"ok": True, "value": result})
        except Exception as error:
            self._send_json(200, {"ok": False, "error": public_error(error)})

    def _handle_binary(self, route: str, query: dict[str, list[str]]) -> None:
        try:
            if route == "/api/binary/chat-avatar":
                payload, meta = self.server.resolve_chat_avatar_binary(query)
            elif route == "/api/binary/chat-media":
                payload, meta = self.server.resolve_chat_media_binary(query)
            elif route == "/api/binary/moments-asset":
                payload, meta = self.server.resolve_moments_asset_binary(query)
            else:
                self._send_json(404, {"ok": False, "error": {"code": "not_found", "message": "未知资源类型。"}})
                return
            self._send_binary_png(payload, meta)
        except Exception as error:
            err = public_error(error)
            code = err.get("code", "operation_failed")
            status = 404 if code in {"asset_not_found", "asset_missing", "media_missing", "media_unsupported"} else 400
            extra = {}
            if getattr(error, "can_load_remote", False):
                extra["X-Media-Can-Remote"] = "1"
            self._send_json(status, {"ok": False, "error": err}, extra_headers=extra)

    def _handle_sse(self) -> None:
        self.send_response(200)
        self._apply_cors_headers()
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        subscriber = self.server.events.subscribe()
        try:
            self.wfile.write(b"event: ready\ndata: {\"ok\":true}\n\n")
            self.wfile.flush()
            while not self.server.stop_event.is_set():
                try:
                    payload = subscriber.get(timeout=15.0)
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    continue
                if payload is None:
                    break
                frame = f"event: backend\ndata: {payload}\n\n".encode("utf-8")
                self.wfile.write(frame)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            self.server.events.unsubscribe(subscriber)
            self.close_connection = True


def _watch_parent_process(parent_pid: int, server: ArchiveHTTPServer) -> None:
    """监听宿主进程存活状态，宿主意外终止时自动收尾退出，避免残留后台进程。"""
    if parent_pid <= 0:
        return
    if sys.platform == "win32":
        SYNCHRONIZE = 0x00100000
        WAIT_OBJECT_0 = 0x00000000
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(SYNCHRONIZE, False, parent_pid)
        if not handle:
            server.request_shutdown()
            return
        try:
            while not server.stop_event.is_set():
                result = kernel32.WaitForSingleObject(handle, 500)
                if result == WAIT_OBJECT_0:
                    server.request_shutdown()
                    return
        finally:
            kernel32.CloseHandle(handle)
    else:
        while not server.stop_event.is_set():
            try:
                os.kill(parent_pid, 0)
            except OSError:
                server.request_shutdown()
                return
            time.sleep(0.5)


def start_server(
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    demo: bool = False,
    data_dir: str | None = None,
    bundle_dir: str | None = None,
    cache_dir: str | None = None,
    token: str | None = None,
    allowed_origins: frozenset[str] = frozenset(),
    static_dir: str | Path | None = None,
    app_dir: str | Path | None = None,
    parent_pid: int = 0,
    backend: DesktopBackend | None = None,
    updater: UpdateManager | None = None,
) -> ArchiveHTTPServer:
    """创建并绑定本地并发后台服务实例（供命令行及测试复用）。"""
    instance = backend or DesktopBackend(demo=demo, data_dir=data_dir, bundle_dir=bundle_dir, cache_dir=cache_dir)
    secret = token or secrets.token_urlsafe(32)
    static_path = Path(static_dir).resolve() if static_dir else None
    app_path = Path(app_dir).resolve() if app_dir else None
    return ArchiveHTTPServer(
        (host, port),
        backend=instance,
        token=secret,
        allowed_origins=allowed_origins,
        static_dir=static_path,
        app_dir=app_path,
        parent_pid=parent_pid,
        updater=updater,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="微信归档并发本地 HTTP + 二进制流后台服务")
    parser.add_argument("--demo", action="store_true", help="使用合成演示数据，不读取真实微信")
    parser.add_argument("--port", type=int, default=0, help="监听端口，默认 0 由系统分配")
    parser.add_argument("--token", default="", help="可选固定开发令牌，生产模式默认随机生成")
    parser.add_argument("--data-dir", default=None, help="后台设置与临时缓存目录")
    parser.add_argument("--cache-dir", default=None, help="持久解密数据库缓存目录")
    parser.add_argument("--bundle-dir", default=None, help="资源根目录")
    parser.add_argument("--static-dir", default=None, help="可选原生 WebView2 宿主托管的静态前端目录")
    parser.add_argument("--app-dir", default=None, help="可选原生宿主安装根目录（用于完整包自动升级）")
    parser.add_argument("--parent-pid", type=int, default=0, help="宿主进程 PID，宿主退出时自动停止")
    parser.add_argument("--allow-origin", action="append", default=[], help="额外允许的本地开发 Origin")
    args = parser.parse_args(argv)

    protocol_out = sys.stdout
    server = start_server(
        host="127.0.0.1",
        port=args.port,
        demo=args.demo,
        data_dir=args.data_dir,
        bundle_dir=args.bundle_dir,
        cache_dir=args.cache_dir,
        token=args.token or None,
        allowed_origins=frozenset(args.allow_origin),
        static_dir=args.static_dir,
        app_dir=args.app_dir,
        parent_pid=args.parent_pid,
    )
    actual_host, actual_port = server.server_address[:2]

    if args.parent_pid > 0:
        threading.Thread(
            target=_watch_parent_process,
            args=(args.parent_pid, server),
            name="parent-process-watcher",
            daemon=True,
        ).start()

    handshake = {
        "ready": True,
        "host": actual_host,
        "port": actual_port,
        "token": server.token,
        "demo": args.demo,
        "app_name": APP_NAME,
        "version": APP_VERSION,
        "protocol_version": PROTOCOL_VERSION,
    }
    if server.boot_code:
        handshake["boot_code"] = server.boot_code
    # 直接以 UTF-8 纯 ASCII 字节写入握手行，免疫 Windows 冻结进程默认 GBK 代码页问题
    handshake_bytes = (json.dumps(handshake, ensure_ascii=True, separators=(",", ":")) + "\n").encode("utf-8")
    if hasattr(protocol_out, "buffer"):
        protocol_out.buffer.write(handshake_bytes)
        protocol_out.buffer.flush()
    else:
        protocol_out.write(handshake_bytes.decode("ascii"))
        protocol_out.flush()

    with redirect_stdout(sys.stderr):
        try:
            server.serve_forever(poll_interval=0.2)
        except KeyboardInterrupt:
            pass
        finally:
            server.stop_event.set()
            server.events.close()
            server.server_close()
            server.backend.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
