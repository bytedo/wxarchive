"""Read image-key candidates only from the selected, authorised WeChat PID.

The public Windows v4 key object stores a pointer before length/capacity
metadata. Newer versions can keep the same material as ASCII or UTF-16LE.
Candidates must verify the AES prefix and padding independently of the
separate XOR tail. The export decoder verifies complete media before it can
be published. Nothing is injected, logged or saved.
"""
from __future__ import annotations

import ctypes as ct
import re
import struct
import time

from wx_crypto import aes_ecb_decrypt

from sns_snapshot import MBI, check_cancel, windows_api


CHUNK_BYTES = 4 * 1024 * 1024
MAX_SCAN_BYTES = 2 * 1024 * 1024 * 1024
MAX_SCAN_SECONDS = 30.0
MAX_KEY_CANDIDATES = 16384
MAX_REGIONS = 100000
_PATTERN = b"\0" * 8 + struct.pack("<Q", 32) + struct.pack("<Q", 47)
_READABLE = {0x02, 0x04, 0x08, 0x20, 0x40, 0x80}
_ASCII32 = re.compile(rb"(?<![A-Za-z0-9])[A-Za-z0-9]{32}(?![A-Za-z0-9])")
_UTF16_32 = re.compile(rb"(?<![A-Za-z0-9]\x00)(?:[A-Za-z0-9]\x00){32}(?![A-Za-z0-9]\x00)")
# Include the 64-byte UTF-16 object and its preceding two-byte boundary.
_OVERLAP_BYTES = 66
_NOT_RESIDENT = "本地图片存在，但当前微信进程中未找到可验证的图片读取信息。请在微信中打开图片后再导出。"
_PROCESS_UNREADABLE = "当前微信进程无法读取图片信息。请保持所选账号的微信运行，在微信中打开图片后再导出。"
_SCAN_LIMIT = "图片读取信息的查找已达到本次处理上限。请在微信中打开图片后再导出。"


