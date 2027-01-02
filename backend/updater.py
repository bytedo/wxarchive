"""基于仓库 CHANGELOG.md 与 GitHub Release 的应用内检测更新与双通道热更新引擎。

核心设计（纯标准库实现，零第三方依赖）：
1. 仓库文件直接检测：每次启动直接读取仓库根目录的 ``CHANGELOG.md``
   （``https://raw.githubusercontent.com/<repo>/<branch>/CHANGELOG.md``，走 CDN 零 API 限流），
   解析首个 ``## X.Y.Z`` 版本标题、更新内容及可选 HTML 兼容注释
   （``<!-- update: min_backend=X.Y.Z; protocol=1 -->``）。
2. 按需拉取 Release 完整性清单：仅当检测到新版本高于当前生效版本时，再从对应
   GitHub Release 拉取 ``SHA256SUMS.json``（若暂未就绪则回落 GitHub Release API），
   获取热更包与完整包的精确下载地址、体积与强制 SHA-256 摘要。
3. 智能双通道升级：
   - ``hot_ui``（秒级前端热更新）：当新版兼容当前核心版本与协议版本且存在
     ``wxarchive_ui_vX.Y.Z.zip`` 时，下载并强制校验 SHA-256 与防目录穿越解压，
     原地切换静态服务目录并一键刷新生效，无需重启进程。
   - ``full_package``（完整便携包一键升级）：当后端或原生宿主有升级时，下载并校验
     ``wxarchive_vX.Y.Z_Windows_x64.zip``，由受控隐藏脚本在宿主退出后执行带备份回滚的
     原子文件替换并自动重启新版。
4. 安全与隐私边界：
   - 严格 HTTPS + GitHub 官方域名白名单（逐跳校验重定向）；
   - 强制 SHA-256 校验与 ZipSlip / 符号链接防护；
   - 支持一键恢复内置界面；核心包升级后旧热更自动失效；
   - ``--demo`` 模式下绝不主动发起外网请求，确保测试与自检 100% 离线确定性。
"""
from __future__ import annotations

import copy
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
import uuid
import zipfile

from version import (
    APP_NAME,
    APP_VERSION,
    CHANGELOG_FILENAME,
    GITHUB_BRANCH,
    GITHUB_REPO,
    RELEASE_SLUG,
    UI_HOT_PACKAGE_PREFIX,
)

TIMEZONE = dt.timezone(dt.timedelta(hours=8))
MANIFEST_SCHEMA_VERSION = 1
MAX_CHANGELOG_BYTES = 512 * 1024
MAX_CHECKSUM_BYTES = 256 * 1024
MAX_HOT_UI_BYTES = 32 * 1024 * 1024
MAX_FULL_PACKAGE_BYTES = 256 * 1024 * 1024
CHECK_CACHE_TTL_SECONDS = 120.0
REQUEST_TIMEOUT_SECONDS = 15.0
DOWNLOAD_TIMEOUT_SECONDS = 30.0
MAX_REDIRECTS = 6

ALLOWED_GITHUB_HOSTS = frozenset({
    "github.com",
    "api.github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "github-releases.githubusercontent.com",
    "codeload.github.com",
    "raw.githubusercontent.com",
})

SEMVER_RE = re.compile(
    r"^v?(?P<major>\d+)\.(?P<minor>\d+)\.(?P<patch>\d+)(?:-(?P<pre>[0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$"
)
CHANGELOG_HEADING_RE = re.compile(
    r"^##\s+v?(?P<version>\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?)(?:\s*\((?P<date>[^)]+)\))?\s*$",
    re.MULTILINE,
)
UPDATE_META_COMMENT_RE = re.compile(r"<!--\s*update\s*:(?P<body>.*?)-->", re.IGNORECASE | re.DOTALL)


