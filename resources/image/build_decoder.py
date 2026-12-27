"""Bootstrap GNU make and build a bounded native HEVC/PNG-only FFmpeg.

Uses only public pinned sources, existing GCC/Git-bash and private build dirs.
Never installs tools or changes the system PATH. Does not publish the binary.
"""
from concurrent.futures import ThreadPoolExecutor
import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import tempfile
from urllib.request import Request, urlopen

WORK = Path(__file__).resolve().parent
SOURCES = WORK / "sources"
BUILD = WORK / "build"
GCC_BIN = Path(shutil.which("gcc") or "gcc").absolute().parent
BASH = Path(shutil.which("bash") or "bash.exe").absolute()
GIT_BIN = BASH.parent.parent / "usr/bin"
TOOLS = BUILD / "tools"
PINNED = {
    "make-4.4.1.tar.gz": "dd16fb1d67bfab79a72f5e8390735c49e3e8e70b4945a15ab1f81ddb78658fb3",
    "zlib-1.3.1.tar.gz": "9a93b2b7dfdac77ceba5a558a580e74667dd6fede4585b91eefb60f03b72df23",
    "ffmpeg-d4070a14cecc7e29eb278f9b6036c2284255f70d-source.tar.gz": "d5cd1dbfc7959c09b8af96640b4596ba333b6895f533ddb688aa0f13e00341f8",
}
SOURCE_URLS = {
    "make-4.4.1.tar.gz": "https://ftp.gnu.org/gnu/make/make-4.4.1.tar.gz",
    "zlib-1.3.1.tar.gz": "https://zlib.net/fossils/zlib-1.3.1.tar.gz",
    "ffmpeg-d4070a14cecc7e29eb278f9b6036c2284255f70d-source.tar.gz": "https://codeload.github.com/FFmpeg/FFmpeg/tar.gz/d4070a14cecc7e29eb278f9b6036c2284255f70d",
}


def run(command, cwd, log_name, *, env=None):
    with (BUILD / log_name).open("w", encoding="utf-8") as log:
        result = subprocess.run([str(x) for x in command], cwd=cwd, stdout=log, stderr=subprocess.STDOUT,
                                env=env, creationflags=subprocess.CREATE_NO_WINDOW)
    if result.returncode:
        raise RuntimeError(log_name + " failed: " + str(result.returncode))


def _ensure_source(name):
    """本地缺少上游源码归档时，按固定官方 URL 下载并严格校验 SHA-256。"""
    target = SOURCES / name
    if target.is_file():
        return target
    url = SOURCE_URLS[name]
    SOURCES.mkdir(parents=True, exist_ok=True)
    tmp_path = None
    try:
        req = Request(url, headers={"User-Agent": "wxarchive-decoder-builder"})
        with tempfile.NamedTemporaryFile(dir=SOURCES, prefix=".dl-", suffix=".part", delete=False) as out:
            tmp_path = Path(out.name)
            digest = hashlib.sha256()
            total = 0
            with urlopen(req, timeout=120) as resp:
                while chunk := resp.read(1024 * 1024):
                    total += len(chunk)
                    if total > 64 * 1024 * 1024:
                        raise RuntimeError("Downloaded source archive exceeds size limit: " + name)
                    digest.update(chunk)
                    out.write(chunk)
        if digest.hexdigest() != PINNED[name]:
            raise RuntimeError("Downloaded source hash mismatch: " + name)
        os.replace(tmp_path, target)
        tmp_path = None
        return target
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def extract(name):
    data = _ensure_source(name).read_bytes()
    if hashlib.sha256(data).hexdigest() != PINNED[name]:
        raise RuntimeError("Source hash mismatch: " + name)
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        top = archive.getmembers()[0].name.split("/")[0]
        target = BUILD / "sources" / top
        if not target.exists():
            archive.extractall(BUILD / "sources", filter="data")
    return target


def private_env():
    env = dict(os.environ)
    # This environment belongs only to these build child processes.
    env["PATH"] = os.pathsep.join(map(str, (TOOLS, GCC_BIN, GIT_BIN))) + os.pathsep + env["PATH"]
    temporary = BUILD / "temp"
    temporary.mkdir(exist_ok=True)
    assert temporary.resolve().is_relative_to(BUILD.resolve())
    env["TMPDIR"] = temporary.as_posix()
    env["TEMP"] = str(temporary)
    env["TMP"] = str(temporary)
    return env


def bootstrap_make(source):
    target = TOOLS / "make.exe"
    if target.exists():
        return target
    output = source / "GccRel"
    output.mkdir(exist_ok=True)
    (output / "src").mkdir(exist_ok=True)
    (output / "lib").mkdir(exist_ok=True)
    shutil.copyfile(source / "src/config.h.W32", output / "src/config.h")
    shutil.copyfile(source / "lib/glob.in.h", output / "lib/glob.h")
    shutil.copyfile(source / "lib/fnmatch.in.h", output / "lib/fnmatch.h")
    script = (source / "build_w32.bat").read_text()
    names = re.findall(r"^call :Compile ([A-Za-z0-9_/-]+)(?: GUILE)?$", script, re.M)
    objects = []
    commands = []
    for name in names:
        dest = output / (name + ".o")
        dest.parent.mkdir(parents=True, exist_ok=True)
        objects.append(dest)
        commands.append([GCC_BIN / "gcc.exe", "-mthreads", "-std=gnu99", "-O2",
                         "-I" + str(output / "src"), "-I" + str(source / "src"),
                         "-I" + str(output / "lib"), "-I" + str(source / "lib"),
                         "-I" + str(source / "src/w32/include"), "-DHAVE_CONFIG_H",
                         "-o", dest, "-c", source / (name + ".c")])

    def compile(item):
        index, command = item
        run(command, source, "make-bootstrap-" + str(index) + ".log", env=private_env())
    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(compile, enumerate(commands)))
    run([GCC_BIN / "gcc.exe", "-mthreads", "-static", "-static-libgcc", "-O2", "-o", target, *objects,
         "-lkernel32", "-luser32", "-lgdi32", "-lwinspool", "-lcomdlg32", "-ladvapi32", "-lshell32",
         "-lole32", "-loleaut32", "-luuid", "-lodbc32", "-lodbccp32"], source, "make-bootstrap-link.log", env=private_env())
    return target