def _sample_valid(payload):
    if not isinstance(payload, bytes) or not 31 <= len(payload) <= 64 * 1024 * 1024:
        return False
    if payload[:6] != b"\x07\x08V2\x08\x07":
        return False
    size = int.from_bytes(payload[6:10], "little")
    tail = int.from_bytes(payload[10:14], "little")
    return 0 < size <= len(payload) and 15 + (size // 16 + 1) * 16 + tail <= len(payload)


def _valid_prefix(prefix, size):
    if prefix.startswith(b"\xff\xd8\xff"):
        return len(prefix) >= 4 and 0xc0 <= prefix[3] < 0xff and prefix[3] not in (0xd8, 0xd9)
    if prefix.startswith(b"\x89PNG\r\n\x1a\n"):
        return prefix[8:16] == b"\0\0\0\rIHDR"
    if prefix.startswith((b"GIF87a", b"GIF89a")):
        width = int.from_bytes(prefix[6:8], "little")
        height = int.from_bytes(prefix[8:10], "little")
        return 0 < width * height <= 32 * 1024 * 1024
    if prefix.startswith(b"RIFF"):
        length = int.from_bytes(prefix[4:8], "little") + 8
        return (prefix[8:12] == b"WEBP" and prefix[12:16] in (b"VP8 ", b"VP8L", b"VP8X")
                and length >= 20 and 0 <= size - length <= 32)
    return prefix.startswith(b"wxgf") and len(prefix) >= 5 and prefix[4] < size


def _valid_candidate(payload, key, *, full_check=True):
    if not _sample_valid(payload) or not isinstance(key, bytes) or len(key) != 16:
        return False
    aes_size = int.from_bytes(payload[6:10], "little")
    cipher_size = (aes_size // 16 + 1) * 16
    padding = cipher_size - aes_size
    try:
        blocks = aes_ecb_decrypt(key, payload[15:31] + payload[15 + cipher_size - 16:15 + cipher_size])
    except (TypeError, ValueError):
        return False
    prefix, last_block = blocks[:16], blocks[-16:]
    if last_block[-padding:] != bytes([padding]) * padding:
        return False
    plain_size = len(payload) - 15 - cipher_size + aes_size
    if not _valid_prefix(prefix, plain_size):
        return False
    # XOR encryption uses independent material. A correct AES key must not
    # be rejected because a WebP, WXGF or footer-bearing tail cannot yet be
    # decoded. Standard images with no XOR tail can be verified in full.
    if prefix.startswith(b"wxgf") or not full_check:
        return True
    if int.from_bytes(payload[10:14], "little"):
        return True
    from chat_media import _decode_image
    decoded, _, _ = _decode_image(payload, image_key=key)
    return decoded is not None


def _inline_keys(data, *, left_boundary, right_boundary):
    for expression, stride in ((_ASCII32, 1), (_UTF16_32, 2)):
        for match in expression.finditer(data):
            if not left_boundary and match.start() < stride:
                continue
            if not right_boundary and len(data) - match.end() < stride:
                continue
            yield match.group()[::stride][:16]


def find_image_key(pid, payload, *, cancel=None, progress=None, diagnostic=None):
    """A bounded, read-only scan; the returned bytes exist only in RAM."""
    def report(code, reason):
        if callable(diagnostic):
            diagnostic({"error_code": code, "reason": reason})

    check_cancel(cancel)
    if type(pid) is not int or not 0 < pid <= 0xffffffff or ct.sizeof(ct.c_void_p) != 8 or not _sample_valid(payload):
        return None
    try:
        api = windows_api()
        handle = api.OpenProcess(0x0400 | 0x0010, False, pid)
    except (OSError, RuntimeError):
        report("image_key_process_unreadable", _PROCESS_UNREADABLE)
        raise
    if not handle:
        report("image_key_process_unreadable", _PROCESS_UNREADABLE)
        raise OSError(_PROCESS_UNREADABLE)
    start = time.monotonic()
    read_total, readable_bytes, candidate_count, last_progress = 0, 0, 0, -1.0

    def expired():
        if time.monotonic() - start >= MAX_SCAN_SECONDS:
            report("image_key_scan_limit", _SCAN_LIMIT)
            return True
        return False

    try:
        regions, address, region_count = [], 0, 0
        while address < 0x7fffffffffff:
            check_cancel(cancel)
            if region_count >= MAX_REGIONS:
                report("image_key_scan_limit", _SCAN_LIMIT)
                return None
            region_count += 1
            info = MBI()
            if not api.VirtualQueryEx(handle, ct.c_void_p(address), ct.byref(info), ct.sizeof(info)):
                break
            base, size = info.base or 0, info.size
            if (info.state == 0x1000 and info.kind == 0x20000 and not info.protect & (0x100 | 0x01)
                    and info.protect & 0xff in _READABLE and size > 0):
                regions.append((base, size, info.protect & 0xff))
            following = base + size
            if following <= address:
                break
            address = following
            if expired():
                return None
        regions.sort(key=lambda entry: (entry[2] not in (0x04, 0x08), entry[1] < 1024 * 1024, entry[0]))
        total = min(MAX_SCAN_BYTES, sum(size for _, size, _ in regions) + MAX_KEY_CANDIDATES * 32)
        tested_pointers, tested_keys = set(), set()
        for base, size, _ in regions:
            overlap = b""
            for offset in range(0, size, CHUNK_BYTES):
                check_cancel(cancel)
                if expired():
                    return None
                if read_total >= MAX_SCAN_BYTES:
                    report("image_key_scan_limit", _SCAN_LIMIT)
                    return None
                amount = min(CHUNK_BYTES, size - offset, MAX_SCAN_BYTES - read_total)
                buffer, count = ct.create_string_buffer(amount), ct.c_size_t()
                read_ok = api.ReadProcessMemory(handle, ct.c_void_p(base + offset), buffer, amount, ct.byref(count))
                read_total += amount
                if callable(progress) and time.monotonic() - last_progress >= .2:
                    last_progress = time.monotonic()
                    progress({"phase": "reading", "stage": "chat-image-key", "unit": "bytes",
                              "detail": "正在验证新版图片读取信息", "completed": read_total, "total": total})
                if not 0 < count.value <= amount:
                    overlap = b""
                    continue
                readable_bytes += count.value
                data = overlap + buffer.raw[:count.value]
                index = len(data)
                while True:
                    check_cancel(cancel)
                    index = data.rfind(_PATTERN, 0, index)
                    if index < 8:
                        break
                    pointer = int.from_bytes(data[index - 8:index], "little")
                    if pointer not in tested_pointers and 0x10000 <= pointer < 0x7fffffffffdf:
                        if expired():
                            return None
                        if candidate_count >= MAX_KEY_CANDIDATES or read_total + 32 > MAX_SCAN_BYTES:
                            report("image_key_scan_limit", _SCAN_LIMIT)
                            return None
                        tested_pointers.add(pointer)
                        candidate_count += 1
                        candidate, length = ct.create_string_buffer(32), ct.c_size_t()
                        candidate_ok = api.ReadProcessMemory(handle, ct.c_void_p(pointer), candidate, 32, ct.byref(length))
                        read_total += 32
                        if candidate_ok and length.value == 32:
                            key = candidate.raw[:16]
                            valid = key not in tested_keys and _valid_candidate(payload, key)
                            tested_keys.add(key)
                            if valid:
                                check_cancel(cancel)
                                if expired():
                                    return None
                                return key
                    if index == 0:
                        break
                for key in _inline_keys(data, left_boundary=offset == 0,
                                        right_boundary=offset + count.value == size):
                    check_cancel(cancel)
                    if key in tested_keys:
                        continue
                    if expired():
                        return None
                    if candidate_count >= MAX_KEY_CANDIDATES:
                        report("image_key_scan_limit", _SCAN_LIMIT)
                        return None
                    tested_keys.add(key)
                    candidate_count += 1
                    if _valid_candidate(payload, key):
                        check_cancel(cancel)
                        if expired():
                            return None
                        return key
                overlap = data[-_OVERLAP_BYTES:] if read_ok and count.value == amount else b""
        if expired():
            return None
        report("image_key_process_unreadable" if regions and not readable_bytes else "image_key_not_resident",
               _PROCESS_UNREADABLE if regions and not readable_bytes else _NOT_RESIDENT)
        return None
    except OSError:
        report("image_key_process_unreadable", _PROCESS_UNREADABLE)
        raise
    finally:
        api.CloseHandle(handle)


class ValidatedImageKeyProvider:
    """Lazy per-export key lifetime, with at most two process scans."""
    def __init__(self, pid, *, progress=None, binding_check=None, local_hints=None):
        self.pid, self.progress, self.binding_check = pid, progress, binding_check
        self.local_hints = local_hints
        self._keys, self._attempts = [], 0
        self.last_error_code, self.last_error_reason = None, None
        self.last_xor_key = None

    def __repr__(self):
        return "<ValidatedImageKeyProvider>"

    def _diagnostic(self, value):
        self.last_error_code, self.last_error_reason = value["error_code"], value["reason"]

    def __call__(self, payload, cancel=None):
        check_cancel(cancel)
        if callable(self.binding_check):
            self.binding_check()
        self.last_error_code, self.last_error_reason = None, None
        self.last_xor_key = None
        if not _sample_valid(payload):
            self._diagnostic({"error_code": "image_decode_failed", "reason": "本地图片容器的加密信息不完整，已保留原始消息。"})
            return None
        if self.local_hints is not None:
            try:
                material = self.local_hints.image_material(payload, cancel=cancel)
            except OSError:
                material = None
            if callable(self.binding_check):
                self.binding_check()
            check_cancel(cancel)
            if (isinstance(material, tuple) and len(material) == 3
                    and type(material[1]) is int and 0 <= material[1] <= 255
                    and _valid_candidate(payload, material[0], full_check=False)):
                key, self.last_xor_key, _ = material
                if key not in self._keys:
                    self._keys.append(key)
                return key
        for key in self._keys:
            if _valid_candidate(payload, key, full_check=False):
                check_cancel(cancel)
                return key
        if self._attempts >= 2:
            self._diagnostic({"error_code": "image_key_scan_limit", "reason": _SCAN_LIMIT})
            return None
        self._attempts += 1
        key = find_image_key(self.pid, payload, cancel=cancel, progress=self.progress,
                             diagnostic=self._diagnostic)
        if callable(self.binding_check):
            self.binding_check()
        check_cancel(cancel)
        if key is not None and _valid_candidate(payload, key, full_check=False):
            self._keys.append(key)
            self.last_error_code, self.last_error_reason = None, None
            return key
        if self.last_error_code is None:
            self._diagnostic({"error_code": "image_key_not_resident", "reason": _NOT_RESIDENT})
        return None

    def sticker_key(self, payload, hashes, *, cancel=None):
        """Ask the account-bound local verifier; never scan an unrelated PID."""
        check_cancel(cancel)
        if callable(self.binding_check):
            self.binding_check()
        if self.local_hints is None:
            return None
        key = self.local_hints.sticker_key(payload, hashes, cancel=cancel)
        if callable(self.binding_check):
            self.binding_check()
        check_cancel(cancel)
        return key if isinstance(key, bytes) and len(key) == 16 else None

    def clear(self):
        self._keys.clear()
        self.last_xor_key = None
        if self.local_hints is not None:
            self.local_hints.clear()