class UpdateError(Exception):
    """可控的更新业务错误，向前端返回清晰可读的中文提示。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _now_iso() -> str:
    return dt.datetime.now(TIMEZONE).isoformat(timespec="seconds")


def parse_semver(raw: str) -> tuple[int, int, int, int, tuple[tuple[int, int | str], ...]] | None:
    """解析语义化版本号用于严格排序比较（正式版大于同号预发布版）。"""
    if not isinstance(raw, str):
        return None
    m = SEMVER_RE.fullmatch(raw.strip())
    if not m:
        return None
    major, minor, patch = int(m.group("major")), int(m.group("minor")), int(m.group("patch"))
    pre = m.group("pre")
    if not pre:
        return (major, minor, patch, 1, ())
    parts: list[tuple[int, int | str]] = []
    for token in pre.split("."):
        if token.isdigit():
            parts.append((0, int(token)))
        else:
            parts.append((1, token.lower()))
    return (major, minor, patch, 0, tuple(parts))


def compare_versions(left: str, right: str) -> int:
    """比较两个语义化版本号：left > right 返回 1，相等返回 0，left < right 返回 -1。"""
    a = parse_semver(left)
    b = parse_semver(right)
    if a is None or b is None:
        if left.strip().lstrip("v") == right.strip().lstrip("v"):
            return 0
        return 1 if left.strip() > right.strip() else -1
    if a == b:
        return 0
    return 1 if a > b else -1


def parse_changelog_latest(markdown_text: str, *, default_protocol: int = 1) -> dict[str, Any]:
    """解析仓库 CHANGELOG.md 中首个版本段落，提取版本号、发布日期、兼容元信息与更新说明。"""
    if not isinstance(markdown_text, str) or not markdown_text.strip():
        raise UpdateError("invalid_changelog", "仓库更新日志为空，无法识别最新版本。")
    matches = list(CHANGELOG_HEADING_RE.finditer(markdown_text))
    if not matches:
        raise UpdateError("invalid_changelog", "未能在 CHANGELOG.md 中识别有效的语义化版本标题。")
    first = matches[0]
    version = first.group("version").strip()
    published_at = (first.group("date") or "").strip()
    body_start = first.end()
    body_end = matches[1].start() if len(matches) > 1 else len(markdown_text)
    raw_body = markdown_text[body_start:body_end]

    min_backend = version
    protocol_version = default_protocol
    meta_match = UPDATE_META_COMMENT_RE.search(raw_body)
    if meta_match:
        pairs = re.findall(r"([a-zA-Z_][a-zA-Z0-9_]*)\s*=\s*([^\s;,]+)", meta_match.group("body"))
        meta_map = {k.lower(): v.strip() for k, v in pairs}
        if meta_map.get("min_backend") and parse_semver(meta_map["min_backend"]) is not None:
            min_backend = meta_map["min_backend"].lstrip("vV")
        if meta_map.get("protocol") and meta_map["protocol"].isdigit():
            protocol_version = int(meta_map["protocol"])

    # 移除所有 HTML 注释行，向用户呈现整洁的更新内容文本
    clean_body = re.sub(r"<!--.*?-->", "", raw_body, flags=re.DOTALL).strip()
    return {
        "version": version,
        "tag": f"v{version}",
        "published_at": published_at,
        "min_backend_version": min_backend,
        "protocol_version": protocol_version,
        "notes": clean_body[:6000],
    }


def validate_github_url(url: str) -> str:
    """校验更新检测与下载地址是否属于受信任的 HTTPS GitHub 官方域名。"""
    if not isinstance(url, str) or not url or len(url) > 4096 or re.search(r"[\x00-\x20\x7f]", url):
        raise UpdateError("invalid_update_url", "更新地址格式无效。")
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    if (
        parsed.scheme != "https"
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port not in {None, 443}
        or not host
    ):
        raise UpdateError("untrusted_update_url", "拒绝访问非 HTTPS 或不受信任的更新地址。")
    allowed = any(host == h or host.endswith("." + h) for h in ALLOWED_GITHUB_HOSTS)
    if not allowed:
        raise UpdateError("untrusted_update_url", f"更新地址不在 GitHub 官方白名单内：{host}")
    return url


class _SafeGitHubRedirects(HTTPRedirectHandler):
    """逐跳校验重定向目标域名，防止开放重定向绕过白名单。"""

    def __init__(self, max_redirects: int = MAX_REDIRECTS):
        super().__init__()
        self._count = 0
        self._max_redirects = max_redirects

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self._count += 1
        if self._count > self._max_redirects:
            raise UpdateError("redirect_limit", "更新地址跳转次数过多。")
        resolved = validate_github_url(urljoin(req.full_url, newurl))
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _http_get_bytes(url: str, *, max_bytes: int, timeout: float = REQUEST_TIMEOUT_SECONDS) -> bytes:
    """安全下载小体积文本/JSON，强制体积上限与域名白名单。"""
    target = validate_github_url(url)
    req = Request(
        target,
        headers={
            "User-Agent": f"wxarchive/{APP_VERSION} (Windows)",
            "Accept": "text/plain, application/json, application/vnd.github+json, */*;q=0.8",
            "Cache-Control": "no-cache",
        },
    )
    opener = build_opener(_SafeGitHubRedirects())
    with opener.open(req, timeout=timeout) as resp:
        validate_github_url(resp.geturl())
        content_len = resp.headers.get("Content-Length")
        if content_len and content_len.isdigit() and int(content_len) > max_bytes:
            raise UpdateError("payload_too_large", "更新检测文件体积异常，已中止读取。")
        buf = bytearray()
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            buf.extend(chunk)
            if len(buf) > max_bytes:
                raise UpdateError("payload_too_large", "更新检测文件体积异常，已中止读取。")
        return bytes(buf)


def _http_download_file(
    url: str,
    destination: Path,
    *,
    max_bytes: int,
    expected_sha256: str = "",
    on_progress: Callable[[int, int | None], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[int, str]:
    """流式下载更新压缩包并同步计算 SHA-256，支持进度回调与完整性强制校验。"""
    target = validate_github_url(url)
    req = Request(
        target,
        headers={
            "User-Agent": f"wxarchive/{APP_VERSION} (Windows)",
            "Accept": "application/octet-stream, */*;q=0.8",
        },
    )
    opener = build_opener(_SafeGitHubRedirects())
    digest = hashlib.sha256()
    downloaded = 0
    last_emit = 0.0
    destination.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = destination.with_name(destination.name + f".part-{uuid.uuid4().hex[:8]}")

    try:
        with opener.open(req, timeout=DOWNLOAD_TIMEOUT_SECONDS) as resp:
            validate_github_url(resp.geturl())
            raw_len = resp.headers.get("Content-Length")
            total = int(raw_len) if raw_len and raw_len.isdigit() else None
            if total is not None and total > max_bytes:
                raise UpdateError("download_too_large", "更新包体积超过安全限制，已中止下载。")
            with tmp_path.open("wb") as out:
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        raise UpdateError("cancelled", "已取消下载更新。")
                    chunk = resp.read(131072)
                    if not chunk:
                        break
                    downloaded += len(chunk)
                    if downloaded > max_bytes:
                        raise UpdateError("download_too_large", "更新包体积超过安全限制，已中止下载。")
                    out.write(chunk)
                    digest.update(chunk)
                    now = time.monotonic()
                    if on_progress and (now - last_emit >= 0.12 or (total and downloaded >= total)):
                        last_emit = now
                        on_progress(downloaded, total)
        actual_sha = digest.hexdigest()
        if expected_sha256 and actual_sha.lower() != expected_sha256.strip().lower():
            raise UpdateError("checksum_mismatch", "更新包完整性校验未通过（SHA-256 不一致），已丢弃文件。")
        tmp_path.replace(destination)
        return downloaded, actual_sha
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _safe_extract_zip(zip_path: Path, target_dir: Path, *, max_total_bytes: int) -> None:
    """安全解压 ZIP 到空目标目录，严格防御 ZipSlip、符号链接与解压炸弹。"""
    target_root = target_dir.resolve()
    target_root.mkdir(parents=True, exist_ok=True)
    extracted_bytes = 0
    with zipfile.ZipFile(zip_path, "r") as archive:
        for info in archive.infolist():
            name = info.filename.replace("\\", "/")
            if not name or name.startswith("/") or re.match(r"^[A-Za-z]:", name):
                raise UpdateError("unsafe_archive", "更新包包含非法绝对路径，已中止解压。")
            mode = (info.external_attr >> 16) & 0o170000
            if mode == 0o120000:
                raise UpdateError("unsafe_archive", "更新包包含未允许的符号链接，已中止解压。")
            parts = Path(name).parts
            if ".." in parts or "\x00" in name:
                raise UpdateError("unsafe_archive", "更新包包含目录穿越路径，已中止解压。")
            dest = (target_root / Path(*parts)).resolve()
            if dest != target_root and not dest.is_relative_to(target_root):
                raise UpdateError("unsafe_archive", "更新包目标路径越界，已中止解压。")
            if info.is_dir():
                dest.mkdir(parents=True, exist_ok=True)
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info, "r") as src, dest.open("wb") as dst:
                while True:
                    block = src.read(131072)
                    if not block:
                        break
                    extracted_bytes += len(block)
                    if extracted_bytes > max_total_bytes:
                        raise UpdateError("unsafe_archive", "更新包解压体积超过安全上限。")
                    dst.write(block)


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp-{uuid.uuid4().hex[:8]}")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _read_json_safe(path: Path) -> dict[str, Any]:
    try:
        if not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


class UpdateManager:
    """基于仓库 CHANGELOG.md 与 GitHub Release 的应用内更新协调器。"""

    def __init__(
        self,
        *,
        data_dir: Path,
        bundled_static_dir: Path | None,
        app_dir: Path | None = None,
        core_version: str = APP_VERSION,
        protocol_version: int = 1,
        repo: str = GITHUB_REPO,
        branch: str = GITHUB_BRANCH,
        demo: bool = False,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        on_static_dir_changed: Callable[[Path], None] | None = None,
        fetcher: Callable[[str, int], bytes] | None = None,
        downloader: Callable[..., tuple[int, str]] | None = None,
    ):
        self._lock = threading.RLock()
        self.data_dir = Path(data_dir).resolve()
        self.bundled_static_dir = Path(bundled_static_dir).resolve() if bundled_static_dir else None
        self.app_dir = Path(app_dir).resolve() if app_dir else None
        self.core_version = core_version
        self.protocol_version = protocol_version
        self.repo = repo
        self.branch = branch
        self.demo = demo
        self._on_event = on_event
        self._on_static_dir_changed = on_static_dir_changed
        self._fetcher = fetcher
        self._downloader = downloader

        self.hot_root = self.data_dir / "hot-updates"
        self.active_marker = self.hot_root / "active.json"
        self.upgrade_root = self.data_dir / "pending-upgrade"

        self._active_ui_version: str = core_version
        self._active_hot_dir: Path | None = None
        self._hot_active: bool = False

        self._state: str = "idle"
        self._message: str = ""
        self._progress: float = 0.0
        self._downloaded_bytes: int = 0
        self._total_bytes: int | None = None
        self._last_checked_at: str = ""
        self._last_checked_mono: float = 0.0
        self._latest: dict[str, Any] | None = None
        self._update_mode: str = "none"
        self._staged_full_dir: Path | None = None
        self._staged_version: str = ""
        self._error: dict[str, str] | None = None
        self._worker: threading.Thread | None = None
        self._cancel_event = threading.Event()

        self._load_active_hot_ui()

    def _emit(self) -> None:
        if self._on_event is None:
            return
        try:
            self._on_event({"event": "update", "data": self.status()})
        except Exception:
            pass

    def _load_active_hot_ui(self) -> None:
        """启动时读取已激活的前端热更目录；核心版本变化或文件损坏时自动安全回退。"""
        marker = _read_json_safe(self.active_marker)
        if not marker:
            return
        if marker.get("core_version") != self.core_version:
            try:
                self.active_marker.unlink(missing_ok=True)
            except OSError:
                pass
            return
        ui_ver = str(marker.get("ui_version") or "").strip()
        rel_dir = str(marker.get("dir") or "").strip()
        if not ui_ver or not rel_dir or compare_versions(ui_ver, self.core_version) <= 0:
            return
        candidate = (self.hot_root / rel_dir).resolve()
        if (
            candidate.parent == self.hot_root.resolve()
            and candidate.is_dir()
            and (candidate / "index.html").is_file()
        ):
            self._active_ui_version = ui_ver
            self._active_hot_dir = candidate
            self._hot_active = True

    def active_static_dir(self) -> Path | None:
        """返回当前应提供给 WebView2 的前端静态目录（热更目录优先，缺失时自动回退内置目录）。"""
        with self._lock:
            if self._active_hot_dir and (self._active_hot_dir / "index.html").is_file():
                return self._active_hot_dir
            return self.bundled_static_dir

    def effective_version(self) -> str:
        """返回当前生效版本号（取核心版本与已激活热更前端版本的较大值）。"""
        with self._lock:
            return self._active_ui_version if compare_versions(self._active_ui_version, self.core_version) >= 0 else self.core_version

    def _can_self_replace_full(self) -> bool:
        """判断当前是否运行在可写免安装原生目录中（允许应用内全量自动替换重启）。"""
        if self.app_dir is None:
            return False
        exe_path = self.app_dir / f"{APP_NAME}.exe"
        backend_exe = self.app_dir / "backend" / "MomentsBackendServer.exe"
        if not exe_path.is_file() or not backend_exe.is_file():
            return False
        probe = self.app_dir / f".wxarchive-write-probe-{uuid.uuid4().hex[:8]}"
        try:
            probe.write_bytes(b"ok")
            probe.unlink(missing_ok=True)
            return True
        except OSError:
            return False

    def status(self) -> dict[str, Any]:
        """返回当前版本、热更状态、检测结果与下载进度的线程安全快照。"""
        with self._lock:
            effective = self.effective_version()
            latest_ver = str((self._latest or {}).get("version") or "")
            has_update = bool(latest_ver and compare_versions(latest_ver, effective) > 0)
            return {
                "app_name": APP_NAME,
                "repo": self.repo,
                "core_version": self.core_version,
                "ui_version": self._active_ui_version,
                "effective_version": effective,
                "hot_ui_active": self._hot_active,
                "can_hot_ui": self.bundled_static_dir is not None,
                "can_self_replace": self._can_self_replace_full(),
                "state": self._state,
                "message": self._message,
                "progress": round(self._progress, 4),
                "downloaded_bytes": self._downloaded_bytes,
                "total_bytes": self._total_bytes,
                "has_update": has_update,
                "update_mode": self._update_mode if has_update else "none",
                "last_checked_at": self._last_checked_at,
                "latest": copy.deepcopy(self._latest),
                "staged_version": self._staged_version,
                "error": copy.deepcopy(self._error),
                "releases_url": f"https://github.com/{self.repo}/releases",
                "demo": self.demo,
            }

    def _fetch_bytes(self, url: str, max_bytes: int) -> bytes:
        if self._fetcher is not None:
            return self._fetcher(url, max_bytes)
        return _http_get_bytes(url, max_bytes=max_bytes)

    def _download_asset(
        self,
        url: str,
        destination: Path,
        *,
        max_bytes: int,
        expected_sha256: str,
        on_progress: Callable[[int, int | None], None],
    ) -> tuple[int, str]:
        if self._downloader is not None:
            return self._downloader(
                url,
                destination,
                max_bytes=max_bytes,
                expected_sha256=expected_sha256,
                on_progress=on_progress,
                cancel_event=self._cancel_event,
            )
        return _http_download_file(
            url,
            destination,
            max_bytes=max_bytes,
            expected_sha256=expected_sha256,
            on_progress=on_progress,
            cancel_event=self._cancel_event,
        )

    def _resolve_release_assets(self, version: str, tag: str, min_backend: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """从对应版本的 GitHub Release 解析热更包与完整包地址及 SHA-256 校验摘要。"""
        ui_filename = f"{UI_HOT_PACKAGE_PREFIX}{version}.zip"
        full_filename = f"{RELEASE_SLUG}_v{version}_Windows_x64.zip"
        dl_base = f"https://github.com/{self.repo}/releases/download/{tag}"

        # 优先读取 Release 随附的 SHA256SUMS.json（零 API 限流且包含精确校验哈希）
        checksum_url = f"{dl_base}/SHA256SUMS.json"
        try:
            raw = self._fetch_bytes(checksum_url, MAX_CHECKSUM_BYTES)
            parsed = json.loads(raw.decode("utf-8"))
            files = parsed.get("files") if isinstance(parsed, dict) else None
            sizes = parsed.get("sizes") if isinstance(parsed, dict) and isinstance(parsed.get("sizes"), dict) else {}
            if isinstance(files, dict):
                hot_ui = None
                full_pkg = None
                ui_sha = str(files.get(ui_filename) or "").strip().lower()
                if re.fullmatch(r"[0-9a-f]{64}", ui_sha):
                    hot_ui = {
                        "filename": ui_filename,
                        "url": validate_github_url(f"{dl_base}/{ui_filename}"),
                        "sha256": ui_sha,
                        "size": max(0, int(sizes.get(ui_filename) or 0)),
                        "ui_version": version,
                        "min_backend_version": min_backend,
                    }
                full_sha = str(files.get(full_filename) or "").strip().lower()
                if re.fullmatch(r"[0-9a-f]{64}", full_sha):
                    full_pkg = {
                        "filename": full_filename,
                        "url": validate_github_url(f"{dl_base}/{full_filename}"),
                        "sha256": full_sha,
                        "size": max(0, int(sizes.get(full_filename) or 0)),
                    }
                if hot_ui or full_pkg:
                    return hot_ui, full_pkg
        except Exception:
            pass

        # 回落到对应 Tag 的 GitHub Release API 查询已上传资产
        api_url = f"https://api.github.com/repos/{self.repo}/releases/tags/{tag}"
        try:
            raw = self._fetch_bytes(api_url, MAX_CHECKSUM_BYTES)
            release = json.loads(raw.decode("utf-8"))
            assets = release.get("assets") if isinstance(release, dict) else None
            if isinstance(assets, list):
                hot_ui = None
                full_pkg = None
                for asset in assets:
                    if not isinstance(asset, dict):
                        continue
                    name = str(asset.get("name") or "")
                    dl = str(asset.get("browser_download_url") or "")
                    size = max(0, int(asset.get("size") or 0))
                    if not dl:
                        continue
                    validate_github_url(dl)
                    if name == ui_filename:
                        hot_ui = {
                            "filename": name,
                            "url": dl,
                            "sha256": "",
                            "size": size,
                            "ui_version": version,
                            "min_backend_version": min_backend,
                        }
                    elif name == full_filename:
                        full_pkg = {
                            "filename": name,
                            "url": dl,
                            "sha256": "",
                            "size": size,
                        }
                return hot_ui, full_pkg
        except Exception:
            pass

        return None, None

    def _fetch_latest_from_changelog(self) -> dict[str, Any]:
        """读取仓库 CHANGELOG.md 解析最新版本与更新内容；存在新版本时再解析 Release 资产。"""
        changelog_url = f"https://raw.githubusercontent.com/{self.repo}/{self.branch}/{CHANGELOG_FILENAME}"
        try:
            raw = self._fetch_bytes(changelog_url, MAX_CHANGELOG_BYTES)
            text = raw.decode("utf-8")
        except HTTPError as err:
            raise UpdateError("network_error", f"读取仓库更新日志失败（HTTP {err.code}），请稍后重试。") from None
        except (URLError, TimeoutError, OSError):
            raise UpdateError("network_error", "无法连接 GitHub 获取版本信息，请检查网络或代理设置。") from None
        except UnicodeDecodeError:
            raise UpdateError("invalid_changelog", "仓库更新日志编码异常，无法解析。") from None

        parsed = parse_changelog_latest(text, default_protocol=self.protocol_version)
        version = parsed["version"]
        tag = parsed["tag"]
        release_url = validate_github_url(f"https://github.com/{self.repo}/releases/tag/{tag}")
        hot_ui = None
        full_pkg = None

        # 仅当仓库最新版本号大于当前生效版本时，再向对应 Release 拉取安装包与 SHA-256 校验信息
        if compare_versions(version, self.effective_version()) > 0:
            hot_ui, full_pkg = self._resolve_release_assets(version, tag, parsed["min_backend_version"])

        return {
            "schema_version": MANIFEST_SCHEMA_VERSION,
            "version": version,
            "tag": tag,
            "published_at": parsed["published_at"],
            "release_url": release_url,
            "min_backend_version": parsed["min_backend_version"],
            "protocol_version": parsed["protocol_version"],
            "notes": parsed["notes"],
            "hot_ui": hot_ui,
            "full_package": full_pkg,
        }

    def _determine_mode(self, release_info: dict[str, Any]) -> str:
        """根据新版本兼容性决定走秒级热更新、全量自更新还是手动下载。"""
        effective = self.effective_version()
        if compare_versions(release_info["version"], effective) <= 0:
            return "none"
        hot_ui = release_info.get("hot_ui")
        if (
            self.bundled_static_dir is not None
            and isinstance(hot_ui, dict)
            and hot_ui.get("url")
            and int(release_info.get("protocol_version", 0)) == self.protocol_version
        ):
            min_backend = str(hot_ui.get("min_backend_version") or release_info.get("min_backend_version") or release_info["version"])
            if compare_versions(self.core_version, min_backend) >= 0:
                return "hot_ui"
        full_pkg = release_info.get("full_package")
        if isinstance(full_pkg, dict) and full_pkg.get("url"):
            return "full_package"
        return "manual"

    def check(self, *, force: bool = False) -> dict[str, Any]:
        """读取仓库 CHANGELOG.md 检查是否存在新版本。"""
        with self._lock:
            if self._state in {"downloading", "verifying"}:
                return self.status()
            if (
                not force
                and self._latest is not None
                and (time.monotonic() - self._last_checked_mono) < CHECK_CACHE_TTL_SECONDS
            ):
                return self.status()
            self._state = "checking"
            self._message = "正在检查最新版本…"
            self._error = None
        self._emit()

        try:
            release_info = self._fetch_latest_from_changelog()
        except UpdateError as err:
            with self._lock:
                self._state = "error"
                self._message = err.message
                self._error = {"code": err.code, "message": err.message}
                self._last_checked_at = _now_iso()
            self._emit()
            return self.status()

        with self._lock:
            self._latest = release_info
            self._last_checked_at = _now_iso()
            self._last_checked_mono = time.monotonic()
            self._error = None
            mode = self._determine_mode(release_info)
            self._update_mode = mode
            if mode == "none":
                self._state = "up_to_date"
                self._message = f"当前已是最新版本 v{self.effective_version()}"
            elif mode == "hot_ui":
                self._state = "available"
                self._message = f"发现新版本 v{release_info['version']}，支持秒级热更新（无需重启）"
            elif mode == "full_package":
                self._state = "available"
                self._message = f"发现新版本 v{release_info['version']}，支持应用内一键升级"
            else:
                self._state = "available"
                self._message = f"发现新版本 v{release_info['version']}，请前往 GitHub Release 下载"
        self._emit()
        return self.status()

    def apply(self) -> dict[str, Any]:
        """异步下载、校验并应用更新（热更原地切换静态目录；全量包暂存等待重启）。"""
        with self._lock:
            if self._state in {"downloading", "verifying"}:
                return self.status()
            if self._latest is None:
                raise UpdateError("check_required", "请先检查更新后再执行升级。")
            mode = self._determine_mode(self._latest)
            if mode == "none":
                self._state = "up_to_date"
                self._message = f"当前已是最新版本 v{self.effective_version()}"
                return self.status()
            if mode == "manual":
                raise UpdateError("manual_download_required", "该版本安装包尚未发布完成或需手动下载，请前往 GitHub Release 页面查看。")
            release_info = copy.deepcopy(self._latest)
            self._update_mode = mode
            self._cancel_event = threading.Event()
            self._state = "downloading"
            self._progress = 0.0
            self._downloaded_bytes = 0
            self._total_bytes = None
            self._error = None
            self._message = "正在下载热更新补丁包…" if mode == "hot_ui" else "正在下载完整升级包…"
            self._worker = threading.Thread(
                target=self._run_apply,
                args=(release_info, mode),
                name="wxarchive-updater",
                daemon=True,
            )
            self._worker.start()
        self._emit()
        return self.status()

    def _run_apply(self, release_info: dict[str, Any], mode: str) -> None:
        try:
            if mode == "hot_ui":
                self._apply_hot_ui(release_info)
            else:
                self._stage_full_package(release_info)
        except UpdateError as err:
            with self._lock:
                self._state = "error"
                self._message = err.message
                self._error = {"code": err.code, "message": err.message}
            self._emit()
        except Exception:
            with self._lock:
                self._state = "error"
                self._message = "下载或校验更新时出现异常，请稍后重试。"
                self._error = {"code": "update_failed", "message": self._message}
            self._emit()

    def _update_download_progress(self, downloaded: int, total: int | None) -> None:
        with self._lock:
            self._downloaded_bytes = downloaded
            self._total_bytes = total
            if total and total > 0:
                self._progress = min(0.95, downloaded / total)
            mb = downloaded / 1048576
            if total and total > 0:
                total_mb = total / 1048576
                self._message = f"正在下载更新（{mb:.2f} / {total_mb:.2f} MB）"
            else:
                self._message = f"正在下载更新（{mb:.2f} MB）"
        self._emit()

    def _apply_hot_ui(self, release_info: dict[str, Any]) -> None:
        asset = release_info["hot_ui"]
        target_version = str(asset.get("ui_version") or release_info["version"])
        self.hot_root.mkdir(parents=True, exist_ok=True)
        zip_path = self.hot_root / f"download-{target_version}-{uuid.uuid4().hex[:8]}.zip"
        stage_dir = self.hot_root / f"stage-{target_version}-{uuid.uuid4().hex[:8]}"
        final_dir_name = f"ui-v{target_version}-{uuid.uuid4().hex[:6]}"
        final_dir = self.hot_root / final_dir_name

        try:
            _, actual_sha = self._download_asset(
                asset["url"],
                zip_path,
                max_bytes=MAX_HOT_UI_BYTES,
                expected_sha256=asset.get("sha256", ""),
                on_progress=self._update_download_progress,
            )
            with self._lock:
                self._state = "verifying"
                self._progress = 0.96
                self._message = "正在校验并解压热更新资源…"
            self._emit()

            _safe_extract_zip(zip_path, stage_dir, max_total_bytes=MAX_HOT_UI_BYTES * 2)
            payload_root = stage_dir
            if not (payload_root / "index.html").is_file() and (payload_root / "dist" / "index.html").is_file():
                payload_root = payload_root / "dist"
            if not (payload_root / "index.html").is_file():
                raise UpdateError("invalid_hot_package", "热更新包缺少前端入口 index.html，已中止应用。")

            if payload_root == stage_dir:
                stage_dir.replace(final_dir)
            else:
                shutil.move(str(payload_root), str(final_dir))
                shutil.rmtree(stage_dir, ignore_errors=True)

            marker_data = {
                "schema_version": MANIFEST_SCHEMA_VERSION,
                "core_version": self.core_version,
                "ui_version": target_version,
                "dir": final_dir_name,
                "sha256": actual_sha,
                "applied_at": _now_iso(),
            }
            _atomic_write_json(self.active_marker, marker_data)

            old_dirs = [
                p for p in self.hot_root.iterdir()
                if p.is_dir() and p.name.startswith("ui-v") and p.name != final_dir_name
            ]
            with self._lock:
                self._active_ui_version = target_version
                self._active_hot_dir = final_dir.resolve()
                self._hot_active = True
                self._state = "ready_reload"
                self._progress = 1.0
                self._message = f"热更新 v{target_version} 已就绪，点击刷新立即生效"
                self._error = None
            if self._on_static_dir_changed is not None:
                self._on_static_dir_changed(final_dir.resolve())
            for stale in old_dirs:
                shutil.rmtree(stale, ignore_errors=True)
            self._emit()
        finally:
            zip_path.unlink(missing_ok=True)
            if stage_dir.exists():
                shutil.rmtree(stage_dir, ignore_errors=True)

    def _stage_full_package(self, release_info: dict[str, Any]) -> None:
        asset = release_info["full_package"]
        target_version = release_info["version"]
        self.upgrade_root.mkdir(parents=True, exist_ok=True)
        zip_path = self.upgrade_root / f"download-{target_version}-{uuid.uuid4().hex[:8]}.zip"
        stage_dir = self.upgrade_root / f"v{target_version}-{uuid.uuid4().hex[:8]}"

        try:
            self._download_asset(
                asset["url"],
                zip_path,
                max_bytes=MAX_FULL_PACKAGE_BYTES,
                expected_sha256=asset.get("sha256", ""),
                on_progress=self._update_download_progress,
            )
            with self._lock:
                self._state = "verifying"
                self._progress = 0.96
                self._message = "正在校验并解压完整升级包…"
            self._emit()

            _safe_extract_zip(zip_path, stage_dir, max_total_bytes=MAX_FULL_PACKAGE_BYTES * 2)
            source_app_dir = stage_dir / APP_NAME
            if not (source_app_dir / f"{APP_NAME}.exe").is_file():
                if (stage_dir / f"{APP_NAME}.exe").is_file():
                    source_app_dir = stage_dir
                else:
                    raise UpdateError("invalid_full_package", "升级包结构校验未通过（缺少主程序），已中止升级。")

            for child in self.upgrade_root.iterdir():
                if child.is_dir() and child.resolve() != stage_dir.resolve():
                    shutil.rmtree(child, ignore_errors=True)

            with self._lock:
                self._staged_full_dir = source_app_dir.resolve()
                self._staged_version = target_version
                self._state = "ready_restart"
                self._progress = 1.0
                if self._can_self_replace_full():
                    self._message = f"新版 v{target_version} 已准备就绪，点击「立即安装并重启」完成升级"
                else:
                    self._message = f"新版 v{target_version} 已解压至本地目录，可打开目录覆盖升级"
                self._error = None
            self._emit()
        except BaseException:
            if stage_dir.exists():
                shutil.rmtree(stage_dir, ignore_errors=True)
            raise
        finally:
            zip_path.unlink(missing_ok=True)

    def launch_full_install(self, *, parent_pid: int = 0, host_managed: bool = False) -> dict[str, Any]:
        """生成自包含的原子替换更新脚本；宿主托管模式下交由原生宿主在释放 Job Object 后独立拉起。"""
        with self._lock:
            if self._state != "ready_restart" or self._staged_full_dir is None or not self._staged_full_dir.is_dir():
                raise UpdateError("not_staged", "尚未下载并准备好完整升级包。")
            source_dir = self._staged_full_dir
            target_version = self._staged_version
            can_replace = self._can_self_replace_full()
            app_dir = self.app_dir

        if not can_replace or app_dir is None or sys.platform != "win32":
            return {
                "scheduled": False,
                "manual_dir": str(source_dir),
                "version": target_version,
                "message": "当前安装目录为只读或开发模式，已为你准备好解压目录，可手动覆盖升级。",
            }

        token = uuid.uuid4().hex[:8]
        script_path = self.upgrade_root / f"apply-upgrade-{token}.ps1"
        config_path = self.upgrade_root / f"apply-upgrade-{token}.json"
        log_path = self.data_dir / "upgrade.log"
        host_exe = app_dir / f"{APP_NAME}.exe"

        _atomic_write_json(
            config_path,
            {
                "wait_pid": int(parent_pid if parent_pid > 0 else os.getpid()),
                "src_dir": str(source_dir),
                "dst_dir": str(app_dir),
                "host_exe": str(host_exe),
                "hot_marker": str(self.active_marker),
                "log_path": str(log_path),
                "version": target_version,
            },
        )

        # 脚本从同目录同名 JSON 读取配置，无命令注入与环境变量丢失风险，内置重试、回滚与日志记录
        ps_script = r"""