def main():
    global SOURCES, BUILD, TOOLS, GCC_BIN, GIT_BIN, BASH
    parser = argparse.ArgumentParser()
    parser.add_argument("--sources", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--gcc-bin", type=Path)
    parser.add_argument("--git-bash", type=Path)
    parser.add_argument("--resume", action="store_true", help="Reuse an existing generated FFmpeg configuration")
    args = parser.parse_args()
    if args.sources:
        SOURCES = args.sources.absolute()
    if args.output:
        BUILD = args.output.absolute()
        TOOLS = BUILD / "tools"
    if args.gcc_bin:
        GCC_BIN = args.gcc_bin.absolute()
    if args.git_bash:
        BASH = args.git_bash.absolute()
        GIT_BIN = BASH.parent.parent / "usr/bin"
    BUILD.mkdir(parents=True, exist_ok=True)
    TOOLS.mkdir(exist_ok=True)
    (BUILD / "sources").mkdir(exist_ok=True)
    make = bootstrap_make(extract("make-4.4.1.tar.gz"))
    zlib = extract("zlib-1.3.1.tar.gz")
    run([make, "-f", "win32/Makefile.gcc", "-j6", "libz.a"], zlib, "zlib-build.log", env=private_env())
    prefix = BUILD / "prefix"
    (prefix / "lib").mkdir(parents=True, exist_ok=True)
    (prefix / "include").mkdir(exist_ok=True)
    shutil.copyfile(zlib / "libz.a", prefix / "lib/libz.a")
    for name in ("zlib.h", "zconf.h"):
        shutil.copyfile(zlib / name, prefix / "include" / name)
    ffmpeg = extract("ffmpeg-d4070a14cecc7e29eb278f9b6036c2284255f70d-source.tar.gz")
    target = BUILD / "ffmpeg-build"
    target.mkdir(exist_ok=True)
    configure = ffmpeg / "configure"
    switches = [
        "--target-os=mingw32", "--arch=x86_64", "--cc=gcc", "--cxx=g++", "--ar=ar", "--ranlib=ranlib", "--nm=nm",
        "--disable-autodetect", "--disable-everything", "--disable-network", "--disable-gpl", "--disable-nonfree",
        "--enable-version3", "--disable-x86asm", "--disable-shared", "--enable-static", "--enable-small",
        "--disable-debug", "--disable-doc", "--disable-ffplay", "--disable-ffprobe", "--enable-ffmpeg",
        "--enable-avcodec", "--enable-avformat", "--enable-avfilter", "--enable-swscale", "--enable-avutil",
        "--disable-avdevice", "--disable-swresample", "--enable-w32threads",
        "--enable-decoder=hevc", "--enable-parser=hevc", "--enable-encoder=png", "--enable-demuxer=hevc",
        "--enable-muxer=image2pipe", "--enable-protocol=pipe", "--enable-filter=buffer,buffersink,format,scale",
        "--enable-zlib", "--extra-cflags=-I" + prefix.joinpath("include").as_posix(),
        "--extra-ldflags=-L" + prefix.joinpath("lib").as_posix() + " -static -static-libgcc",
        "--extra-version=wechat-image-native-hevc", "--prefix=" + prefix.as_posix(),
    ]
    (BUILD / "configure-arguments.json").write_text(json.dumps(switches, indent=2) + "\n")
    if not args.resume:
        run([BASH, "--noprofile", "--norc", configure.as_posix(), *switches], target, "ffmpeg-configure.log", env=private_env())
    # Configure runs in MSYS; native Windows GNU make reads the generated
    # files itself, so normalize only generated source paths to drive syntax.
    windows_source = ffmpeg.as_posix()
    msys_source = "/" + windows_source[0].lower() + windows_source[2:]
    for generated in (target / "Makefile", target / "ffbuild/config.mak"):
        text = generated.read_text()
        generated.write_text(text.replace(msys_source, windows_source), newline="\n")
    # GitHub source archives have no .git directory; avoid inheriting the
    # containing application's Git revision when generating version metadata.
    version_header = target / "libavutil/ffversion.h"
    if version_header.exists() and "n9.0.2-48-gd4070a14ce" not in version_header.read_text():
        version_header.unlink()
    run([make, "REVISION=n9.0.2-48-gd4070a14ce", "-j6", "ffmpeg.exe"], target, "ffmpeg-build.log", env=private_env())
    print(json.dumps({"ok": True, "candidate": str(target / "ffmpeg.exe"),
                      "byte_length": (target / "ffmpeg.exe").stat().st_size,
                      "sha256": hashlib.sha256((target / "ffmpeg.exe").read_bytes()).hexdigest()}, indent=2))


if __name__ == "__main__":
    main()
