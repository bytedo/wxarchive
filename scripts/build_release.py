"""微信归档 v2 正式发布与构建脚本（原生 C++17 WebView2 桌面宿主 + 并发二进制 Python 后台）。

功能模式：
- ``--check``        检查 Python、PyInstaller、Node.js、MinGW g++/windres、官方 WebView2 SDK 与固定媒体资源状态；
- ``--backend-only`` 使用 PyInstaller 精简打包并深度自检独立并发后台 ``MomentsBackendServer.exe``（~31 MB）；
- ``--release``      （默认发布模式，别名 ``--webview2``）完整构建前端、并发后台与 365 KB 原生 C++17 WebView2 宿主，
                     执行资源 SHA-256 校验与冻结态四视图（welcome / moments / chat / overview）截图自检，
                     正式发布至 ``outputs/微信归档_v<版本>/``（含免安装目录、分发 ZIP、SHA256SUMS.json 与发布说明）；
- ``--tauri``        在具备 Visual Studio C++ Build Tools 环境时编译 Tauri 2 Rust 宿主并组装便携包。

安全与隔离约束：
- 打包与自检严格使用 ``--demo`` 合成模式，绝不扫描或连接本机真实微信；
- 打包产物禁止包含任何 `.db` / `.sqlite` 数据库文件，并自动校验 `silk_codec.exe` 与 `ffmpeg.exe` 摘要。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import zipfile

SOURCE_DIR = Path(__file__).resolve().parents[1]
BACKEND_DIR = SOURCE_DIR / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from version import (
    APP_NAME,
    APP_VERSION,
    RELEASE_SLUG,
    UI_HOT_PACKAGE_PREFIX,
)


DESKTOP_V2_DIR = SOURCE_DIR / "app"
NATIVE_HOST_DIR = DESKTOP_V2_DIR / "native-host"
TAURI_DIR = DESKTOP_V2_DIR / "src-tauri"
WORK_ROOT = SOURCE_DIR / "work" / f"release_v{APP_VERSION}"
WEBVIEW2_SDK_DIR = SOURCE_DIR / "work" / "webview2_sdk"
WEBVIEW2_NUGET_VERSION = "1.0.4443.33"

DEFAULT_RELEASE_OUTPUT = SOURCE_DIR / "outputs" / f"{APP_NAME}_v{APP_VERSION}"
DEFAULT_TAURI_OUTPUT = SOURCE_DIR / "outputs" / f"{APP_NAME}_v{APP_VERSION}_tauri"
BACKEND_EXE_NAME = "MomentsBackendServer"
APP_IDENTIFIER = "io.github.bytedo.wxarchive"

# 并发后端核心业务模块白名单（42 个可达模块）
SERVER_MODULES = (
    "_paths",
    "desktop_server",
    "desktop_worker",
    "desktop_backend",
    "desktop_chat",
    "desktop_moments",
    "updater",
    "engine",
    "decrypt_service",
    "sns_snapshot",
    "avatar_cache",
    "batch_sns_export",
    "build_moments_archive",
    "chat_export",
    "contact_export",
    "page_assets",
    "brand_assets",
    "asset_minify",
    "analysis_export",
    "analysis_view",
    "version",
    "wx_isaac64",
    "wx_crypto",
    "wx_zstd",
    "chat_cache",
    "chat_profiles",
    "chat_archive",
    "chat_content",
    "chat_source_cache",
    "chat_quote_navigation",
    "chat_archive_resources",
    "chat_archive_formats",
    "chat_archive_cards",
    "chat_forward_media",
    "chat_media_open",
    "chat_media",
    "chat_media_catalog",
    "chat_voice",
    "chat_media_index",
    "chat_image_key",
    "chat_image_conversion",
    "chat_media_keys",
)

# 随包静态资产白名单（(仓库相对源路径, 打包后相对目标路径)）
V2_BACKEND_ASSETS = (
    ("backend/web/tokens.css", "web/tokens.css"),
    ("backend/web/moments.css", "web/moments.css"),
    ("backend/web/moments.js", "web/moments.js"),
    ("assets/app.ico", "assets/app.ico"),
    ("assets/brand/app-mark.svg", "assets/brand/app-mark.svg"),
    ("assets/brand/app-mark-small.svg", "assets/brand/app-mark-small.svg"),
)

# 随包固定媒体解码器白名单（已使用纯 Python wx_isaac64 彻底替代 Node/WASM）
V2_RESOURCE_FILES = (
    "THIRD_PARTY_NOTICES.md",
    "resource-manifest.json",
    "silk/silk_codec.exe",
    "silk/SILK-LICENSE.txt",
    "image/runtime/ffmpeg.exe",
)

V2_METADATA_PACKAGES = ("Pillow",)

# 打包阶段排除已被原生/标准库替代的重型三方包与未用标准库
V2_EXCLUDED_MODULES = (
    "frida",
    "_frida",
    "cryptography",
    "cffi",
    "_cffi_backend",
    "pycparser",
    "zstandard",
    "PIL._avif",
    "PIL.AvifImagePlugin",
    "PIL._imagingft",
    "PIL._imagingcms",
    "PIL.ImageCms",
    "PIL._imagingtk",
    "PIL.ImageTk",
    "PIL._imagingmorph",
    "PIL._imagingmath",
    "PIL.ImageQt",
    "PIL.ImageShow",
    "PIL.ImageGrab",
    "tkinter",
    "_tkinter",
    "customtkinter",
    "darkdetect",
    "matplotlib",
    "pytest",
    "pydoc",
    "doctest",
    "pdb",
    "turtle",
    "turtledemo",
    "ensurepip",
    "venv",
    "setuptools",
    "pkg_resources",
    "xmlrpc",
    "ftplib",
    "imaplib",
    "poplib",
    "smtplib",
    "telnetlib",
    "curses",
    "idlelib",
    "asyncio",
    "_asyncio",
    "_overlapped",
    "multiprocessing",
    "_multiprocessing",
    "decimal",
    "_decimal",
    "lzma",
    "_lzma",
    "bz2",
    "_bz2",
)


def sha256_file(path: Path) -> str:
    """计算单个文件的 SHA-256 十六进制摘要。"""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


# Windows 10/11 原生系统自带 DLL 白名单（严禁导入 MinGW libwinpthread/libstdc++/libgcc 等外部运行库）
ALLOWED_SYSTEM_DLLS = frozenset({
    "kernel32.dll",
    "user32.dll",
    "gdi32.dll",
    "advapi32.dll",
    "shell32.dll",
    "ole32.dll",
    "oleaut32.dll",
    "shlwapi.dll",
    "dwmapi.dll",
    "comdlg32.dll",
    "bcrypt.dll",
    "crypt32.dll",
    "msvcrt.dll",
    "ucrtbase.dll",
    "ws2_32.dll",
    "ntdll.dll",
    "rpcrt4.dll",
    "secur32.dll",
    "version.dll",
    "winmm.dll",
    "imm32.dll",
    "comctl32.dll",
    "uxtheme.dll",
    "psapi.dll",
    "iphlpapi.dll",
    "userenv.dll",
    "netapi32.dll",
})


def read_pe_imported_dlls(exe_path: Path) -> list[str]:
    """使用纯 Python 解析 Windows PE32/PE64 可执行文件的导入 DLL 列表。"""
    data = exe_path.read_bytes()
    if len(data) < 0x40 or data[:2] != b"MZ":
        raise RuntimeError(f"不是有效的 Windows PE 文件：{exe_path}")
    pe_offset = struct.unpack_from("<I", data, 0x3C)[0]
    if data[pe_offset : pe_offset + 4] != b"PE\x00\x00":
        raise RuntimeError(f"PE 头标识无效：{exe_path}")

    coff_offset = pe_offset + 4
    num_sections = struct.unpack_from("<H", data, coff_offset + 2)[0]
    opt_size = struct.unpack_from("<H", data, coff_offset + 16)[0]
    opt_offset = coff_offset + 20
    magic = struct.unpack_from("<H", data, opt_offset)[0]
    if magic == 0x20B:  # PE32+ (x64)
        import_dir_rva, import_dir_size = struct.unpack_from("<II", data, opt_offset + 112 + 8)
    elif magic == 0x10B:  # PE32
        import_dir_rva, import_dir_size = struct.unpack_from("<II", data, opt_offset + 96 + 8)
    else:
        raise RuntimeError(f"不支持的 PE 架构魔数 0x{magic:x}：{exe_path}")

    if import_dir_rva == 0 or import_dir_size == 0:
        return []

    sections_offset = opt_offset + opt_size
    sections: list[tuple[int, int, int]] = []
    for idx in range(num_sections):
        sec = sections_offset + idx * 40
        vsize, vaddr, raw_size, raw_ptr = struct.unpack_from("<IIII", data, sec + 8)
        sections.append((vaddr, max(vsize, raw_size), raw_ptr))

    def rva_to_offset(rva: int) -> int | None:
        for vaddr, span, raw_ptr in sections:
            if vaddr <= rva < vaddr + span:
                return raw_ptr + (rva - vaddr)
        return None

    desc_offset = rva_to_offset(import_dir_rva)
    if desc_offset is None:
        return []

    dlls: list[str] = []
    while desc_offset + 20 <= len(data):
        orig_first_thunk, _ts, _fwd, name_rva, first_thunk = struct.unpack_from("<IIIII", data, desc_offset)
        if orig_first_thunk == 0 and name_rva == 0 and first_thunk == 0:
            break
        name_off = rva_to_offset(name_rva)
        if name_off is not None:
            end = data.find(b"\x00", name_off)
            if end > name_off:
                dlls.append(data[name_off:end].decode("ascii", errors="replace"))
        desc_offset += 20
    return dlls


def verify_pe_system_imports(exe_path: Path) -> list[str]:
    """校验可执行文件仅依赖 Windows 系统内置 DLL，阻断 MinGW libwinpthread/libstdc++ 动态泄露。"""
    dlls = read_pe_imported_dlls(exe_path)
    disallowed = [
        name for name in dlls
        if name.lower() not in ALLOWED_SYSTEM_DLLS
        and not name.lower().startswith(("api-ms-win-crt-", "api-ms-win-core-"))
    ]
    if disallowed:
        raise RuntimeError(
            f"{exe_path.name} 包含未允许的非系统 DLL 动态依赖：{', '.join(disallowed)}。"
            f"请确保已完全静态链接 MinGW 运行库（完整导入列表：{', '.join(dlls)}）。"
        )
    return dlls


def check_msvc_linker() -> bool:
    """检测本机是否具备 Windows MSVC C++ 链接器（供 Tauri 2 可选编译）。"""
    if shutil.which("link.exe"):
        return True
    vswhere = (
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"))
        / "Microsoft Visual Studio"
        / "Installer"
        / "vswhere.exe"
    )
    if not vswhere.is_file():
        return False
    proc = subprocess.run(
        [
            str(vswhere),
            "-latest",
            "-products",
            "*",
            "-requires",
            "Microsoft.VisualStudio.Component.VC.Tools.x86.x64",
            "-property",
            "installationPath",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode == 0 and bool(proc.stdout.strip())


def run_check() -> dict:
    """汇总当前构建环境就绪度报告。"""
    resources_missing = [
        rel for rel in V2_RESOURCE_FILES
        if not (SOURCE_DIR / "resources" / rel).is_file()
    ]
    return {
        "app_name": APP_NAME,
        "version": APP_VERSION,
        "python": sys.version.split()[0],
        "pyinstaller": shutil.which("pyinstaller") is not None or (Path(sys.executable).parent / "pyinstaller.exe").is_file(),
        "node": shutil.which("node") is not None,
        "gxx": shutil.which("g++") is not None,
        "windres": shutil.which("windres") is not None,
        "webview2_sdk_cached": (WEBVIEW2_SDK_DIR / "x64" / "WebView2Loader.dll").is_file(),
        "desktop_v2_dist_ready": (DESKTOP_V2_DIR / "dist" / "index.html").is_file(),
        "rustc": shutil.which("rustc") is not None,
        "msvc_linker": check_msvc_linker(),
        "missing_runtime_resources": resources_missing,
    }


def stage_backend_inputs(stage_dir: Path) -> Path:
    """按显式白名单将并发 Python 后端源码与资源暂存到干净目录。"""
    if stage_dir.exists():
        shutil.rmtree(stage_dir)
    stage_dir.mkdir(parents=True, exist_ok=True)

    for module in SERVER_MODULES:
        src = BACKEND_DIR / f"{module}.py"
        if not src.is_file():
            raise RuntimeError(f"缺少后台模块源码：{src}")
        shutil.copy2(src, stage_dir / src.name)

    for src_rel, dst_rel in V2_BACKEND_ASSETS:
        src = SOURCE_DIR / src_rel
        if not src.is_file():
            raise RuntimeError(f"缺少后台静态资产：{src_rel}")
        dst = stage_dir / dst_rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)

    res_root = SOURCE_DIR / "resources"
    for rel in V2_RESOURCE_FILES:
        src = res_root / rel
        if src.is_file():
            dst = stage_dir / "resources" / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)

    return stage_dir / "desktop_server.py"


def _prune_backend_dist(backend_root: Path) -> int:
    """清理 PyInstaller 钩子可能额外夹带的未用二进制扩展，返回净释放字节数。"""
    internal = backend_root / "_internal"
    if not internal.is_dir():
        return 0
    freed = 0

    def remove_path(target: Path) -> None:
        nonlocal freed
        if not target.exists():
            return
        if target.is_dir():
            freed += sum(p.stat().st_size for p in target.rglob("*") if p.is_file())
            shutil.rmtree(target)
        else:
            freed += target.stat().st_size
            target.unlink()

    for dir_name in ("frida", "cryptography", "zstandard", "cffi", "pycparser"):
        remove_path(internal / dir_name)

    pil_dir = internal / "PIL"
    if pil_dir.is_dir():
        for pattern in ("_avif*.pyd", "_imagingft*.pyd", "_imagingcms*.pyd",
                        "_imagingtk*.pyd", "_imagingmorph*.pyd", "_imagingmath*.pyd"):
            for item in pil_dir.glob(pattern):
                remove_path(item)

    for pattern in ("_cffi_backend*.pyd", "_decimal*.pyd", "_lzma*.pyd", "_bz2*.pyd",
                    "_asyncio*.pyd", "_overlapped*.pyd"):
        for item in internal.glob(pattern):
            remove_path(item)

    return freed


def build_backend_exe(*, reuse_existing: bool = False) -> Path:
    """使用 PyInstaller 构建独立的精简并发后台 MomentsBackendServer.exe。"""
    dist_dir = WORK_ROOT / "backend_dist"
    exe_path = dist_dir / BACKEND_EXE_NAME / f"{BACKEND_EXE_NAME}.exe"
    if reuse_existing and exe_path.is_file():
        print(f"[build_release] 复用已存在的并发后台：{exe_path}", flush=True)
        return exe_path

    stage_dir = WORK_ROOT / "stage"
    build_dir = WORK_ROOT / "backend_work"
    spec_dir = WORK_ROOT / "spec"
    entry = stage_backend_inputs(stage_dir)

    for folder in (dist_dir, build_dir, spec_dir):
        if folder.exists():
            shutil.rmtree(folder)
        folder.mkdir(parents=True, exist_ok=True)

    command = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onedir",
        "--console",
        "--optimize",
        "2",
        "--name",
        BACKEND_EXE_NAME,
        "--distpath",
        str(dist_dir),
        "--workpath",
        str(build_dir),
        "--specpath",
        str(spec_dir),
        "--paths",
        str(stage_dir),
    ]

    for excluded in V2_EXCLUDED_MODULES:
        command.extend(["--exclude-module", excluded])

    for pkg in V2_METADATA_PACKAGES:
        command.extend(["--copy-metadata", pkg])

    for module in SERVER_MODULES:
        command.extend(["--hidden-import", module])

    for _src_rel, dst_rel in V2_BACKEND_ASSETS:
        src = stage_dir / dst_rel
        parent = str(Path(dst_rel).parent)
        dest = "." if parent in {".", ""} else parent
        command.extend(["--add-data", f"{src};{dest}"])

    if (stage_dir / "resources").is_dir():
        command.extend(["--add-data", f"{stage_dir / 'resources'};resources"])

    command.append(str(entry))

    print(f"[build_release] 正在使用 PyInstaller 精简打包 {BACKEND_EXE_NAME}.exe (v{APP_VERSION}) …", flush=True)
    result = subprocess.run(command, cwd=str(stage_dir), check=False)
    if result.returncode != 0:
        raise RuntimeError(f"PyInstaller 打包并发后台失败，退出码 {result.returncode}")

    if not exe_path.is_file():
        raise RuntimeError(f"未生成预期后台可执行文件：{exe_path}")

    freed = _prune_backend_dist(exe_path.parent)
    if freed:
        print(f"[build_release] 已二次精简后台未用二进制扩展：释放 {freed / 1048576:.2f} MB", flush=True)
    return exe_path


def selftest_backend_exe(exe_path: Path) -> dict:
    """拉起打包后的 MomentsBackendServer.exe --demo 执行真实 HTTP、令牌、PNG 媒体流与优雅关闭自检。"""
    selftest_dir = WORK_ROOT / "backend_selftest"
    if selftest_dir.exists():
        shutil.rmtree(selftest_dir)
    selftest_dir.mkdir(parents=True, exist_ok=True)

    env = os.environ.copy()
    env.update(PYTHONUTF8="1", PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1")
    proc = subprocess.Popen(
        [
            str(exe_path),
            "--demo",
            "--data-dir",
            str(selftest_dir / "data"),
            "--cache-dir",
            str(selftest_dir / "cache"),
            "--parent-pid",
            str(os.getpid()),
        ],
        cwd=str(exe_path.parent),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        assert proc.stdout is not None
        line = proc.stdout.readline().strip()
        if not line:
            stderr_text = proc.stderr.read() if proc.stderr else ""
            raise RuntimeError(f"后台未输出启动握手：{stderr_text[:400]}")
        handshake = json.loads(line)
        if not handshake.get("ready") or not handshake.get("port") or not handshake.get("token"):
            raise RuntimeError(f"后台握手字段异常：{handshake}")

        base = f"http://{handshake['host']}:{handshake['port']}"
        token = handshake["token"]

        with urlopen(f"{base}/api/health", timeout=5) as resp:
            assert resp.status == 200 and json.loads(resp.read().decode("utf-8")) == {"ok": True}

        try:
            req_bad = Request(
                f"{base}/api/rpc/describe",
                data=b"{}",
                headers={"Content-Type": "application/json", "X-Archive-Token": "bad"},
                method="POST",
            )
            urlopen(req_bad, timeout=5)
            raise RuntimeError("无效令牌未被拦截")
        except HTTPError as err:
            assert err.code == 401
            err.close()

        def call_rpc(method: str, params: dict | None = None) -> dict:
            req = Request(
                f"{base}/api/rpc/{method}",
                data=json.dumps(params or {}).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-Archive-Token": token},
                method="POST",
            )
            with urlopen(req, timeout=10) as resp:
                return json.loads(resp.read().decode("utf-8"))

        desc = call_rpc("describe")
        assert desc.get("ok") and desc["value"].get("demo") is True
        disc = call_rpc("discover")
        assert disc.get("ok") and len(disc["value"].get("items", [])) >= 1

        # 端到端验证冻结态连接、朋友圈索引与 Pillow 裁剪后 PNG 二进制流解码
        conn_res = call_rpc("connect", {"account_id": "demo-personal"})
        assert conn_res.get("ok") and conn_res["value"].get("id")
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            job = call_rpc("get_job", {"job_id": conn_res["value"]["id"]})["value"]
            if job.get("state") in {"succeeded", "failed", "cancelled"}:
                assert job["state"] == "succeeded", f"冻结态演示连接失败：{job}"
                break
            time.sleep(0.05)

        st = call_rpc("status")["value"]
        binding = {"account_id": st["account_id"], "source_generation": st["source_generation"]}
        read_res = call_rpc("start_job", {**binding, "action": "read", "domain": "moments"})
        assert read_res.get("ok") and read_res["value"].get("id")
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            job = call_rpc("get_job", {"job_id": read_res["value"]["id"]})["value"]
            if job.get("state") in {"succeeded", "failed", "cancelled"}:
                assert job["state"] == "succeeded", f"冻结态读取朋友圈目录失败：{job}"
                break
            time.sleep(0.05)

        albums = call_rpc("list", {**binding, "domain": "moments"})["value"]["items"]
        assert len(albums) >= 1
        prep = call_rpc("moments.prepare_album", {**binding, "album_id": albums[-1]["id"]})["value"]
        if prep.get("job"):
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                job = call_rpc("get_job", {"job_id": prep["job"]["id"]})["value"]
                if job.get("state") in {"succeeded", "failed", "cancelled"}:
                    assert job["state"] == "succeeded", f"冻结态朋友圈索引失败：{job}"
                    break
                time.sleep(0.05)
            prep = call_rpc("moments.prepare_album", {**binding, "album_id": albums[-1]["id"]})["value"]

        posts = call_rpc("moments.posts", {
            **binding, "album_id": albums[-1]["id"], "preview_revision": prep["preview_revision"], "limit": 5,
        })["value"]["items"]
        assert len(posts) >= 1 and posts[0].get("media")
        asset_id = posts[0]["media"][0]["asset_id"]
        media_req = Request(
            f"{base}/api/binary/moments-asset"
            f"?album_id={albums[-1]['id']}&asset_id={asset_id}"
            f"&account_id={binding['account_id']}&source_generation={binding['source_generation']}"
            f"&preview_revision={prep['preview_revision']}&allow_remote=0",
            headers={"X-Archive-Token": token},
            method="GET",
        )
        with urlopen(media_req, timeout=10) as mresp:
            png_bytes = mresp.read()
            assert mresp.status == 200 and png_bytes.startswith(b"\x89PNG\r\n\x1a\n")

        call_rpc("shutdown")
        proc.wait(timeout=10)
        return {
            "ok": True,
            "exe": str(exe_path),
            "version": handshake.get("version"),
            "demo_accounts": len(disc["value"]["items"]),
            "verified_png_bytes": len(png_bytes),
            "exit_code": proc.returncode,
        }
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


def build_frontend() -> None:
    """在 app/ 执行 TypeScript 类型检查与 Vite 生产打包。"""
    npm_cmd = shutil.which("npm.cmd") or shutil.which("npm")
    if not npm_cmd:
        raise RuntimeError("未在 PATH 中找到 npm，请确认 Node.js 环境已就绪。")
    print("[build_release] 正在执行 app/ 前端构建（含 TypeScript 检查）…", flush=True)
    result = subprocess.run([npm_cmd, "run", "build"], cwd=str(DESKTOP_V2_DIR), check=False)
    if result.returncode != 0:
        raise RuntimeError(f"前端构建失败，退出码 {result.returncode}")


def verify_bundled_resources(backend_root: Path) -> None:
    """校验打包后的并发后台内置固定媒体解码器完整且 SHA-256 与清单一致。"""
    internal_res = backend_root / "_internal" / "resources"
    manifest = json.loads((SOURCE_DIR / "resources" / "resource-manifest.json").read_text(encoding="utf-8"))
    manifest_map = {entry["path"]: entry["sha256"] for entry in manifest["files"]}

    for required in ("silk/silk_codec.exe", "silk/SILK-LICENSE.txt", "image/runtime/ffmpeg.exe"):
        target = internal_res / required
        if not target.is_file():
            raise RuntimeError(f"打包后端缺少关键解码器：{required}")
        expected_hash = manifest_map.get(required)
        if expected_hash and sha256_file(target) != expected_hash:
            raise RuntimeError(f"打包后端资源摘要不匹配：{required}")

    for forbidden in ("node.exe", "wechat_wasm/wasm_video_decode.wasm"):
        if (internal_res / forbidden).exists():
            raise RuntimeError(f"正式包不应包含已淘汰旧依赖：{forbidden}")


def ensure_webview2_sdk() -> Path:
    """确保官方 Microsoft.Web.WebView2 头文件与微软签名 Loader DLL 已就绪。"""
    header = WEBVIEW2_SDK_DIR / "include" / "WebView2.h"
    loader = WEBVIEW2_SDK_DIR / "x64" / "WebView2Loader.dll"
    if header.is_file() and loader.is_file():
        return WEBVIEW2_SDK_DIR
    WEBVIEW2_SDK_DIR.mkdir(parents=True, exist_ok=True)
    nupkg = WEBVIEW2_SDK_DIR / f"webview2-{WEBVIEW2_NUGET_VERSION}.nupkg"
    if not nupkg.is_file():
        url = (
            f"https://api.nuget.org/v3-flatcontainer/microsoft.web.webview2/"
            f"{WEBVIEW2_NUGET_VERSION}/microsoft.web.webview2.{WEBVIEW2_NUGET_VERSION}.nupkg"
        )
        print(f"[build_release] 正在拉取官方 Microsoft.Web.WebView2 {WEBVIEW2_NUGET_VERSION} …", flush=True)
        with urlopen(url, timeout=30) as resp:
            nupkg.write_bytes(resp.read())
    with zipfile.ZipFile(nupkg, "r") as zf:
        for src_name, dst_rel in (
            ("build/native/include/WebView2.h", "include/WebView2.h"),
            ("build/native/x64/WebView2Loader.dll", "x64/WebView2Loader.dll"),
            ("LICENSE.txt", "LICENSE.txt"),
        ):
            if src_name in zf.namelist():
                out = WEBVIEW2_SDK_DIR / dst_rel
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(zf.read(src_name))
    if not header.is_file() or not loader.is_file():
        raise RuntimeError("未能从官方 Microsoft.Web.WebView2 包提取头文件与 WebView2Loader.dll")
    return WEBVIEW2_SDK_DIR


def _write_release_notes(output_dir: Path, unpacked_mb: float, zip_mb: float | None, ui_zip_kb: float | None = None) -> None:
    """在正式发布目录生成简明使用说明与版本摘要。"""
    zip_line = f"- 完整便携包：`{RELEASE_SLUG}_v{APP_VERSION}_Windows_x64.zip`（{zip_mb:.2f} MB）\n" if zip_mb else ""
    ui_line = f"- 前端热更包：`{UI_HOT_PACKAGE_PREFIX}{APP_VERSION}.zip`（{ui_zip_kb:.1f} KB，用于应用内无重启热更新）\n" if ui_zip_kb else ""
    text = (
        f"# {APP_NAME} v{APP_VERSION} 正式版\n\n"
        f"## 运行说明\n\n"
        f"- 环境要求：Windows 10 / 11 (x64)，内置 Microsoft Edge WebView2 运行时。\n"
        f"- 使用方式：解压后保留完整 `{APP_NAME}/` 目录，直接双击 `{APP_NAME}.exe` 启动。\n"
        f"- 应用内更新：应用启动时自动通过仓库 `CHANGELOG.md` 检测新版本并提示更新内容，支持秒级前端热更新与完整包自动升级。\n"
        f"- 安全承诺：全部数据读取、解密、预览与导出均仅在本机完成，不上传任何个人数据。\n\n"
        f"## 本版体积\n\n"
        f"- 免安装目录：`{APP_NAME}/`（{unpacked_mb:.2f} MB，其中原生桌面宿主约 365 KB）\n"
        f"{zip_line}"
        f"{ui_line}"
        f"- 完整性校验：详见同目录 `SHA256SUMS.json`\n"
    )
    (output_dir / "RELEASE_NOTES.md").write_text(text, encoding="utf-8")


def build_webview2_package(backend_exe: Path, output_dir: Path, *, replace: bool = False, make_zip: bool = True) -> dict:
    """编译原生 C++17 WebView2 轻量宿主并组装正式发布包，执行四视图真截图端到端自检。"""
    gxx = shutil.which("g++")
    windres = shutil.which("windres")
    if not gxx or not windres:
        raise RuntimeError("未在 PATH 中找到 MinGW g++ 或 windres，无法编译原生 WebView2 宿主。")

    sdk_dir = ensure_webview2_sdk()
    staging = WORK_ROOT / "webview2_stage"
    if staging.exists():
        shutil.rmtree(staging)
    app_dir = staging / APP_NAME
    app_dir.mkdir(parents=True, exist_ok=True)

    res_obj = staging / "app.res"
    # 使用纯 ASCII 临时路径供 MinGW ld.exe 写出，避免英文系统代码页 (CP1252) 下中文路径报错，再以 Unicode API 移动重命名
    raw_host_exe = staging / "host_native.exe"
    host_exe = app_dir / f"{APP_NAME}.exe"
    print(f"[build_release] 正在编译原生 C++17 WebView2 正式宿主 (v{APP_VERSION}) …", flush=True)
    r_rc = subprocess.run([windres, str(NATIVE_HOST_DIR / "app.rc"), "-O", "coff", "-o", str(res_obj)], check=False)
    if r_rc.returncode != 0:
        raise RuntimeError(f"windres 编译资源失败，退出码 {r_rc.returncode}")

    r_cxx = subprocess.run(
        [
            gxx, "-std=c++17", "-O2", "-s", "-Wall", "-Wextra",
            "-mwindows", "-municode",
            str(NATIVE_HOST_DIR / "main.cpp"), str(res_obj),
            f"-I{sdk_dir / 'include'}",
            "-o", str(raw_host_exe),
            "-static", "-static-libgcc", "-static-libstdc++",
            "-lole32", "-loleaut32", "-lshell32", "-lshlwapi", "-ldwmapi", "-luuid", "-lcomdlg32",
        ],
        check=False,
    )
    if r_cxx.returncode != 0 or not raw_host_exe.is_file():
        raise RuntimeError(f"g++ 编译原生 WebView2 宿主失败，退出码 {r_cxx.returncode}")
    shutil.move(str(raw_host_exe), str(host_exe))

    host_imports = verify_pe_system_imports(host_exe)
    print(f"[build_release] 原生宿主 PE 导入校验通过（仅系统 DLL）：{', '.join(host_imports)}", flush=True)

    shutil.copy2(sdk_dir / "x64" / "WebView2Loader.dll", app_dir / "WebView2Loader.dll")
    if (sdk_dir / "LICENSE.txt").is_file():
        shutil.copy2(sdk_dir / "LICENSE.txt", app_dir / "WEBVIEW2-LICENSE.txt")
    shutil.copytree(DESKTOP_V2_DIR / "dist", app_dir / "dist")
    shutil.copytree(backend_exe.parent, app_dir / "backend")

    for item in app_dir.rglob("*"):
        if item.suffix.lower() in {".db", ".sqlite", ".sqlite3"}:
            raise RuntimeError(f"构建产物包含未允许的数据库文件：{item}")
    verify_bundled_resources(app_dir / "backend")
    for bundled_exe in (
        app_dir / "backend" / f"{BACKEND_EXE_NAME}.exe",
        app_dir / "backend" / "_internal" / "resources" / "silk" / "silk_codec.exe",
        app_dir / "backend" / "_internal" / "resources" / "image" / "runtime" / "ffmpeg.exe",
    ):
        if bundled_exe.is_file():
            verify_pe_system_imports(bundled_exe)

    selftest_root = WORK_ROOT / "webview2_selftest"
    if selftest_root.exists():
        shutil.rmtree(selftest_root)
    selftest_root.mkdir(parents=True, exist_ok=True)
    screenshot_path = WORK_ROOT / "webview2-selftest.png"

    # 自检使用仅含 Windows 系统目录的纯净 PATH，彻底剥离 CI/开发机的 MinGW/MSYS2 目录以模拟纯净用户环境
    sys_root = os.environ.get("SystemRoot", r"C:\Windows")
    clean_env = os.environ.copy()
    clean_env["PATH"] = f"{sys_root}\\System32;{sys_root};{sys_root}\\System32\\Wbem"

    print(f"[build_release] 正在对 v{APP_VERSION} 正式包执行纯净环境冻结态自检：{host_exe} …", flush=True)
    proc = subprocess.run(
        [
            str(host_exe),
            "--demo",
            "--self-test",
            "--data-dir",
            str(selftest_root),
            "--cache-dir",
            str(selftest_root / "cache"),
            "--screenshot",
            str(screenshot_path),
        ],
        cwd=str(app_dir),
        env=clean_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
    json_line = ""
    for line in proc.stdout.splitlines():
        candidate = line.strip()
        if candidate.startswith("{") and candidate.endswith("}"):
            json_line = candidate
            break
    if proc.returncode != 0 or not json_line:
        raise RuntimeError(
            f"原生 WebView2 自检失败（退出码 {proc.returncode}）\nSTDOUT: {proc.stdout[-500:]}\nSTDERR: {proc.stderr[-500:]}"
        )
    selftest_report = json.loads(json_line)
    if not selftest_report.get("ok") or selftest_report.get("root_len", 0) < 500:
        raise RuntimeError(f"原生 WebView2 自检未通过：{selftest_report}")
    if not screenshot_path.is_file() or screenshot_path.stat().st_size < 5000:
        raise RuntimeError(f"原生 WebView2 自检未生成有效截图：{screenshot_path}")
    selftest_report["screenshot"] = str(screenshot_path)
    selftest_report["screenshot_bytes"] = screenshot_path.stat().st_size

    if output_dir.exists():
        if not replace:
            raise RuntimeError(f"目标输出目录已存在（传入 --replace 可覆盖）：{output_dir}")
        shutil.rmtree(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    final_app_dir = output_dir / APP_NAME
    shutil.move(str(app_dir), str(final_app_dir))

    zip_path: Path | None = None
    ui_zip_path: Path | None = None
    checksums: dict[str, str] = {}
    sizes: dict[str, int] = {}
    if make_zip:
        zip_path = output_dir / f"{RELEASE_SLUG}_v{APP_VERSION}_Windows_x64.zip"
        print(f"[build_release] 正在压缩正式分发 ZIP：{zip_path.name} …", flush=True)
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
            for file_path in sorted(final_app_dir.rglob("*")):
                if file_path.is_file():
                    archive.write(file_path, Path(APP_NAME) / file_path.relative_to(final_app_dir))
        checksums[zip_path.name] = sha256_file(zip_path)
        sizes[zip_path.name] = zip_path.stat().st_size

        ui_zip_path = output_dir / f"{UI_HOT_PACKAGE_PREFIX}{APP_VERSION}.zip"
        dist_dir = final_app_dir / "dist"
        print(f"[build_release] 正在压缩前端热更包：{ui_zip_path.name} …", flush=True)
        with zipfile.ZipFile(ui_zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
            for file_path in sorted(dist_dir.rglob("*")):
                if file_path.is_file():
                    archive.write(file_path, file_path.relative_to(dist_dir))
        checksums[ui_zip_path.name] = sha256_file(ui_zip_path)
        sizes[ui_zip_path.name] = ui_zip_path.stat().st_size

    checksums[f"{APP_NAME}/{APP_NAME}.exe"] = sha256_file(final_app_dir / f"{APP_NAME}.exe")
    checksums[f"{APP_NAME}/WebView2Loader.dll"] = sha256_file(final_app_dir / "WebView2Loader.dll")
    checksums[f"{APP_NAME}/backend/{BACKEND_EXE_NAME}.exe"] = sha256_file(
        final_app_dir / "backend" / f"{BACKEND_EXE_NAME}.exe"
    )
    (output_dir / "SHA256SUMS.json").write_text(
        json.dumps(
            {"app_name": APP_NAME, "version": APP_VERSION, "files": checksums, "sizes": sizes},
            ensure_ascii=False,
            indent=2,
        ) + "\n",
        encoding="utf-8",
    )

    unpacked_bytes = sum(p.stat().st_size for p in final_app_dir.rglob("*") if p.is_file())
    unpacked_mb = round(unpacked_bytes / 1048576, 2)
    zip_mb = round(zip_path.stat().st_size / 1048576, 2) if zip_path and zip_path.is_file() else None
    ui_zip_kb = round(ui_zip_path.stat().st_size / 1024, 1) if ui_zip_path and ui_zip_path.is_file() else None
    _write_release_notes(output_dir, unpacked_mb, zip_mb, ui_zip_kb)

    return {
        "ok": True,
        "version": APP_VERSION,
        "host": "webview2-native",
        "output_dir": str(output_dir),
        "executable": str(final_app_dir / f"{APP_NAME}.exe"),
        "portable_zip": str(zip_path) if zip_path else None,
        "ui_hot_zip": str(ui_zip_path) if ui_zip_path else None,
        "host_exe_kb": round((final_app_dir / f"{APP_NAME}.exe").stat().st_size / 1024, 1),
        "unpacked_mb": unpacked_mb,
        "zip_mb": zip_mb,
        "ui_zip_kb": ui_zip_kb,
        "selftest": selftest_report,
    }


def build_tauri_portable(backend_exe: Path, output_dir: Path, *, replace: bool = False) -> Path:
    """编译 Tauri 2 原生可执行程序并与并发后台组装独立便携包（需 MSVC Build Tools）。"""
    if not check_msvc_linker():
        raise RuntimeError(
            "当前机器未检测到 Visual Studio C++ Build Tools（缺少 link.exe），无法编译 Tauri 2 Windows 原生程序。\n"
            "请直接使用默认 `--release` 模式通过 MinGW g++ 编译原生 WebView2 正式版。"
        )

    print("[build_release] 正在编译 Tauri 2 Rust 原生宿主（release）…", flush=True)
    res = subprocess.run(["cargo", "build", "--release"], cwd=str(TAURI_DIR), check=False)
    if res.returncode != 0:
        raise RuntimeError(f"Tauri Rust 编译失败，退出码 {res.returncode}")

    tauri_exe = TAURI_DIR / "target" / "release" / "wxarchive.exe"
    if not tauri_exe.is_file():
        raise RuntimeError(f"未找到 Tauri 编译产物：{tauri_exe}")

    if output_dir.exists():
        if not replace:
            raise RuntimeError(f"目标输出目录已存在（传入 --replace 可覆盖）：{output_dir}")
        shutil.rmtree(output_dir)

    app_dir = output_dir / APP_NAME
    app_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(tauri_exe, app_dir / f"{APP_NAME}.exe")
    shutil.copytree(backend_exe.parent, app_dir / "backend")
    verify_bundled_resources(app_dir / "backend")

    checksums = {}
    for file_path in sorted(app_dir.rglob("*")):
        if file_path.is_file():
            rel = file_path.relative_to(output_dir).as_posix()
            checksums[rel] = sha256_file(file_path)

    (output_dir / "SHA256SUMS.json").write_text(
        json.dumps({"app_name": APP_NAME, "version": APP_VERSION, "files": checksums}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return output_dir


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=f"{APP_NAME} v{APP_VERSION} 正式发布与构建脚本")
    parser.add_argument("--check", action="store_true", help="仅检查本机构建环境就绪状态")
    parser.add_argument("--backend-only", action="store_true", help="仅构建并自检 MomentsBackendServer.exe")
    parser.add_argument("--release", "--webview2", dest="release", action="store_true",
                        help="完整构建并自检原生 WebView2 Windows x64 正式版（~32 MB 解压 / ~13.7 MB ZIP）")
    parser.add_argument("--tauri", action="store_true", help="完整构建前端、并发后台与 Tauri 2 便携包（需 MSVC）")
    parser.add_argument("--reuse-backend", action="store_true", help="复用已打包并通过校验的 MomentsBackendServer.exe")
    parser.add_argument("--no-zip", action="store_true", help="仅输出免安装应用目录，不打包分发 ZIP")
    parser.add_argument("--output", default="", help="自定义发布输出目录")
    parser.add_argument("--replace", action="store_true", help="允许覆盖已存在的同名输出目录")
    args = parser.parse_args(argv)

    if args.check or not (args.backend_only or args.release or args.tauri):
        print(json.dumps(run_check(), ensure_ascii=False, indent=2))
        return 0

    WORK_ROOT.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()

    if args.backend_only:
        exe = build_backend_exe(reuse_existing=False)
        report = selftest_backend_exe(exe)
        report["elapsed_seconds"] = round(time.monotonic() - started, 2)
        (WORK_ROOT / "backend-selftest.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    if args.release:
        build_frontend()
        exe = build_backend_exe(reuse_existing=args.reuse_backend)
        selftest_backend_exe(exe)
        out_dir = Path(args.output).resolve() if args.output else DEFAULT_RELEASE_OUTPUT
        report = build_webview2_package(exe, out_dir, replace=args.replace, make_zip=not args.no_zip)
        report["elapsed_seconds"] = round(time.monotonic() - started, 2)
        (WORK_ROOT / "release-delivery.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    if args.tauri:
        build_frontend()
        exe = build_backend_exe(reuse_existing=args.reuse_backend)
        selftest_backend_exe(exe)
        out_dir = Path(args.output).resolve() if args.output else DEFAULT_TAURI_OUTPUT
        out = build_tauri_portable(exe, out_dir, replace=args.replace)
        print(f"[build_release] Tauri 2 便携包已输出至：{out}（耗时 {round(time.monotonic() - started, 1)}s）")
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