$ErrorActionPreference = 'Stop'
$selfScript = $MyInvocation.MyCommand.Path
$configPath = [System.IO.Path]::ChangeExtension($selfScript, '.json')
if (-not (Test-Path -LiteralPath $configPath)) { exit 1 }
$cfg = Get-Content -LiteralPath $configPath -Raw -Encoding UTF8 | ConvertFrom-Json

$waitPid = [int]$cfg.wait_pid
$srcDir = [string]$cfg.src_dir
$dstDir = [string]$cfg.dst_dir
$hostExe = [string]$cfg.host_exe
$hotMarker = [string]$cfg.hot_marker
$logPath = [string]$cfg.log_path
$targetVer = [string]$cfg.version

function Write-UpgradeLog([string]$msg) {
    if (-not $logPath) { return }
    try {
        $stamp = (Get-Date).ToString('yyyy-MM-dd HH:mm:ss')
        Add-Content -LiteralPath $logPath -Value "[$stamp] $msg" -Encoding UTF8
    } catch {}
}

function Invoke-WithRetry([scriptblock]$action, [int]$maxAttempts = 20, [int]$delayMs = 300) {
    for ($attempt = 1; $attempt -le $maxAttempts; $attempt++) {
        try {
            & $action
            return
        } catch {
            if ($attempt -ge $maxAttempts) { throw }
            Start-Sleep -Milliseconds $delayMs
        }
    }
}

