"""校验或从固定 SHA-256 上游源码重建运行期媒体解码器（绝不读取任何微信账号数据）。"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from urllib.request import Request, urlopen
import zipfile

ROOT = Path(__file__).resolve().parents[1]
MANIFEST_PATH = ROOT / "resources" / "resource-manifest.json"


def sha256(path: Path) -> str:
    """计算文件的 SHA-256 十六进制摘要。"""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _verify_ffmpeg_capabilities(ffmpeg_exe: Path) -> None:
    """校验编译产出的最小 FFmpeg 仅启用原生 HEVC 解码、PNG 编码与 pipe 协议，禁用网络与 GPL。"""
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    ver = subprocess.check_output([str(ffmpeg_exe), "-version"], text=True, stderr=subprocess.STDOUT, timeout=20, creationflags=creationflags)
    if "wechat-image-native-hevc" not in ver or "--disable-network" not in ver or "--disable-gpl" not in ver:
        raise RuntimeError("编译出的 ffmpeg.exe 版本标记或安全配置开关不符合预期。")
    decoders = subprocess.check_output([str(ffmpeg_exe), "-hide_banner", "-decoders"], text=True, stderr=subprocess.STDOUT, timeout=20, creationflags=creationflags)
    encoders = subprocess.check_output([str(ffmpeg_exe), "-hide_banner", "-encoders"], text=True, stderr=subprocess.STDOUT, timeout=20, creationflags=creationflags)
    protocols = subprocess.check_output([str(ffmpeg_exe), "-hide_banner", "-protocols"], text=True, stderr=subprocess.STDOUT, timeout=20, creationflags=creationflags)
    if "hevc" not in decoders or "png" not in encoders or "pipe" not in protocols:
        raise RuntimeError("编译出的 ffmpeg.exe 缺少必需的 hevc/png/pipe 能力。")


def _build_ffmpeg(target: Path) -> None:
    """使用 resources/image/build_decoder.py 从固定 SHA-256 上游源码编译最小 FFmpeg。"""
    builder = ROOT / "resources" / "image" / "build_decoder.py"
    gcc_path = shutil.which("gcc")
    if not gcc_path:
        raise SystemExit("未在 PATH 中找到 MinGW gcc，无法编译 FFmpeg 图像解码器。")
    git_bash = shutil.which("bash")
    for candidate in (
        Path(r"C:\Program Files\Git\bin\bash.exe"),
        Path(r"C:\Program Files\Git\usr\bin\bash.exe"),
    ):
        if candidate.is_file():
            git_bash = str(candidate)
            break
    if not git_bash or not Path(git_bash).is_file():
        raise SystemExit("未找到 Git Bash，无法运行 FFmpeg configure。")

    work_dir = (ROOT / "work" / "ffmpeg-decoder-build").resolve()
    if work_dir.exists():
        shutil.rmtree(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        sys.executable,
        str(builder),
        "--gcc-bin",
        str(Path(gcc_path).resolve().parent),
        "--git-bash",
        str(Path(git_bash).resolve()),
        "--output",
        str(work_dir),
    ]
    print("[setup_resources] 正在从固定 SHA-256 源码构建极简 LGPL-3.0 FFmpeg 解码器…", flush=True)
    res = subprocess.run(cmd, cwd=str(ROOT / "resources" / "image"), check=False)
    candidate_exe = work_dir / "ffmpeg-build" / "ffmpeg.exe"
    if res.returncode != 0 or not candidate_exe.is_file():
        raise SystemExit(f"编译 FFmpeg 图像解码器失败（退出码 {res.returncode}），请查看 {work_dir} 下日志。")
    _verify_ffmpeg_capabilities(candidate_exe)
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(candidate_exe, target)
    shutil.rmtree(work_dir, ignore_errors=True)


def restore(entry: dict, directory: Path, archives: dict, *, build_missing: bool = False, sync_manifest: bool = False) -> bool:
    """校验或恢复单个运行资源；若更新了清单条目摘要则返回 True。"""
    target = ROOT / "resources" / entry["path"]
    if target.is_file():
        actual = sha256(target)
        if actual == entry["sha256"]:
            print("Verified:", entry["path"])
            return False
        if sync_manifest:
            if entry.get("component") == "image":
                _verify_ffmpeg_capabilities(target)
            entry["sha256"] = actual
            if "byte_length" in entry:
                entry["byte_length"] = target.stat().st_size
            print("Synced manifest hash:", entry["path"], actual)
            return True
        raise SystemExit("Existing resource failed integrity validation: " + entry["path"])

    if entry.get("build"):
        if entry.get("component") == "image":
            if not build_missing:
                raise SystemExit(
                    "The pinned image decoder is missing. Run `python scripts/setup_resources.py --build-missing --sync-manifest` "
                    "or see resources/image/BUILDING.md to rebuild from the verified sources."
                )
            _build_ffmpeg(target)
        else:
            scripts_dir = str(Path(__file__).resolve().parent)
            if scripts_dir not in sys.path:
                sys.path.insert(0, scripts_dir)
            from build_silk_decoder import build as build_silk
            build_silk(target)
        actual = sha256(target)
        if actual != entry["sha256"]:
            if sync_manifest:
                entry["sha256"] = actual
                if "byte_length" in entry:
                    entry["byte_length"] = target.stat().st_size
                print("Rebuilt & synced:", entry["path"], actual)
                return True
            raise SystemExit("Rebuilt resource hash differs from the pinned compiler output: " + entry["path"])
        print("Rebuilt:", entry["path"])
        return False

    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        archive_url = entry.get("archive_url")
        if archive_url:
            key = (archive_url, entry["archive_sha256"])
            if key not in archives:
                archive_path = directory / (entry["archive_sha256"] + ".zip")
                with archive_path.open("wb") as stream, urlopen(
                    Request(archive_url, headers={"User-Agent": "wxarchive-resource-setup"}), timeout=60
                ) as response:
                    total = 0
                    while chunk := response.read(1024 * 1024):
                        total += len(chunk)
                        if total > 120_000_000:
                            raise ValueError("Resource archive exceeds expected size limit")
                        stream.write(chunk)
                if sha256(archive_path) != entry["archive_sha256"]:
                    raise SystemExit("Downloaded archive failed integrity validation: " + entry["path"])
                archives[key] = archive_path
            with (
                zipfile.ZipFile(archives[key]) as archive,
                archive.open(entry["archive_member"]) as source,
                tempfile.NamedTemporaryFile(dir=target.parent, suffix=".part", delete=False) as stream,
            ):
                temporary = Path(stream.name)
                total = 0
                while chunk := source.read(1024 * 1024):
                    total += len(chunk)
                    if total > 120_000_000:
                        raise ValueError("Resource member exceeds expected size limit")
                    stream.write(chunk)
        else:
            with tempfile.NamedTemporaryFile(dir=target.parent, suffix=".part", delete=False) as stream:
                temporary = Path(stream.name)
                with urlopen(
                    Request(entry["url"], headers={"User-Agent": "wxarchive-resource-setup"}), timeout=60
                ) as response:
                    total = 0
                    while chunk := response.read(1024 * 1024):
                        total += len(chunk)
                        if total > 120_000_000:
                            raise ValueError("Resource exceeds expected size limit")
                        stream.write(chunk)
        if sha256(temporary) != entry["sha256"]:
            raise SystemExit("Downloaded resource failed integrity validation: " + entry["path"])
        os.replace(temporary, target)
        print("Restored:", entry["path"])
        return False
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="校验或按固定 SHA-256 源码构建随包媒体解码器。")
    parser.add_argument("--build-missing", action="store_true", help="缺失 SILK 或 FFmpeg 解码器时自动从固定源码编译")
    parser.add_argument("--sync-manifest", action="store_true", help="将新工具链编译并通过能力校验的解码器哈希同步到当前工作区 manifest（供 CI / 新环境打包）")
    args = parser.parse_args(argv)

    resources = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    modified = False
    base_dir = ROOT / "work" if (ROOT / "work").is_dir() else ROOT
    with tempfile.TemporaryDirectory(prefix="pinned-runtime-", dir=base_dir) as directory:
        archives: dict = {}
        for entry in resources["files"]:
            if restore(entry, Path(directory), archives, build_missing=args.build_missing, sync_manifest=args.sync_manifest):
                modified = True
    if modified:
        MANIFEST_PATH.write_text(json.dumps(resources, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print("Updated manifest:", MANIFEST_PATH.relative_to(ROOT).as_posix())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
