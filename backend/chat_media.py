"""Recover local chat media for export without touching the list pipeline."""
from __future__ import annotations

from contextlib import closing, contextmanager
import hashlib
import io
import os
from pathlib import Path
import re
import sqlite3
import stat
import tempfile
import warnings
from wx_crypto import aes_cbc_decrypt_pkcs7, aes_ecb_decrypt_pkcs7
import xml.etree.ElementTree as ET

import chat_export
import chat_content
import chat_forward_media
from chat_media_index import MediaIndexError, lookup_resource_media
from chat_media_catalog import MediaCatalogError, MediaFileCatalog
from sns_snapshot import check_cancel, SnapshotCancelled
from chat_archive_resources import resource_path


KIND_BY_BASE_TYPE = {2: "image", 3: "image", 34: "voice", 43: "video",
                     47: "sticker", 62: "video"}
RESOURCE_CATEGORY = {"image": "images", "sticker": "stickers", "voice": "voice",
                     "video": "videos", "file": "files"}
IMAGE_FORMATS = {"jpeg": ("image/jpeg", "jpg"), "png": ("image/png", "png"),
                 "gif": ("image/gif", "gif"), "webp": ("image/webp", "webp")}
HARDLINK_TABLE = {kind: (kind + "_hardlink_info_v4", kind + "_hardlink_info_v3")
                  for kind in ("image", "video", "file")}
TEMP_PREFIX = ".chat-media-"
MAX_IMAGE_BYTES = 64 * 1024 * 1024
MAX_VOICE_BYTES = 64 * 1024 * 1024
MAX_STREAM_BYTES = 2 * 1024 * 1024 * 1024
V1_KEY = b"cfcd208495d565ef"
BLOCK_SIZE = 1024 * 1024
MAX_IMAGE_PIXELS = 32 * 1024 * 1024
MAX_CANDIDATES = 64
MAX_STICKER_CACHE_ENTRIES = 4096
MAX_MEDIA_SCAN_DEPTH = 64
MAX_CONTAINER_FOOTER = 32
MD5_PATTERN = re.compile(r"[0-9a-fA-F]{32}")


class MediaError(RuntimeError):
    pass


class SourceUnavailable(MediaError):
    def __init__(self, reason, code="media_source_unavailable"):
        self.code = code
        super().__init__(reason)


def _clean_temp(path):
    try:
        if path.exists():
            info = path.lstat()
            if (path.resolve() == path and stat.S_ISREG(info.st_mode)
                    and not getattr(info, "st_file_attributes", 0) & 0x400):
                path.unlink()
    except OSError:
        pass


def _regular(path, *, directory=False, allow_hardlinks=False):
    path = Path(path).absolute()
    info = path.lstat()
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if (path.resolve() != path or not expected(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & 0x400
            or not directory and not allow_hardlinks and info.st_nlink != 1):
        raise MediaError("导出资源位置含外部引用或非常规文件。")
    return info


def _asset(kind, status, *, path=None, mime_type=None, byte_length=None,
           sha256=None, source_type=None, reason=None, error_code=None,
           quality=None, full_image_status=None, width=None, height=None,
           available_format=None, original_path=None, original_byte_length=None,
           original_sha256=None):
    asset = {"kind": kind, "status": status, "path": path, "mime_type": mime_type,
             "byte_length": byte_length, "sha256": sha256, "source_type": source_type,
             "reason": reason}
    for key, value in (("error_code", error_code), ("quality", quality),
                       ("full_image_status", full_image_status), ("width", width),
                       ("height", height), ("available_format", available_format),
                       ("original_path", original_path),
                       ("original_byte_length", original_byte_length),
                       ("original_sha256", original_sha256)):
        if value is not None:
            asset[key] = value
    return asset


def _normalized_columns(columns):
    return {re.sub(r"[_\s]+", "", str(name)).casefold(): str(name) for name in columns}


def _attribute_value(node, *names):
    if node is None:
        return None
    for name in names:
        value = node.attrib.get(name)
        if value not in (None, ""):
            return value
    return None


def _parse_asset_image(payload):
    try:
        from PIL import Image
    except ImportError:
        return None
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(payload)) as image:
                if (image.format not in {"JPEG", "PNG", "GIF", "WEBP"}
                        or image.width * image.height > MAX_IMAGE_PIXELS):
                    return None
                dimensions = image.size
                image.verify()
            with Image.open(io.BytesIO(payload)) as image:
                image.load()
            return dimensions
    except Exception:
        return None


