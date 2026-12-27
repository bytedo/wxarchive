"""Convert the bounded local WXGF HEVC container to an offline PNG/GIF.

The partition layout and alternating animation/mask streams are documented
by the public chatlog dat2img implementation. A pinned LGPL FFmpeg process
decodes bounded HEVC into PNG; Pillow composes the local animation masks.
No system executable, Python codec wheel or network service is involved.
"""
from __future__ import annotations

from functools import lru_cache
import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time
import warnings

from sns_snapshot import check_cancel


MAX_BYTES = 64 * 1024 * 1024
MAX_PIXELS = 32 * 1024 * 1024
MAX_TOTAL_PIXELS = 64 * 1024 * 1024
MAX_PARTITIONS = 128
MAX_FRAMES = 64
MAX_DECODE_SECONDS = 30.0
CODEC_RESOURCE = "image/runtime/ffmpeg.exe"
_PNG = b"\x89PNG\r\n\x1a\n"


class ImageConversionError(ValueError):
    def __init__(self, code="image_conversion_failed"):
        self.code = code
        super().__init__({
            "image_converter_unavailable": "图片已解密为微信专用格式，当前图片转换组件不可用；原始记录仍保留。",
            "image_conversion_limit": "微信专用图片超出当前转换上限；原始记录仍保留。",
            "image_conversion_failed": "微信专用图片未能转换为可显示的图片；原始记录仍保留。",
        }[code])


def wxgf_partitions(payload):
    """Find length-framed Annex B partitions, bounded independently of codecs."""
    if (not isinstance(payload, bytes) or not 15 <= len(payload) <= MAX_BYTES
            or payload[:4] != b"wxgf" or payload[4] >= len(payload)):
        raise ImageConversionError()
    for marker in (b"\0\0\0\1", b"\0\0\1"):
        parts, offset = [], payload[4]
        while offset < len(payload):
            position = payload.find(marker, offset)
            if position < 0:
                break
            length = int.from_bytes(payload[position - 4:position], "big") if position >= 4 else 0
            if 0 < length <= len(payload) - position:
                parts.append((position, length))
                if len(parts) > MAX_PARTITIONS:
                    raise ImageConversionError("image_conversion_limit")
                offset = position + length
            else:
                offset = position + 1
        if parts:
            return parts
    raise ImageConversionError()


def _regular_runtime(path, bundle):
    if path.resolve() != path or not path.is_relative_to(bundle):
        raise ImageConversionError("image_converter_unavailable")
    for parent in (bundle, *reversed(path.parents)):
        if parent.is_relative_to(bundle):
            info = parent.lstat()
            if getattr(info, "st_file_attributes", 0) & 0x400 or not stat.S_ISDIR(info.st_mode):
                raise ImageConversionError("image_converter_unavailable")
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
            or not 0 < info.st_size <= 512 * 1024 * 1024):
        raise ImageConversionError("image_converter_unavailable")
    return info


@lru_cache(maxsize=4)
def _verified_runtime(bundle, signature):
    for relative, length, modified, inode, expected in signature:
        path = bundle / "resources" / relative
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
        info = _regular_runtime(path, bundle)
        if ((info.st_size, info.st_mtime_ns, info.st_ino) != (length, modified, inode)
                or digest.hexdigest() != expected):
            raise ImageConversionError("image_converter_unavailable")
    return bundle / "resources" / CODEC_RESOURCE


def _codec_path(bundle_dir=None):
    """Verify the pinned runtime once per unchanged files, never search PATH."""
    from _paths import runtime_root
    bundle = runtime_root(bundle_dir)
    try:
        manifest_path = bundle / "resources" / "resource-manifest.json"
        if manifest_path.stat().st_size > 1024 * 1024:
            raise ImageConversionError("image_converter_unavailable")
        manifest = json.loads(manifest_path.read_text("utf-8"))
        files = [entry for entry in manifest["files"] if entry["path"].startswith("image/runtime/")]
        if not 1 <= len(files) <= 24 or sum(entry["path"] == CODEC_RESOURCE for entry in files) != 1:
            raise ImageConversionError("image_converter_unavailable")
        signature = []
        for entry in files:
            relative, expected = entry["path"], entry["sha256"]
            if (not re.fullmatch(r"image/runtime/(?:ffmpeg\.exe|[A-Za-z0-9_-]+\.dll)", relative)
                    or not re.fullmatch(r"[a-f0-9]{64}", expected)):
                raise ImageConversionError("image_converter_unavailable")
            info = _regular_runtime(bundle / "resources" / relative, bundle)
            signature.append((relative, info.st_size, info.st_mtime_ns, info.st_ino, expected))
        return _verified_runtime(bundle, tuple(sorted(signature)))
    except (OSError, ValueError, KeyError, TypeError):
        raise ImageConversionError("image_converter_unavailable") from None