Write-UpgradeLog "Start upgrade to v$targetVer (waitPid=$waitPid, dst=$dstDir)"

if ($waitPid -gt 0) {
    for ($i = 0; $i -lt 120; $i++) {
        $p = Get-Process -Id $waitPid -ErrorAction SilentlyContinue
        if (-not $p) { break }
        Start-Sleep -Milliseconds 250
    }
}
Start-Sleep -Milliseconds 450

$backupName = '.wxarchive-backup-' + [Guid]::NewGuid().ToString('N').Substring(0, 8)
$parentDir = Split-Path $dstDir -Parent
$backupDir = Join-Path $parentDir $backupName
try {
    [void][System.IO.Directory]::CreateDirectory($backupDir)
} catch {
    $backupDir = Join-Path $dstDir $backupName
    [void][System.IO.Directory]::CreateDirectory($backupDir)
}

$items = @('dist', 'backend', 'WebView2Loader.dll', 'WEBVIEW2-LICENSE.txt', (Split-Path $hostExe -Leaf))
$movedItems = New-Object System.Collections.Generic.List[string]

try {
    foreach ($name in $items) {
        $dstItem = Join-Path $dstDir $name
        if (Test-Path -LiteralPath $dstItem) {
            Invoke-WithRetry {
                Move-Item -LiteralPath $dstItem -Destination (Join-Path $backupDir $name) -Force
            }
            $movedItems.Add($name)
        }
    }
    foreach ($name in $items) {
        $srcItem = Join-Path $srcDir $name
        if (Test-Path -LiteralPath $srcItem) {
            Invoke-WithRetry {
                Copy-Item -LiteralPath $srcItem -Destination (Join-Path $dstDir $name) -Recurse -Force
            }
        }
    }
    if ($hotMarker -and (Test-Path -LiteralPath $hotMarker)) {
        Remove-Item -LiteralPath $hotMarker -Force -ErrorAction SilentlyContinue
    }
    Write-UpgradeLog "Replaced files successfully for v$targetVer"
    Remove-Item -LiteralPath $backupDir -Recurse -Force -ErrorAction SilentlyContinue
    $stageParent = Split-Path $srcDir -Parent
    if ($stageParent -and (Test-Path -LiteralPath $stageParent) -and (Split-Path $stageParent -Leaf) -like 'v*') {
        Remove-Item -LiteralPath $stageParent -Recurse -Force -ErrorAction SilentlyContinue
    }
} catch {
    Write-UpgradeLog ("Upgrade failed, rolling back: " + $_.Exception.Message)
    foreach ($name in $movedItems) {
        $bakItem = Join-Path $backupDir $name
        $dstItem = Join-Path $dstDir $name
        if (Test-Path -LiteralPath $bakItem) {
            if (Test-Path -LiteralPath $dstItem) {
                Remove-Item -LiteralPath $dstItem -Recurse -Force -ErrorAction SilentlyContinue
            }
            Move-Item -LiteralPath $bakItem -Destination $dstItem -Force -ErrorAction SilentlyContinue
        }
    }
    Remove-Item -LiteralPath $backupDir -Recurse -Force -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $configPath -Force -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $selfScript -Force -ErrorAction SilentlyContinue
    exit 1
}