def _container_parts(payload, aes_key, marker):
    if (not isinstance(payload, bytes) or len(payload) < 31
            or len(payload) > MAX_IMAGE_BYTES
            or payload[:6] != marker or not isinstance(aes_key, bytes) or len(aes_key) != 16):
        return None
    aes_size = int.from_bytes(payload[6:10], "little")
    xor_size = int.from_bytes(payload[10:14], "little")
    cipher_size = (aes_size // 16 + 1) * 16
    if not aes_size or 15 + cipher_size + xor_size > len(payload):
        return None
    encrypted = payload[15:15 + cipher_size]
    try:
        plain = aes_ecb_decrypt_pkcs7(aes_key, encrypted)
    except ValueError:
        return None
    if len(plain) != aes_size:
        return None
    prefix = plain + payload[15 + len(encrypted):len(payload) - xor_size]
    tail = payload[len(payload) - xor_size:] if xor_size else b""
    return prefix, tail


def _strip_container_footer(payload):
    ending = (b"\xff\xd9" if payload.startswith(b"\xff\xd8\xff") else
              b"IEND\xaeB`\x82" if payload.startswith(b"\x89PNG\r\n\x1a\n") else None)
    if ending is None or payload.endswith(ending):
        return payload
    at = payload.rfind(ending, max(0, len(payload) - len(ending) - MAX_CONTAINER_FOOTER))
    return payload[:at + len(ending)] if at > 0 else payload


def _footer_xor_candidates(tail, prefix):
    """Nearby terminators supply candidates, never proof of an XOR key."""
    ending = (b"\xff\xd9" if prefix.startswith(b"\xff\xd8\xff") else
              b"IEND\xaeB`\x82" if prefix.startswith(b"\x89PNG\r\n\x1a\n") else None)
    if ending is None:
        return []
    candidates = set()
    for footer in range(1, min(MAX_CONTAINER_FOOTER, len(tail) - 2) + 1):
        remaining = len(tail) - footer
        count = min(len(ending), remaining)
        keys = {left ^ right for left, right in zip(
            tail[remaining - count:remaining], ending[-count:])}
        if len(keys) == 1:
            candidates.update(keys)
    return sorted(candidates)


def _xor_tail(prefix, tail, key, cancel):
    table = bytes(value ^ key for value in range(256))
    blocks = [prefix]
    for at in range(0, len(tail), BLOCK_SIZE):
        check_cancel(cancel)
        blocks.append(tail[at:at + BLOCK_SIZE].translate(table))
    return b"".join(blocks)


def _jpeg_eoi_offset(payload, cancel=None):
    """Walk JPEG markers and entropy bytes to find the actual EOI boundary."""
    if not payload.startswith(b"\xff\xd8"):
        return None
    at, scan = 2, False
    while at < len(payload):
        check_cancel(cancel)
        if scan:
            at = payload.find(b"\xff", at)
            if at < 0:
                return None
        elif payload[at] != 0xFF:
            return None
        while at < len(payload) and payload[at] == 0xFF:
            at += 1
        if at >= len(payload):
            return None
        marker = payload[at]
        at += 1
        if marker == 0:
            if not scan:
                return None
            continue
        if marker == 0xD9:
            return at
        if marker == 0xD8:
            return None
        if marker == 0x01 or 0xD0 <= marker <= 0xD7:
            continue
        if at + 2 > len(payload):
            return None
        size = int.from_bytes(payload[at:at + 2], "big")
        if size < 2 or at + size > len(payload):
            return None
        at += size
        scan = marker == 0xDA or scan and marker == 0xDC
    return None


def _gif_trailer_offset(payload, cancel=None):
    """Find the GIF trailer by walking blocks, not compressed byte values."""
    if not payload.startswith((b"GIF87a", b"GIF89a")) or len(payload) < 13:
        return None
    at = 13 + (3 * (2 << (payload[10] & 7)) if payload[10] & 0x80 else 0)
    while at < len(payload):
        check_cancel(cancel)
        marker = payload[at]
        if marker == 0x3B:
            return at + 1
        if marker == 0x21:
            if at + 2 > len(payload):
                return None
            at += 2
        elif marker == 0x2C:
            if at + 10 > len(payload):
                return None
            packed = payload[at + 9]
            at += 10 + (3 * (2 << (packed & 7)) if packed & 0x80 else 0)
            if at >= len(payload):
                return None
            at += 1  # LZW minimum code size precedes the data sub-blocks.
        else:
            return None
        while at < len(payload):
            check_cancel(cancel)
            size = payload[at]
            at += 1
            if size == 0:
                break
            at += size
            if at > len(payload):
                return None
        else:
            return None
    return None


def _unbound_xor_allowed(prefix, tail, cancel=None):
    # JPEG/GIF trailers alone authenticate only a two-byte tail. With a
    # larger encrypted tail, an extra footer can mimic the end marker while
    # leaving damaged image bytes that a tolerant viewer still accepts.
    if prefix.startswith(b"\xff\xd8\xff"):
        return len(tail) == 2 and _jpeg_eoi_offset(prefix, cancel) is None
    if prefix.startswith((b"GIF87a", b"GIF89a")):
        return len(tail) == 2 and _gif_trailer_offset(prefix, cancel) is None
    return prefix.startswith(b"\x89PNG\r\n\x1a\n")


def _png_exact_boundary(payload):
    at = 8
    while at + 12 <= len(payload):
        size = int.from_bytes(payload[at:at + 4], "big")
        end = at + 12 + size
        if end > len(payload):
            return False
        if payload[at + 4:at + 8] == b"IEND":
            return size == 0 and end == len(payload)
        at = end
    return False


def _xor_key_from_plain(payload, plain, aes_key, marker, cancel):
    parts = _container_parts(payload, aes_key, marker)
    if parts is None or not parts[1] or len(plain) != len(parts[0]) + len(parts[1]):
        return None
    prefix, tail = parts
    key = tail[0] ^ plain[len(prefix)]
    return key if _xor_tail(prefix, tail, key, cancel) == plain else None


def _decode_container(payload, aes_key, marker, xor_key=None, *, expected_md5=None, cancel=None):
    check_cancel(cancel)
    parts = _container_parts(payload, aes_key, marker)
    if parts is None:
        return None
    prefix, tail = parts
    if not tail:
        return prefix
    if xor_key is not None and (type(xor_key) is not int or not 0 <= xor_key <= 255):
        return None
    key = xor_key if xor_key is not None else _infer_xor_key(tail, prefix[:16])
    if xor_key is None and not expected_md5 and not _unbound_xor_allowed(prefix, tail, cancel):
        return None
    initial = None
    if key is not None:
        decoded = _xor_tail(prefix, tail, key, cancel)
        if (xor_key is None and not expected_md5 and prefix.startswith(b"\xff\xd8\xff")
                and _jpeg_eoi_offset(decoded, cancel) != len(decoded)):
            return None
        if xor_key is None and not expected_md5 and prefix.startswith(b"\x89PNG\r\n\x1a\n") and not _png_exact_boundary(decoded):
            return None
        if (xor_key is None and not expected_md5 and prefix.startswith((b"GIF87a", b"GIF89a"))
                and _gif_trailer_offset(decoded, cancel) != len(decoded)):
            return None
        initial = decoded
        # A coincidental pair in a footer cannot overrule a full checksum.
        if not expected_md5 or any(hashlib.md5(value).hexdigest() == expected_md5
                                    for value in (decoded, _strip_container_footer(decoded))):
            return decoded
        if xor_key is not None:
            return decoded  # The caller reports the content identity mismatch.
    if not expected_md5:
        return None
    matched = {}
    for candidate in _footer_xor_candidates(tail, prefix[:16]):
        check_cancel(cancel)
        decoded = _xor_tail(prefix, tail, candidate, cancel)
        for value in (decoded, _strip_container_footer(decoded)):
            if hashlib.md5(value).hexdigest() == expected_md5:
                matched[value] = value
    # Several footer keys may produce the same exact, checksum-bound image.
    # Only those image bytes are returned; no ambiguous key is learned.
    if len(matched) == 1:
        return next(iter(matched))
    return None if matched else initial


def _infer_xor_key(tail, prefix):
    ending = (b"\xff\xd9" if prefix.startswith(b"\xff\xd8\xff") else
              b"IEND\xaeB`\x82" if prefix.startswith(b"\x89PNG\r\n\x1a\n") else
              b"\x00;" if prefix.startswith((b"GIF87a", b"GIF89a")) else None)
    if ending is None or len(tail) < 2:
        return None
    count = min(len(ending), len(tail))
    keys = {left ^ right for left, right in zip(tail[-count:], ending[-count:])}
    return keys.pop() if len(keys) == 1 else None


def decode_v1(payload: bytes, *, expected_md5=None, cancel=None):
    """Decode V1; the documented public constant is unchanged."""
    return _decode_container(payload, V1_KEY, b"\x07\x08V1\x08\x07", expected_md5=expected_md5, cancel=cancel)


def decode_v2(payload: bytes, key: bytes, xor_key=None, *, expected_md5=None, cancel=None):
    """Decode V2 using an independently verified in-memory AES-128 key."""
    return _decode_container(payload, key, b"\x07\x08V2\x08\x07", xor_key, expected_md5=expected_md5, cancel=cancel)


def _md5(value):
    return value.lower() if isinstance(value, str) and MD5_PATTERN.fullmatch(value) else None


def _leaf(value):
    if (not isinstance(value, str) or not value or len(value) > 240
            or value in {".", ".."} or value != value.rstrip(" .")
            or re.search(r'[\\/:*?"<>|\x00-\x1f]', value)
            or re.match(r"^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)", value, re.I)):
        return None
    return value


def _quote(value):
    return '"' + value.replace('"', '""') + '"'


def _image_kind(payload):
    if payload.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if payload.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if payload.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if payload.startswith(b"RIFF") and payload[8:12] == b"WEBP":
        return "webp"
    return None


def _decode_image(payload, image_key=None, xor_key=None, *, cancel=None,
                  expected_md5=None, recovery_md5=None, source_callback=None, bundle_dir=None):
    if payload.startswith(b"\x07\x08V2"):
        if not isinstance(image_key, bytes) or len(image_key) != 16:
            return None, "尚未取得新版图片的解密密钥。请保持当前账号的微信运行，打开该图片后再导出。", "image_key_unavailable"
        source = payload
        payload = decode_v2(payload, image_key, xor_key, expected_md5=expected_md5 or recovery_md5, cancel=cancel)
        if payload is None:
            parts = _container_parts(source, image_key, b"\x07\x08V2\x08\x07")
            if parts is not None and parts[1] and xor_key is None and (
                    _infer_xor_key(parts[1], parts[0][:16]) is None or not _unbound_xor_allowed(*parts, cancel=cancel)):
                return None, "图片的 AES 密钥已验证，但尚未取得可验证的尾段信息。已保留加密原件，可在微信中打开此图片后重试。", "image_xor_key_unavailable"
            return None, "新版加密图片未通过解密校验，已保留原始消息。", "image_decode_failed"
    elif payload.startswith(b"\x07\x08V1"):
        payload = decode_v1(payload, expected_md5=expected_md5 or recovery_md5, cancel=cancel)
        if payload is None:
            return None, "微信旧版加密图片未通过解密校验", "image_decode_failed"
    elif not _image_kind(payload) and len(payload) >= 2:
        for magic in (b"\xff\xd8", b"\x89P", b"GI", b"RI"):
            key = payload[0] ^ magic[0]
            if payload[1] ^ key != magic[1]:
                continue
            candidate = bytes(value ^ key for value in payload)
            if _image_kind(candidate):
                payload = candidate
                break
    if expected_md5 and hashlib.md5(payload).hexdigest() != expected_md5:
        trimmed = _strip_container_footer(payload)
        if trimmed != payload and hashlib.md5(trimmed).hexdigest() == expected_md5:
            payload = trimmed
        else:
            return None, "图片与消息的完整校验值不符。", "media_identity_mismatch"
    if callable(source_callback):
        source_callback(payload)
    if payload.startswith(b"wxgf"):
        from chat_image_conversion import convert_wxgf, ImageConversionError
        try:
            payload = convert_wxgf(payload, cancel=cancel, bundle_dir=bundle_dir)
        except ImageConversionError as error:
            return None, str(error), error.code
    kind = _image_kind(payload)
    dimensions = _parse_asset_image(payload) if kind else None
    if dimensions is None:
        return None, "本机缓存图片未通过完整性校验", "image_invalid"
    return (payload, kind, dimensions), None, None


class ChatMediaResolver:
    """Resolve one message against local cached resources at export time."""

    def __init__(self, account_root, database_provider, *, progress=None,
                 bundle_dir=None, image_key_provider=None, index_dir=None):
        self.account_root = Path(account_root).absolute()
        self.database_provider = database_provider
        self.progress = progress
        self.bundle_dir = bundle_dir
        self.image_key_provider = image_key_provider
        self._file_index = MediaFileCatalog(index_dir)
        self._resource_references = {}
        self._image_xor_keys = {}
        self._sticker_cache_bases = None
        self._sticker_files = {}
        self._voice_paths = None
        self._created_paths = None
        self._created_directories = None

    def clear_keys(self):
        self._image_xor_keys.clear()

    def close(self):
        self.clear_keys()
        self._file_index.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def refresh_sources(self):
        """Explicit preview retry observes media normally loaded by WeChat."""
        self._file_index.clear()
        self._resource_references.clear()
        self._sticker_cache_bases = None
        self._sticker_files.clear()
        self._voice_paths = None

    def _detail(self, detail):
        if callable(self.progress):
            self.progress({"phase": "exporting", "stage": "chat-media", "detail": detail,
                           "unit": "items", "completed": 0, "total": None})

    def _source_info(self, path, *, directory=False):
        path = Path(path).absolute()
        if (self.account_root.resolve() != self.account_root
                or not path.is_relative_to(self.account_root)):
            raise SourceUnavailable("本地媒体来源位置无效。", "unsafe_media_source")
        try:
            for parent in [self.account_root, *reversed(path.parents)]:
                if parent != path and parent.is_relative_to(self.account_root):
                    _regular(parent, directory=True)
            return _regular(path, directory=directory, allow_hardlinks=True)
        except FileNotFoundError:
            raise
        except (OSError, MediaError):
            raise SourceUnavailable("本地媒体来源无法安全读取。", "unsafe_media_source") from None

    @contextmanager
    def _connect(self, relative, cancel):
        check_cancel(cancel)
        path = self.account_root / relative
        try:
            self._source_info(path)
        except FileNotFoundError:
            yield None
            return
        connection = None
        try:
            snapshot = self.database_provider(path, cancel)
            if not isinstance(snapshot, (Path, str)):
                raise SourceUnavailable("媒体数据库快照无效。", "media_database_unavailable")
            snapshot = Path(snapshot).absolute()
            _regular(snapshot)
            connection = chat_export._connect(snapshot)
            if cancel is not None:
                connection.set_progress_handler(lambda: int(cancel.is_set()), 1000)
            yield connection
        except SnapshotCancelled:
            raise
        except SourceUnavailable:
            raise
        except (OSError, RuntimeError, ValueError, sqlite3.Error):
            check_cancel(cancel)
            raise SourceUnavailable("媒体数据库暂时无法读取，原始消息仍保留。",
                                    "media_database_unavailable") from None
        finally:
            if connection is not None:
                connection.close()

    def _directory(self, product, category):
        # resource_path also checks each existing parent for external references.
        directory = resource_path(product, f"resources/{category}/{'0' * 64}.bin").parent
        for path in (directory.parent, directory):
            if not path.exists():
                path.mkdir()
                if self._created_directories is not None:
                    self._created_directories.append(path)
            _regular(path, directory=True)
        return directory

    def _commit(self, temporary, product, category, length, digest, suffix, cancel):
        relative = f"resources/{category}/{digest}.{suffix}"
        path = resource_path(product, relative)
        try:
            temporary.rename(path)
        except FileExistsError:
            info = _regular(path)
            if info.st_size != length or self._hash(path, cancel) != digest:
                raise MediaError("已有资源内容发生变化，已保留现场。") from None
        else:
            if self._created_paths is not None:
                self._created_paths.append((path, length, digest))
            _regular(path)
        check_cancel(cancel)
        return {"relative": relative, "length": length, "sha256": digest}

    @staticmethod
    def _hash(path, cancel=None):
        value = hashlib.sha256()
        with path.open("rb") as stream:
            while block := stream.read(BLOCK_SIZE):
                check_cancel(cancel)
                value.update(block)
        return value.hexdigest()

    def _write(self, product, category, payload, suffix, cancel):
        directory = self._directory(product, category)
        temporary = None
        try:
            digest = hashlib.sha256()
            with tempfile.NamedTemporaryFile(mode="wb", prefix=TEMP_PREFIX, suffix=".tmp",
                                             dir=directory, delete=False) as stream:
                temporary = Path(stream.name)
                for offset in range(0, len(payload), BLOCK_SIZE):
                    check_cancel(cancel)
                    block = memoryview(payload)[offset:offset + BLOCK_SIZE]
                    digest.update(block)
                    stream.write(block)
                stream.flush()
                os.fsync(stream.fileno())
            return self._commit(temporary, product, category, len(payload), digest.hexdigest(), suffix, cancel)
        finally:
            if temporary is not None:
                _clean_temp(temporary)

    def _copy(self, product, category, source, suffix, expected_md5, cancel):
        before = self._source_info(source)
        if before.st_size > MAX_STREAM_BYTES:
            raise SourceUnavailable("本地媒体文件超过当前处理大小上限。", "media_size_limit")
        try:
            input_stream = source.open("rb")
        except OSError:
            raise SourceUnavailable("本地媒体文件读取失败。", "media_read_failed") from None
        temporary = None
        try:
            with input_stream:
                directory = self._directory(product, category)
                digest, md5, length = hashlib.sha256(), hashlib.md5(), 0
                with tempfile.NamedTemporaryFile(mode="wb", prefix=TEMP_PREFIX, suffix=".tmp",
                                                 dir=directory, delete=False) as output:
                    temporary = Path(output.name)
                    while True:
                        check_cancel(cancel)
                        try:
                            block = input_stream.read(BLOCK_SIZE)
                        except OSError:
                            raise SourceUnavailable("本地媒体文件读取失败。", "media_read_failed") from None
                        if not block:
                            break
                        length += len(block)
                        if length > MAX_STREAM_BYTES:
                            raise SourceUnavailable("本地媒体文件超过当前处理大小上限。", "media_size_limit")
                        digest.update(block)
                        md5.update(block)
                        output.write(block)
                    output.flush()
                    os.fsync(output.fileno())
            after = self._source_info(source)
            if (length != before.st_size or before.st_size != after.st_size
                    or before.st_mtime_ns != after.st_mtime_ns or before.st_ino != after.st_ino):
                raise SourceUnavailable("本地媒体在读取时发生变化，请稍后重试。", "media_source_changed")
            if expected_md5 and md5.hexdigest() != expected_md5:
                raise SourceUnavailable("媒体文件与消息的完整校验值不符。", "media_identity_mismatch")
            return self._commit(temporary, product, category, length, digest.hexdigest(), suffix, cancel)
        finally:
            if temporary is not None:
                _clean_temp(temporary)

    def _rollback(self):
        # Only files created by this resolve call are eligible; deduplicated
        # resources from earlier messages are never removed.
        for path, length, digest in reversed(self._created_paths):
            try:
                if _regular(path).st_size == length and self._hash(path) == digest:
                    path.unlink()
            except (OSError, MediaError):
                pass

    def _empty_directories(self):
        for path in reversed(self._created_directories):
            try:
                _regular(path, directory=True)
                path.rmdir()
            except (OSError, MediaError):
                pass

    def resolve(self, record, product_directory, cancel=None):
        check_cancel(cancel)
        if not isinstance(record, dict):
            raise MediaError("聊天记录无效，无法恢复媒体。")
        product = Path(product_directory)
        try:
            if not product.is_dir() or product.resolve() != product.absolute():
                raise MediaError("导出位置无效。")
        except OSError:
            raise MediaError("导出位置无效。") from None
        fields = record.get("content_fields") if isinstance(record.get("content_fields"), dict) else {}
        base_type = record.get("base_type")
        kind = KIND_BY_BASE_TYPE.get(base_type)
        if kind is None and base_type == 49:
            kind = "file" if fields.get("kind") == "file" else None
        forward = base_type == 49 and fields.get("kind") == "forward"
        if kind is None and not forward:
            return []
        self._detail("正在恢复聊天媒体")
        previous_created, previous_directories = self._created_paths, self._created_directories
        self._created_paths, self._created_directories = [], []
        try:
            if forward:
                assets = []
                for item_path, item_kind, association in chat_forward_media.iter_forward_media(record, cancel):
                    check_cancel(cancel)
                    created_start = len(self._created_paths)
                    try:
                        asset = (self._voice(association, product, cancel) if item_kind == "voice"
                                 else self._local(item_kind, association, product, cancel))
                    except SourceUnavailable as error:
                        # A failed item may have staged an original resource.
                        # Roll back only that item; earlier card assets survive.
                        earlier = self._created_paths[:created_start]
                        self._created_paths = self._created_paths[created_start:]
                        self._rollback()
                        self._created_paths = earlier
                        asset = _asset(item_kind, "error", source_type="local_cache",
                                       reason=str(error), error_code=error.code)
                    asset["forward_item_path"] = item_path
                    assets.append(asset)
                check_cancel(cancel)
                return assets
            if kind == "voice":
                asset = self._voice(record, product, cancel)
            else:
                asset = self._local(kind, record, product, cancel)
            check_cancel(cancel)
            return [asset]
        except SourceUnavailable as error:
            self._rollback()
            return [_asset(kind, "error", source_type="local_cache",
                           reason=str(error), error_code=error.code)]
        except BaseException:
            self._rollback()
            raise
        finally:
            self._empty_directories()
            self._created_paths, self._created_directories = previous_created, previous_directories

    def _scan_media_files(self, base, cancel, depth=0):
        """Stream directory entries, including very large single directories."""
        check_cancel(cancel)
        if depth > MAX_MEDIA_SCAN_DEPTH:
            raise SourceUnavailable("本机媒体目录层级超出处理上限。", "media_lookup_limit")
        try:
            with os.scandir(base) as entries:
                for entry in entries:
                    check_cancel(cancel)
                    path = Path(entry.path)
                    if entry.is_dir(follow_symlinks=False):
                        try:
                            self._source_info(path, directory=True)
                        except (FileNotFoundError, SourceUnavailable):
                            continue
                        yield from self._scan_media_files(path, cancel, depth + 1)
                    elif entry.is_symlink() and entry.is_dir():
                        continue
                    elif _leaf(entry.name):
                        yield entry.name, path.relative_to(self.account_root).as_posix()
        except FileNotFoundError:
            # WeChat can remove a cache directory during a scan. Every actual
            # candidate is still checked again immediately before it is read.
            return

    def _media_file_index(self, kind, cancel=None, *, conversation_username=None):
        tree = {"image": "msg/attach", "sticker": "msg/attach",
                "video": "msg/video", "file": "msg/file"}[kind]
        if kind in ("image", "sticker") and isinstance(conversation_username, str) and conversation_username:
            tree += "/" + hashlib.md5(conversation_username.encode("utf-8")).hexdigest()
        base = self.account_root / tree

        def scan():
            try:
                self._source_info(base, directory=True)
            except FileNotFoundError:
                return
            self._detail("正在建立本机媒体文件索引")
            yield from self._scan_media_files(base, cancel)

        try:
            self._file_index.ensure(tree, scan, cancel)
        except MediaCatalogError as error:
            raise SourceUnavailable("本机媒体文件索引无法完整建立，请重试。", error.code) from None
        except OSError:
            check_cancel(cancel)
            raise SourceUnavailable("本机媒体目录暂时无法读取。") from None
        return tree

    def _find_media_paths(self, kind, file_names, cancel=None, *, conversation_username=None):
        tree = self._media_file_index(kind, cancel, conversation_username=conversation_username)
        valid = []
        try:
            for file_name in dict.fromkeys(name.casefold() for name in file_names):
                with closing(self._file_index.iter_paths(tree, file_name, cancel)) as paths:
                    for relative in paths:
                        path = self.account_root / relative
                        try:
                            self._source_info(path)
                        except FileNotFoundError:
                            continue
                        valid.append(path)
                        if len(valid) > MAX_CANDIDATES:
                            raise SourceUnavailable("本地媒体存在过多同名文件，无法确认消息对应资源。", "media_ambiguous")
        except MediaCatalogError as error:
            raise SourceUnavailable("本机媒体文件索引暂时无法读取。", error.code) from None
        return valid

    @staticmethod
    def _storage_names(kind, storage_id, variant="full"):
        if kind in ("image", "sticker"):
            stem = storage_id + ({"hd": "_h", "thumbnail": "_t"}.get(variant, ""))
            return [stem + "." + extension for extension in ("dat", "jpg", "jpeg", "png", "gif", "webp")]
        return [storage_id + "." + extension for extension in ("mp4", "webm", "dat")] + [storage_id]

    def _hardlink_candidates(self, kind, file_name, md5, cancel, *, storage_id=None,
                             variant="full", conversation_username=None):
        table_names = HARDLINK_TABLE.get("image" if kind == "sticker" else kind, ())
        candidates = []
        with self._connect(Path("db_storage/hardlink/hardlink.db"), cancel) as connection:
            if connection is None:
                return candidates
            tables = {row[0].casefold(): row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            if not any(table in tables for table in table_names) or "dir2id" not in tables:
                raise SourceUnavailable("媒体索引格式暂不受支持，原始消息仍保留。", "media_schema_unsupported")
            directories = _normalized_columns(row[1] for row in connection.execute("PRAGMA table_info(dir2id)"))
            if "username" not in directories:
                raise SourceUnavailable("媒体索引目录格式暂不受支持。", "media_schema_unsupported")
            schema_failure = None
            for table_name in table_names:
                if table_name not in tables:
                    continue
                table = tables[table_name]
                columns = _normalized_columns(row[1] for row in connection.execute(f"PRAGMA table_info({_quote(table)})"))
                if (not {"filename", "md5", "dir1"} <= columns.keys()
                        or kind in ("image", "sticker") and "dir2" not in columns):
                    schema_failure = SourceUnavailable("媒体索引字段暂不受支持。", "media_schema_unsupported")
                    continue
                directory_name = _quote(directories["username"])
                join = (f" LEFT JOIN dir2id d1 ON d1.rowid=f.{_quote(columns['dir1'])}"
                        + (f" LEFT JOIN dir2id d2 ON d2.rowid=f.{_quote(columns['dir2'])}" if "dir2" in columns else ""))
                second = "d2." + directory_name if "dir2" in columns else "NULL"
                conditions, values = [], []
                if storage_id:
                    names = self._storage_names(kind, storage_id, variant)
                    conditions.append(f"f.{_quote(columns['filename'])} COLLATE NOCASE IN ({','.join('?' for _ in names)})")
                    values.extend(names)
                else:
                    if md5:
                        conditions.append(f"f.{_quote(columns['md5'])}=? COLLATE NOCASE")
                        values.append(md5)
                    if file_name:
                        conditions.append(f"f.{_quote(columns['filename'])}=? COLLATE NOCASE")
                        values.append(file_name)
                if not conditions:
                    continue
                condition = "(" + " OR ".join(conditions) + ")"
                if kind in ("image", "sticker") and conversation_username:
                    condition += f" AND d1.{directory_name}=? COLLATE NOCASE"
                    values.append(hashlib.md5(conversation_username.encode("utf-8")).hexdigest())
                rows = connection.execute(
                    f"SELECT f.{_quote(columns['filename'])},f.{_quote(columns['md5'])},"
                    f"d1.{directory_name},{second} FROM {_quote(table)} f{join}"
                    f" WHERE {condition} LIMIT ?", (*values, MAX_CANDIDATES + 1)).fetchall()
                if len(rows) > MAX_CANDIDATES:
                    raise SourceUnavailable("媒体索引存在过多匹配文件，无法确认消息对应资源。", "media_ambiguous")
                for name, row_md5, first, second in rows:
                    check_cancel(cancel)
                    name, first, second = _leaf(name), _leaf(first), _leaf(second)
                    if not name or not first or kind in ("image", "sticker") and not second:
                        continue
                    if kind in ("image", "sticker"):
                        path = self.account_root / "msg/attach" / first / second / "Img" / name
                    else:
                        path = self.account_root / ("msg/video" if kind == "video" else "msg/file") / first / name
                    try:
                        self._source_info(path)
                    except FileNotFoundError:
                        continue
                    # The packed hash names a stored resource. hardlink.md5,
                    # independently, checks the decoded content of that file.
                    candidates.append((path, _md5(row_md5) if storage_id else md5 or _md5(row_md5)))
            if not candidates and schema_failure is not None:
                raise schema_failure
        return candidates

    def _candidates(self, kind, name, md5, cancel, *, storage_id=None,
                    variant="full", conversation_username=None):
        failure = None
        try:
            found = self._hardlink_candidates(kind, name, md5, cancel, storage_id=storage_id,
                                               variant=variant, conversation_username=conversation_username)
        except SourceUnavailable as error:
            if error.code in ("media_ambiguous", "unsafe_media_source"):
                raise
            found, failure = [], error
        if storage_id:
            if not found:
                found += [(path, None) for path in self._find_media_paths(
                    kind, self._storage_names(kind, storage_id, variant), cancel,
                    conversation_username=conversation_username)]
        elif name or md5 and not found:
            names = [name] if name else []
            if md5:
                extensions = {"image": ("dat", "jpg", "jpeg", "png", "gif", "webp", ""),
                              "sticker": ("dat", "gif", "webp", "png", ""),
                              "video": ("mp4", "webm", "dat", ""), "file": ("dat",)}[kind]
                names += [md5 + ("." + extension if extension else "") for extension in extensions]
            # Never select the first same-name file: all candidates are verified.
            found += [(path, md5) for path in self._find_media_paths(kind, names, cancel,
                        conversation_username=conversation_username)]
        unique = {}
        for path, expected in found:
            prior = unique.get(path)
            if prior and expected and prior != expected:
                raise SourceUnavailable("媒体索引的文件身份互相冲突。", "media_ambiguous")
            unique[path] = prior or expected
        if len(unique) > MAX_CANDIDATES:
            raise SourceUnavailable("本地媒体存在过多匹配文件。", "media_ambiguous")
        if not unique and failure is not None:
            raise failure
        return list(unique.items())

    def _voice_database_paths(self, cancel=None):
        if self._voice_paths is not None:
            return self._voice_paths
        base = self.account_root / "db_storage/message"
        paths = []
        if base.exists():
            self._source_info(base, directory=True)
            for path in sorted(base.glob("*.db")):
                check_cancel(cancel)
                if not re.fullmatch(r"media(?:_[0-9]+)?\.db", path.name, re.I):
                    continue
                try:
                    self._source_info(path)
                except FileNotFoundError:
                    continue
                paths.append(path.relative_to(self.account_root))
        self._voice_paths = paths
        return paths

    @staticmethod
    def _reference_xml(kind, record):
        fields = record.get("content_fields") if isinstance(record.get("content_fields"), dict) else {}
        content = record.get("content") or ""
        prefix = fields.get("group_sender_protocol_prefix")
        if isinstance(prefix, str):
            for separator in (":\r\n", ":\n"):
                if content.startswith(prefix + separator):
                    content = content[len(prefix + separator):]
                    break
        # Protocol XML is small; the untouched source text remains in JSON.
        root = None
        if isinstance(content, str) and len(content) <= chat_content.MAX_XML_CHARS:
            try:
                content, _, _ = chat_content._source_suffix(content)
                base_type = {"image": 3, "sticker": 47, "video": 43, "file": 49}[kind]
                if chat_content._head_root(content) in chat_content._ROOTS[base_type]:
                    root = chat_content._xml(content.strip())
            except (ET.ParseError, ValueError):
                pass
        tag = {"image": "img", "sticker": "emoji", "video": "videomsg", "file": "appattach"}[kind]
        node = next((item for item in root.iter() if item.tag.rsplit("}", 1)[-1] == tag), None) if root is not None else None
        return root, node

    @staticmethod
    def _references(kind, record):
        fields = record.get("content_fields") if isinstance(record.get("content_fields"), dict) else {}
        root, node = ChatMediaResolver._reference_xml(kind, record)
        name = fields.get("file_name") or _attribute_value(node, "filename", "file_name")
        md5 = fields.get("md5") or _attribute_value(node, "md5", "filemd5", "newmd5")
        if node is not None and kind == "file":
            filename = node.find("filename")
            checksum = node.find("filemd5")
            name = name or (filename.text if filename is not None else None)
            md5 = md5 or (checksum.text if checksum is not None else None)
            if not md5 and root is not None:
                appmsg = chat_content._find(root, "appmsg")
                checksum = appmsg.find("md5") if appmsg is not None else None
                md5 = checksum.text if checksum is not None else None
        return (_leaf(name), _md5(md5),
                _leaf(_attribute_value(node, "thumbfilename", "thumb_file_name")),
                _md5(_attribute_value(node, "thumbmd5", "thumb_md5")))

    def _image_source_bytes(self, path, cancel):
        try:
            before = self._source_info(path)
            if before.st_size > MAX_IMAGE_BYTES:
                return None, ("unsupported", "本机图片超过当前处理大小上限。", "media_size_limit")
            blocks, length = [], 0
            with path.open("rb") as stream:
                while block := stream.read(BLOCK_SIZE):
                    check_cancel(cancel)
                    length += len(block)
                    if length > MAX_IMAGE_BYTES:
                        return None, ("unsupported", "本机图片超过当前处理大小上限。", "media_size_limit")
                    blocks.append(block)
            after = self._source_info(path)
            if (length != before.st_size or before.st_size != after.st_size
                    or before.st_mtime_ns != after.st_mtime_ns or before.st_ino != after.st_ino):
                return None, ("error", "本地图片在读取时发生变化。", "media_source_changed")
        except (OSError, SourceUnavailable):
            return None, ("error", "本地图片文件无法读取。", "media_read_failed")
        return b"".join(blocks), None

    def _read_image(self, path, expected, cancel, *, recovery_md5=None):
        encrypted, error = self._image_source_bytes(path, cancel)
        if error is not None:
            return None, error
        image_key = None
        if encrypted.startswith(b"\x07\x08V2") and self.image_key_provider is not None:
            try:
                image_key = self.image_key_provider(encrypted, cancel=cancel)
                check_cancel(cancel)
            except SnapshotCancelled:
                raise
            except (OSError, RuntimeError, ValueError):
                check_cancel(cancel)
                code = getattr(self.image_key_provider, "last_error_code", None) or "image_key_process_unreadable"
                reason = getattr(self.image_key_provider, "last_error_reason", None) or "当前微信进程无法读取图片密钥信息。请保持当前账号的微信运行后重试。"
                return None, ("unsupported", reason, code)
        cache_key = image_key if encrypted.startswith(b"\x07\x08V2") else V1_KEY
        xor_key = getattr(self.image_key_provider, "last_xor_key", None) if image_key is not None else None
        if type(xor_key) is not int or not 0 <= xor_key <= 255:
            xor_key = self._image_xor_keys.get(cache_key)
        if xor_key is None and image_key is not None:
            xor_key = self._sibling_xor_key(path, image_key, cancel)
        originals = []
        decoded, reason, code = _decode_image(encrypted, image_key, xor_key, cancel=cancel,
            expected_md5=expected, recovery_md5=recovery_md5,
            source_callback=lambda value: originals.append(value) if value.startswith(b"wxgf") else None,
            bundle_dir=self.bundle_dir)
        check_cancel(cancel)
        if decoded is None:
            if code == "image_key_unavailable" and self.image_key_provider is not None:
                code = getattr(self.image_key_provider, "last_error_code", None) or code
                reason = getattr(self.image_key_provider, "last_error_reason", None) or reason
            return None, ("error" if code == "media_identity_mismatch" else "unsupported", reason, code)
        payload, image_kind, dimensions = decoded
        if xor_key is not None:
            self._image_xor_keys[cache_key] = xor_key
        elif encrypted.startswith((b"\x07\x08V1", b"\x07\x08V2")):
            inferred = _xor_key_from_plain(encrypted, originals[0] if originals else payload,
                                          cache_key, encrypted[:6], cancel)
            if inferred is not None:
                self._image_xor_keys[cache_key] = inferred
        return (payload, image_kind, dimensions, originals[0] if originals else None), None

    def _sibling_xor_key(self, path, aes_key, cancel):
        """Learn XOR only from this resource's fully verified thumbnail."""
        stem = re.sub(r"_[th]$", "", path.stem)
        if not _md5(stem):
            return None
        for suffix in ("_t.dat", "_h.dat"):
            sibling = path.with_name(stem + suffix)
            if sibling == path:
                continue
            check_cancel(cancel)
            try:
                before = self._source_info(sibling)
                if not 31 <= before.st_size <= 4 * 1024 * 1024:
                    continue
                with sibling.open("rb") as stream:
                    payload = stream.read(4 * 1024 * 1024 + 1)
                after = self._source_info(sibling)
                if (before.st_size != len(payload) or before.st_size != after.st_size
                        or before.st_mtime_ns != after.st_mtime_ns or before.st_ino != after.st_ino):
                    continue
            except (FileNotFoundError, OSError):
                continue
            expected = None
            try:
                indexed = self._hardlink_candidates("image", None, None, cancel, storage_id=stem,
                    variant="thumbnail" if suffix == "_t.dat" else "hd")
                checksums = {checksum for candidate, checksum in indexed if candidate == sibling and checksum}
                if len(checksums) > 1:
                    raise SourceUnavailable("同资源缩略图的内容校验值冲突。", "media_ambiguous")
                expected = next(iter(checksums)) if checksums else None
            except SourceUnavailable as error:
                if error.code in ("media_ambiguous", "unsafe_media_source"):
                    raise
            if payload.startswith(b"\x07\x08V1"):
                plain = decode_v1(payload, expected_md5=expected, cancel=cancel)
            elif payload.startswith(b"\x07\x08V2"):
                plain = decode_v2(payload, aes_key, expected_md5=expected, cancel=cancel)
            else:
                continue
            if (plain is not None and _parse_asset_image(plain) is not None
                    and (not expected or hashlib.md5(plain).hexdigest() == expected)):
                key = _xor_key_from_plain(payload, plain, aes_key if payload.startswith(b"\x07\x08V2") else V1_KEY,
                                          payload[:6], cancel)
                if key is not None:
                    return key
        return None

    def _preserve_image_source(self, path, kind, product, cancel):
        try:
            if self._source_info(path).st_size > MAX_IMAGE_BYTES:
                return {}
            with path.open("rb") as stream:
                header = stream.read(6)
            if not header.startswith((b"\x07\x08V1", b"\x07\x08V2", b"wxgf")):
                return {}
            saved = self._copy(product, RESOURCE_CATEGORY[kind], path,
                                "wxgf" if header.startswith(b"wxgf") else "dat", None, cancel)
            return {"original_path": saved["relative"], "original_byte_length": saved["length"],
                    "original_sha256": saved["sha256"]}
        except (OSError, SourceUnavailable):
            return {}

    def _sticker_bases(self, cancel):
        if self._sticker_cache_bases is not None:
            return self._sticker_cache_bases
        bases = [(self.account_root / "business/emoticon" / name, name == "Thumb")
                 for name in ("Persist", "Temp", "Thumb")]
        cache = self.account_root / "cache"
        try:
            self._source_info(cache, directory=True)
            entries = 0
            with os.scandir(cache) as folders:
                for folder in folders:
                    check_cancel(cancel)
                    entries += 1
                    if entries > MAX_STICKER_CACHE_ENTRIES:
                        raise SourceUnavailable("表情缓存目录条目超过查找上限。", "media_lookup_limit")
                    if re.fullmatch(r"\d{4}-(?:0[1-9]|1[0-2])", folder.name) and folder.is_dir(follow_symlinks=False):
                        base = Path(folder.path) / "Emoticon"
                        bases.append((base, False))
        except FileNotFoundError:
            pass
        except OSError:
            raise SourceUnavailable("本地表情缓存目录无法读取，请检查访问权限后重试。", "media_read_failed") from None
        safe = []
        for base, thumbnail in bases:
            check_cancel(cancel)
            try:
                self._source_info(base, directory=True)
            except FileNotFoundError:
                continue
            safe.append((base, thumbnail))
        self._sticker_cache_bases = safe
        return safe

    def _sticker_candidates(self, hashes, cancel):
        found = {}
        bases = self._sticker_bases(cancel)
        for digest in hashes:
            if digest not in self._sticker_files:
                matched = []
                for base, thumbnail in bases:
                    for folder in (base / digest[:2], base):
                        try:
                            self._source_info(folder, directory=True)
                        except FileNotFoundError:
                            continue
                        for suffix in ("", ".gif", ".png", ".webp", ".dat"):
                            check_cancel(cancel)
                            path = folder / (digest + suffix)
                            try:
                                self._source_info(path)
                            except FileNotFoundError:
                                continue
                            matched.append((path, thumbnail))
                            if len(matched) > MAX_CANDIDATES:
                                raise SourceUnavailable("本地表情存在过多匹配缓存。", "media_ambiguous")
                if len(self._sticker_files) >= 2048:
                    self._sticker_files.clear()
                self._sticker_files[digest] = matched
            for path, thumbnail in self._sticker_files[digest]:
                found[path] = thumbnail
                if len(found) > MAX_CANDIDATES:
                    raise SourceUnavailable("本地表情存在过多匹配缓存。", "media_ambiguous")
        return list(found.items())

    def _read_sticker(self, path, hashes, keys, cancel):
        raw, error = self._image_source_bytes(path, cancel)
        if error is not None:
            return None, error
        def plain_candidates(candidate_keys):
            if not raw or len(raw) % 16:
                return
            for key in dict.fromkeys(candidate_keys):
                for iv in dict.fromkeys((key[:16], bytes(16))):
                    check_cancel(cancel)
                    try:
                        yield aes_cbc_decrypt_pkcs7(key, iv, raw)
                    except ValueError:
                        continue
        def checked(candidate):
            checksum = hashlib.md5(candidate).hexdigest()
            if checksum not in hashes:
                return None, None
            original = []
            decoded, reason, code = _decode_image(candidate, cancel=cancel, expected_md5=checksum,
                source_callback=lambda value: original.append(value) if value.startswith(b"wxgf") else None,
                bundle_dir=self.bundle_dir)
            check_cancel(cancel)
            if decoded is not None:
                return (*decoded, original[0] if original else None, checksum), None
            return None, ("unsupported", reason, code)

        decoded, failure = checked(raw)
        if decoded is not None:
            return decoded, None
        for candidate in plain_candidates(keys):
            decoded, error = checked(candidate)
            if decoded is not None:
                return decoded, None
            failure = error or failure
        # Try account hints after the direct copy and message key, so plain
        # and already recoverable stickers require no metadata lookup.
        key_reader = getattr(self.image_key_provider, "sticker_key", None)
        if raw and len(raw) % 16 == 0 and not _image_kind(raw) and not raw.startswith(b"wxgf") and callable(key_reader):
            try:
                account_key = key_reader(raw, hashes, cancel=cancel)
                check_cancel(cancel)
            except SnapshotCancelled:
                raise
            except (OSError, RuntimeError, ValueError):
                check_cancel(cancel)
                account_key = None
            if isinstance(account_key, bytes) and len(account_key) == 16:
                for candidate in plain_candidates((account_key,)):
                    decoded, error = checked(candidate)
                    if decoded is not None:
                        return decoded, None
                    failure = error or failure
        if failure is not None:
            return None, failure
        if _image_kind(raw) or raw.startswith(b"wxgf"):
            return None, ("error", "表情缓存与消息中的内容校验值不符。", "media_identity_mismatch")
        if raw and len(raw) % 16 == 0:
            return None, ("unsupported", "已找到表情缓存，但尚未取得能通过完整内容校验的表情密钥。消息密钥与本地账号缓存密钥可能不同。", "sticker_key_unavailable")
        return None, ("unsupported", "已找到表情缓存，但当前文件未通过解密或格式校验。", "sticker_decode_failed")

    def _sticker(self, record, product, cancel):
        name, md5, thumb_name, thumb_md5 = self._references("sticker", record)
        _, node = self._reference_xml("sticker", record)
        hashes = list(dict.fromkeys(digest for digest in (md5,
            _md5(_attribute_value(node, "externmd5")), _md5(_attribute_value(node, "androidmd5"))) if digest))
        if not hashes:
            if not name:
                return _asset("sticker", "missing", source_type="local_cache", error_code="media_reference_missing",
                              reason="记录中缺少可确认的本地表情关联信息，已保留原始消息。")
            return self._image("sticker", name, md5, product, cancel,
                               conversation_username=record.get("conversation_username"))
        raw_key = _attribute_value(node, "aeskey")
        keys = (bytes.fromhex(raw_key),) if isinstance(raw_key, str) and re.fullmatch(r"(?:[a-fA-F0-9]{32}|[a-fA-F0-9]{64})", raw_key) else ()
        candidates = self._sticker_candidates(hashes, cancel)
        selected, selected_rank, seen, failure = None, None, {}, None
        for path, thumbnail in candidates:
            decoded, error = self._read_sticker(path, hashes, keys, cancel)
            if error is not None:
                if failure is None or error[0] == "error":
                    failure = error
                continue
            payload, image_kind, dimensions, original, checksum = decoded
            digest = hashlib.sha256(original or payload).hexdigest()
            if checksum in seen and seen[checksum] != digest:
                return _asset("sticker", "error", source_type="local_cache", error_code="media_ambiguous",
                              reason="同一表情校验值对应不同缓存内容，无法确认资源。")
            seen[checksum] = digest
            rank = (thumbnail, checksum != md5)
            if selected is None or rank < selected_rank:
                selected, selected_rank = decoded, rank
        if selected is not None:
            payload, image_kind, (width, height), original, checksum = selected
            mime, suffix = IMAGE_FORMATS[image_kind]
            written = self._write(product, "stickers", payload, suffix, cancel)
            source = {}
            if original is not None:
                saved = self._write(product, "stickers", original, "wxgf", cancel)
                source = {"original_path": saved["relative"], "original_byte_length": saved["length"],
                          "original_sha256": saved["sha256"]}
            return _asset("sticker", "available", path=written["relative"], mime_type=mime,
                byte_length=written["length"], sha256=written["sha256"], source_type="local_cache",
                quality="thumbnail" if selected_rank[0] else "full_image" if checksum == md5 else "local_cache",
                full_image_status="missing" if selected_rank[0] else "available" if checksum == md5 else "unknown",
                reason="仅恢复本机表情缩略图。" if selected_rank[0] else None, width=width, height=height, **source)
        # Older builds may retain a message-bound copy under msg/attach.
        alternative = self._image("sticker", name, md5, product, cancel,
                                  conversation_username=record.get("conversation_username"))
        if alternative["status"] != "available" and (thumb_name or thumb_md5):
            thumb = self._image("sticker", thumb_name, thumb_md5, product, cancel, thumbnail=True,
                                conversation_username=record.get("conversation_username"))
            if thumb["status"] == "available":
                thumb["full_image_status"] = alternative["status"]
                alternative = self._retain_original(thumb, alternative)
        if alternative["status"] == "available" or failure is None:
            return alternative
        status, reason, code = failure
        source = {}
        if len(candidates) == 1 and code in ("sticker_key_unavailable", "sticker_decode_failed"):
            path = candidates[0][0]
            saved = self._copy(product, "stickers", path, "bin", None, cancel)
            source = {"original_path": saved["relative"], "original_byte_length": saved["length"],
                      "original_sha256": saved["sha256"]}
        return _asset("sticker", status, source_type="local_cache", reason=reason, error_code=code, **source)

    def _image(self, kind, name, md5, product, cancel, *, thumbnail=False,
               storage_id=None, variant="full", conversation_username=None):
        candidates = self._candidates(kind, name, md5, cancel, storage_id=storage_id,
                      variant=variant, conversation_username=conversation_username)
        if not candidates:
            return _asset(kind, "missing", source_type="local_cache", error_code="media_file_missing",
                          reason="未找到该图片的本机缓存。可在微信中打开原消息的图片后，再导出此会话。")
        if len(candidates) > 1 and any(not expected for _, expected in candidates) and not storage_id:
            return _asset(kind, "error", source_type="local_cache", reason="存在多个同名图片，无法确认消息对应文件。", error_code="media_ambiguous")
        selected, identity, failure = None, None, None
        for path, expected in candidates:
            check_cancel(cancel)
            decoded, error = self._read_image(path, expected, cancel, recovery_md5=md5 if storage_id else None)
            if error:
                if failure is None or error[0] == "error":
                    failure = error
                continue
            digest = hashlib.sha256(decoded[0]).hexdigest()
            if identity is not None and digest != identity:
                return _asset(kind, "error", source_type="local_cache", reason="匹配图片的内容互相冲突。", error_code="media_ambiguous")
            if selected is None:
                selected, identity = decoded, digest
        if selected is None:
            status, reason, code = failure
            original = (self._preserve_image_source(candidates[0][0], kind, product, cancel)
                        if len(candidates) == 1 and code in {"image_key_unavailable", "image_decode_failed",
                            "image_key_not_resident", "image_key_process_unreadable", "image_key_scan_limit", "image_xor_key_unavailable",
                            "image_converter_unavailable", "image_conversion_failed", "image_conversion_limit", "image_invalid"} else {})
            return _asset(kind, status, source_type="local_cache", reason=reason, error_code=code, **original)
        payload, image_kind, (width, height), source_wxgf = selected
        mime, suffix = IMAGE_FORMATS[image_kind]
        written = self._write(product, RESOURCE_CATEGORY[kind], payload, suffix, cancel)
        marked_thumbnail = thumbnail or variant in ("hd", "thumbnail") or bool(name and re.search(r"(?:thumb|_[th]\.)", name, re.I))
        verified_original = bool(md5 and hashlib.md5(source_wxgf or payload).hexdigest() == md5)
        quality = "thumbnail" if marked_thumbnail else "full_image" if verified_original else "local_cache"
        original = {}
        if source_wxgf is not None:
            saved = self._write(product, RESOURCE_CATEGORY[kind], source_wxgf, "wxgf", cancel)
            original = {"original_path": saved["relative"], "original_byte_length": saved["length"],
                        "original_sha256": saved["sha256"]}
        return _asset(kind, "available", path=written["relative"], mime_type=mime,
                      byte_length=written["length"], sha256=written["sha256"], source_type="local_cache",
                      quality=quality, full_image_status="missing" if marked_thumbnail else "available" if verified_original else "unknown",
                      width=width, height=height,
                      reason="原图未取得，仅恢复本机缩略图。" if marked_thumbnail else None if verified_original else "已恢复本机缓存图片，未确认是否原图。", **original)

    def _stream_file(self, kind, name, md5, product, cancel, *, storage_id=None,
                     conversation_username=None):
        candidates = self._candidates(kind, name, md5, cancel, storage_id=storage_id,
                      conversation_username=conversation_username)
        if not candidates:
            return _asset(kind, "missing", source_type="local_cache", error_code="media_file_missing",
                          reason="未找到该消息的本机媒体文件。可在微信中打开原消息下载媒体后，再导出此会话。")
        if len(candidates) > 1:
            if any(not expected for _, expected in candidates) and not storage_id:
                return _asset(kind, "error", source_type="local_cache", reason="存在多个同名媒体文件，无法确认消息对应资源。", error_code="media_ambiguous")
            matching = []
            for path, expected in candidates:
                digest, sha, length = hashlib.md5(), hashlib.sha256(), 0
                try:
                    if self._source_info(path).st_size > MAX_STREAM_BYTES:
                        continue
                    with path.open("rb") as stream:
                        while block := stream.read(BLOCK_SIZE):
                            check_cancel(cancel)
                            length += len(block)
                            if length > MAX_STREAM_BYTES:
                                raise SourceUnavailable("本地媒体文件超过当前处理大小上限。", "media_size_limit")
                            digest.update(block)
                            sha.update(block)
                except OSError:
                    continue
                if expected is None or digest.hexdigest() == expected:
                    matching.append((path, expected, sha.hexdigest()))
            if not matching or len({item[2] for item in matching}) != 1:
                return _asset(kind, "error", source_type="local_cache", reason="媒体文件未通过唯一内容校验。", error_code="media_identity_mismatch")
            path, expected, _ = matching[0]
        else:
            path, expected = candidates[0]
        try:
            if self._source_info(path).st_size > MAX_STREAM_BYTES:
                return _asset(kind, "unsupported", source_type="local_cache", reason="本地媒体文件超过当前处理大小上限。", error_code="media_size_limit")
            with path.open("rb") as stream:
                head = stream.read(32)
        except OSError:
            raise SourceUnavailable("本地媒体文件读取失败。", "media_read_failed") from None
        if kind == "video":
            if head[4:8] == b"ftyp":
                mime, suffix = "video/mp4", "mp4"
            elif head.startswith(b"\x1aE\xdf\xa3"):
                mime, suffix = "video/webm", "webm"
            else:
                return _asset(kind, "unsupported", source_type="local_cache", reason="本机视频缓存尚不能转换为可播放文件。", error_code="video_format_unsupported")
        else:
            suffix = Path(name or path.name).suffix.lstrip(".").lower()
            suffix = suffix if re.fullmatch(r"[a-z0-9]{1,10}", suffix or "") else "bin"
            mime = "application/pdf" if head.startswith(b"%PDF") else "application/octet-stream"
            if mime == "application/pdf":
                suffix = "pdf"
        written = self._copy(product, RESOURCE_CATEGORY[kind], path, suffix, expected, cancel)
        return _asset(kind, "available", path=written["relative"], mime_type=mime,
                      byte_length=written["length"], sha256=written["sha256"], source_type="local_cache")

    def _resource_reference(self, kind, record, cancel):
        if kind not in ("image", "video"):
            return None
        if record.get("_forward_media_item") is True:
            # A record dataid is a storage identifier, not a plaintext MD5.
            # Do not inherit the outer conversation's resource DB association.
            return _md5(record.get("_forward_storage_id"))
        reference = record.get("media_reference")
        if reference is not None:
            if (not isinstance(reference, dict) or reference.get("kind") != kind
                    or reference.get("source") not in ("message_packed_info", "message_resource")
                    or not _md5(reference.get("md5"))):
                raise SourceUnavailable("消息的媒体关联信息未通过格式校验。", "media_reference_invalid")
            return _md5(reference["md5"])
        key = tuple(str(record.get(field) or "") for field in
                    ("conversation_username", "local_id", "create_time", "local_type"))
        if not all(key):
            return None
        if key not in self._resource_references:
            with self._connect(Path("db_storage/message/message_resource.db"), cancel) as connection:
                try:
                    reference = lookup_resource_media(connection, record, kind=kind, cancel=cancel) if connection is not None else None
                except MediaIndexError as error:
                    raise SourceUnavailable(str(error), error.code) from None
            if len(self._resource_references) >= 2048:
                self._resource_references.clear()
            self._resource_references[key] = reference["md5"] if reference else None
        return self._resource_references[key]

    @staticmethod
    def _retain_original(primary, earlier):
        sources = list(earlier.get("recovery_sources") or [])
        if earlier.get("original_path"):
            sources.insert(0, {"path": earlier["original_path"], "byte_length": earlier["original_byte_length"],
                               "sha256": earlier["original_sha256"]})
        for source in sources:
            if not primary.get("original_path"):
                primary.update(original_path=source["path"], original_byte_length=source["byte_length"],
                               original_sha256=source["sha256"])
            elif source["path"] != primary["original_path"] and source["path"] not in {
                    item["path"] for item in primary.get("recovery_sources", [])}:
                primary.setdefault("recovery_sources", []).append(source)
        return primary

    def _local(self, kind, record, product, cancel):
        if kind == "sticker":
            return self._sticker(record, product, cancel)
        name, md5, thumb_name, thumb_md5 = self._references(kind, record)
        reference_failure = None
        try:
            storage_id = self._resource_reference(kind, record, cancel)
        except SourceUnavailable as error:
            if error.code in ("media_ambiguous", "unsafe_media_source"):
                raise
            reference_failure, storage_id = error, None
        username = record.get("conversation_username")
        if not storage_id and not name and not md5 and not thumb_name and not thumb_md5:
            if reference_failure is not None:
                raise reference_failure
            if record.get("media_reference_error") == "media_reference_invalid":
                return _asset(kind, "error", source_type="local_cache", error_code="media_reference_invalid",
                              reason="消息中的媒体关联信息未通过格式校验，已保留原始消息。")
            return _asset(kind, "missing", source_type="local_cache", error_code="media_reference_missing",
                          reason="记录中缺少可确认的本地媒体关联信息，已保留原始消息。")
        if kind not in ("image", "sticker"):
            primary_failure = None
            try:
                result = self._stream_file(kind, name, md5, product, cancel, storage_id=storage_id,
                                           conversation_username=username)
            except SourceUnavailable as error:
                if kind != "video" or not storage_id or not md5 or error.code in ("media_ambiguous", "unsafe_media_source"):
                    raise
                primary_failure, result = error, None
            if kind == "video" and storage_id and md5 and (result is None or result["status"] != "available"):
                try:
                    alternative = self._stream_file(kind, name, md5, product, cancel,
                                                    conversation_username=username)
                except SourceUnavailable as error:
                    if error.code in ("media_ambiguous", "unsafe_media_source"):
                        raise
                    if primary_failure is None:
                        raise
                    alternative = None
                if alternative is not None and alternative["status"] == "available":
                    return alternative
            if primary_failure is not None:
                raise primary_failure
            return result
        original = self._image(kind, None if storage_id else name, md5, product, cancel,
                               storage_id=storage_id, conversation_username=username)
        if original["status"] != "available" and storage_id:
            for variant in ("hd", "thumbnail"):
                thumb = self._image(kind, None, None, product, cancel, storage_id=storage_id,
                                    variant=variant, conversation_username=username, thumbnail=True)
                if thumb["status"] == "available":
                    thumb["full_image_status"] = original["status"]
                    thumb["full_image_reason"] = original.get("reason")
                    thumb["full_image_error_code"] = original.get("error_code")
                    return self._retain_original(thumb, original)
                self._retain_original(original, thumb)
            if name or md5:
                alternative = self._image(kind, name, md5, product, cancel, conversation_username=username)
                if alternative["status"] == "available":
                    return self._retain_original(alternative, original)
                self._retain_original(original, alternative)
        if original["status"] != "available" and (thumb_name or thumb_md5):
            thumb = self._image(kind, thumb_name, thumb_md5, product, cancel, thumbnail=True,
                                conversation_username=username)
            if thumb["status"] == "available":
                thumb["full_image_status"] = original["status"]
                return self._retain_original(thumb, original)
            self._retain_original(original, thumb)
        return original

    def _voice_rows(self, server_id, connection):
        normalized = _normalized_columns(row[1] for row in connection.execute("PRAGMA table_info(VoiceInfo)"))
        if not normalized:
            raise SourceUnavailable("语音数据库中缺少可识别的语音表，当前格式暂不支持。", "voice_schema_unsupported")
        payload = normalized.get("voicedata")
        names = [normalized[name] for name in ("svrid", "messagesvrid", "serverid") if name in normalized]
        if not payload or not names:
            raise SourceUnavailable("当前语音数据库格式暂不受支持。", "voice_schema_unsupported")
        unsigned = int(server_id)
        signed = unsigned if unsigned < 2**63 else unsigned - 2**64
        rows = []
        for name in names:
            data = _quote(payload)
            # Do not read an unbounded BLOB, nor infer a local ID in another DB.
            found = connection.execute(
                f"SELECT {_quote(name)},typeof({data}),length({data}),"
                f"CASE WHEN length({data})<=? THEN {data} ELSE NULL END"
                f" FROM VoiceInfo WHERE {_quote(name)} IN (?,?) LIMIT 3",
                (MAX_VOICE_BYTES, server_id, signed)).fetchall()
            for row in found:
                if not isinstance(row[0], (str, int)) or isinstance(row[0], bool):
                    continue
                try:
                    actual = int(row[0])
                except (ValueError, TypeError, OverflowError):
                    continue
                if actual < 0:
                    actual += 2**64
                if actual == unsigned:
                    rows.append(row)
            if len(rows) > 2:
                raise SourceUnavailable("同一消息对应多条语音，无法确认完整内容。", "media_ambiguous")
            if rows:
                break
        return rows

    def _voice(self, record, product, cancel):
        server_id = record.get("server_id")
        if (not isinstance(server_id, (str, int)) or isinstance(server_id, bool)
                or not re.fullmatch(r"-?[0-9]{1,20}", str(server_id))
                or not -(2**63) <= int(server_id) < 2**64 or int(server_id) == 0):
            return _asset("voice", "missing", source_type="voice_database", error_code="voice_reference_missing",
                          reason="记录中缺少可确认的语音消息编号。")
        number = int(server_id)
        server_id = str(number + 2**64 if number < 0 else number)
        selected, identity, failure = None, None, None
        paths = self._voice_database_paths(cancel)
        if not paths:
            return _asset("voice", "missing", source_type="voice_database", error_code="voice_database_missing",
                          reason="当前电脑没有找到语音缓存数据库。请在这台电脑的微信中播放原语音后，再导出会话。")
        for relative in paths:
            check_cancel(cancel)
            try:
                with self._connect(relative, cancel) as connection:
                    rows = self._voice_rows(server_id, connection) if connection is not None else []
            except SourceUnavailable as error:
                failure = error
                continue
            for _, storage, length, value in rows:
                if storage != "blob" or not isinstance(length, int) or length <= 0:
                    return _asset("voice", "error", source_type="voice_database", reason="本地语音载荷格式无效。", error_code="voice_data_invalid")
                if length > MAX_VOICE_BYTES:
                    return _asset("voice", "unsupported", source_type="voice_database", reason="本地语音超过当前处理大小上限。", error_code="media_size_limit")
                if not isinstance(value, bytes) or len(value) != length:
                    return _asset("voice", "error", source_type="voice_database", reason="本地语音内容无法完整读取。", error_code="voice_data_invalid")
                digest = hashlib.sha256(value).hexdigest()
                if identity is not None and digest != identity:
                    return _asset("voice", "error", source_type="voice_database", reason="同一消息的本地语音内容互相冲突。", error_code="media_ambiguous")
                if selected is None:
                    selected, identity = value, digest
        if selected is None:
            if failure is not None:
                return _asset("voice", "error", source_type="voice_database", reason=str(failure), error_code=failure.code)
            return _asset("voice", "missing", source_type="voice_database", error_code="voice_message_missing",
                          reason="语音数据库中没有该消息的音频。请在这台电脑的微信中播放原语音后，再导出会话。")
        payload = selected
        check_cancel(cancel)
        if payload.startswith(b"RIFF") and payload[8:12] == b"WAVE":
            import wave
            try:
                with wave.open(io.BytesIO(payload), "rb") as audio:
                    expected = audio.getnframes() * audio.getnchannels() * audio.getsampwidth()
                    if not expected or len(audio.readframes(audio.getnframes())) != expected:
                        raise ValueError("incomplete voice")
            except (wave.Error, EOFError, ValueError):
                return _asset("voice", "error", source_type="voice_database", reason="本地音频未通过完整性校验。", error_code="voice_data_invalid")
            written = self._write(product, "voice", payload, "wav", cancel)
            return _asset("voice", "available", path=written["relative"], mime_type="audio/wav",
                          byte_length=written["length"], sha256=written["sha256"],
                          source_type="voice_database", available_format="wav")
        import chat_voice
        silk = payload.startswith((b"#!SILK_V3", b"\x02#!SILK_V3"))
        original = self._write(product, "voice", payload, "silk" if silk else "bin", cancel)
        try:
            wav = chat_voice.decode_silk(payload, cancel=cancel, bundle_dir=self.bundle_dir)
        except chat_voice.SilkDecodeError as error:
            reasons = {"voice_decoder_unavailable": "原始语音已保存，当前播放转换组件不可用。",
                       "voice_format_unsupported": "原始语音已保存，当前语音格式暂不支持播放。",
                       "voice_decode_limit": "原始语音已保存，播放转换超出当前处理上限。"}
            return _asset("voice", "unsupported", source_type="voice_database",
                          reason=reasons.get(error.code, "原始语音已保存，当前语音未能转换为可播放音频。"),
                          error_code=error.code,
                          original_path=original["relative"],
                          original_byte_length=original["length"],
                          original_sha256=original["sha256"])
        except OSError:
            return _asset("voice", "error", source_type="voice_database",
                          reason="原始语音已保存，播放转换组件暂时无法运行。", error_code="voice_decoder_unavailable",
                          original_path=original["relative"], original_byte_length=original["length"], original_sha256=original["sha256"])
        playable = self._write(product, "voice", wav, "wav", cancel)
        return _asset("voice", "available", path=playable["relative"], mime_type="audio/wav",
                      byte_length=playable["length"], sha256=playable["sha256"],
                      source_type="voice_database", available_format="wav",
                      original_path=original["relative"], original_byte_length=original["length"],
                      original_sha256=original["sha256"])