def _png_frames(data, cancel):
    """Parse image2pipe framing and enforce bounds before Pillow allocates."""
    from PIL import Image
    frames, pixels, offset = [], 0, 0
    while offset < len(data):
        check_cancel(cancel)
        start = offset
        if data[offset:offset + 8] != _PNG or len(data) - offset < 33:
            raise ImageConversionError()
        if data[offset + 8:offset + 16] != b"\0\0\0\rIHDR":
            raise ImageConversionError()
        width = int.from_bytes(data[offset + 16:offset + 20], "big")
        height = int.from_bytes(data[offset + 20:offset + 24], "big")
        size = width * height
        if (not 0 < size <= MAX_PIXELS or len(frames) >= MAX_FRAMES
                or pixels + size > MAX_TOTAL_PIXELS):
            raise ImageConversionError("image_conversion_limit")
        offset += 8
        chunks = 0
        while True:
            check_cancel(cancel)
            if len(data) - offset < 12 or chunks >= 4096:
                raise ImageConversionError()
            length = int.from_bytes(data[offset:offset + 4], "big")
            kind = data[offset + 4:offset + 8]
            if length > len(data) - offset - 12:
                raise ImageConversionError()
            offset += length + 12
            chunks += 1
            if kind == b"IEND":
                if length != 0:
                    raise ImageConversionError()
                break
        encoded = data[start:offset]
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            with Image.open(io.BytesIO(encoded)) as image:
                image.verify()
            with Image.open(io.BytesIO(encoded)) as image:
                if image.format != "PNG" or image.size != (width, height):
                    raise ImageConversionError()
                frames.append(image.convert("RGB"))
        pixels += size
    if not frames:
        raise ImageConversionError()
    return frames


def _frames(decoder, data, cancel):
    check_cancel(cancel)
    if not isinstance(data, bytes) or not 0 < len(data) <= MAX_BYTES:
        raise ImageConversionError("image_conversion_limit")
    # Decode one isolated HEVC elementary stream. Explicit pipe protocols and
    # a native codec prohibit a demuxer from following paths or remote URLs.
    command = [str(decoder), "-hide_banner", "-loglevel", "error", "-nostats", "-xerror",
               "-max_alloc", str(MAX_BYTES), "-protocol_whitelist", "pipe",
               "-threads", "1", "-max_pixels", str(MAX_PIXELS), "-c:v", "hevc",
               "-f", "hevc", "-i", "pipe:0", "-map", "0:v:0", "-an", "-sn", "-dn",
               "-frames:v", str(MAX_FRAMES + 1), "-fps_mode", "passthrough",
               "-c:v", "png", "-threads", "1", "-pix_fmt", "rgba", "-f", "image2pipe", "pipe:1"]
    with tempfile.TemporaryFile(mode="w+b") as output:
        try:
            process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=output,
                stderr=subprocess.DEVNULL, cwd=Path(decoder).parent,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError:
            raise ImageConversionError("image_converter_unavailable") from None
        try:
            deadline, first = time.monotonic() + MAX_DECODE_SECONDS, True
            while True:
                check_cancel(cancel)
                try:
                    process.communicate(input=data if first else None, timeout=.1)
                    break
                except subprocess.TimeoutExpired:
                    first = False
                    if time.monotonic() >= deadline or os.fstat(output.fileno()).st_size > MAX_BYTES:
                        raise ImageConversionError("image_conversion_limit")
            check_cancel(cancel)
            length = output.seek(0, 2)
            if length > MAX_BYTES:
                raise ImageConversionError("image_conversion_limit")
            if process.returncode != 0 or length <= 0:
                raise ImageConversionError()
            output.seek(0)
            return _png_frames(output.read(MAX_BYTES), cancel)
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)
            if process.stdin is not None and not process.stdin.closed:
                process.stdin.close()


def convert_wxgf(payload, *, cancel=None, bundle_dir=None):
    check_cancel(cancel)
    parts = wxgf_partitions(payload)
    decoder = _codec_path(bundle_dir)
    try:
        largest = max(parts, key=lambda part: part[1])
        animated = len(parts) > 1 and largest[1] / len(payload) < .6
        if animated:
            if len(parts) % 2:
                raise ImageConversionError()
            masks = _frames(decoder, b"".join(payload[start:start + length] for start, length in parts[::2]), cancel)
            images = _frames(decoder, b"".join(payload[start:start + length] for start, length in parts[1::2]), cancel)
            if not images or len(images) != len(masks):
                raise ImageConversionError()
            if sum(image.width * image.height for image in images) > MAX_TOTAL_PIXELS // 2:
                raise ImageConversionError("image_conversion_limit")
            for image, mask in zip(images, masks):
                check_cancel(cancel)
                if image.size != mask.size:
                    raise ImageConversionError()
                image.putalpha(mask.convert("L"))
            output = io.BytesIO()
            images[0].save(output, format="GIF", save_all=True, append_images=images[1:],
                           duration=33, loop=0, disposal=2)
        else:
            start, length = largest
            images = _frames(decoder, payload[start:start + length], cancel)
            if len(images) != 1:
                raise ImageConversionError()
            output = io.BytesIO()
            images[0].save(output, format="PNG")
        check_cancel(cancel)
        result = output.getvalue()
        if not 0 < len(result) <= MAX_BYTES:
            raise ImageConversionError("image_conversion_limit")
        return result
    except ImageConversionError:
        raise
    except Exception:
        check_cancel(cancel)
        raise ImageConversionError() from None