if (Test-Path -LiteralPath $hostExe) {
    Write-UpgradeLog "Relaunching updated host: $hostExe"
    Start-Process -FilePath $hostExe -WorkingDirectory $dstDir -WindowStyle Normal
}
Remove-Item -LiteralPath $configPath -Force -ErrorAction SilentlyContinue
Remove-Item -LiteralPath $selfScript -Force -ErrorAction SilentlyContinue
""".lstrip()
        script_path.write_text(ps_script, encoding="utf-8-sig")

        # 新版原生宿主支持在销毁 Job Object 与释放全部文件锁后再独立拉起更新脚本，彻底避免被 Job 回收
        if host_managed:
            return {
                "scheduled": True,
                "host_managed": True,
                "script_path": str(script_path),
                "version": target_version,
                "message": f"正在安装 v{target_version} 并重启应用…",
            }

        # 兼容模式：主动附带 CREATE_BREAKAWAY_FROM_JOB 尝试脱离宿主 Job Object
        # 严禁将 CREATE_NO_WINDOW 与 DETACHED_PROCESS 组合，否则 Windows PowerShell 5.1 会不执行脚本直接静默退出
        breakaway = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
        base_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        ps_cmd = [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-WindowStyle",
            "Hidden",
            "-File",
            str(script_path),
        ]
        try:
            subprocess.Popen(
                ps_cmd,
                cwd=str(self.upgrade_root),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                creationflags=base_flags | breakaway,
            )
        except OSError:
            subprocess.Popen(
                ps_cmd,
                cwd=str(self.upgrade_root),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                creationflags=base_flags,
            )
        return {
            "scheduled": True,
            "host_managed": False,
            "script_path": str(script_path),
            "version": target_version,
            "message": f"正在安装 v{target_version} 并重启应用…",
        }

    def rollback_hot_ui(self) -> dict[str, Any]:
        """清除已激活的前端热更覆盖，立即切回随包内置界面。"""
        with self._lock:
            self._active_ui_version = self.core_version
            self._active_hot_dir = None
            self._hot_active = False
            try:
                self.active_marker.unlink(missing_ok=True)
            except OSError:
                pass
            if self.hot_root.is_dir():
                for child in self.hot_root.iterdir():
                    if child.is_dir() and child.name.startswith("ui-v"):
                        shutil.rmtree(child, ignore_errors=True)
            if self._state == "ready_reload":
                self._state = "idle"
            self._message = f"已恢复随包内置界面 v{self.core_version}，刷新后生效"
            if self._on_static_dir_changed is not None and self.bundled_static_dir is not None:
                self._on_static_dir_changed(self.bundled_static_dir)
        self._emit()
        return self.status()

    def cancel(self) -> dict[str, Any]:
        """取消正在进行中的更新下载。"""
        self._cancel_event.set()
        return self.status()
