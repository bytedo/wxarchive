"""Verify local media hints from bounded WeChat statistic filenames.

The Windows metadata location and filename/code convention follow
LifeArchiveProject/WeChatDataAnalysis fffe9ca2bdb27f786227cff9d3620940ad8c034c
image_key_resolver.py and key_service.py. The independent emoticon formula
follows weflow-cli 3d56da9b91ab46f610ca811029e5782c528a58ec
scripts/wechat_emoticon.py. Filenames and folder names are candidates only;
selected-account media must authenticate every returned key. Statistic file
contents, process memory and other account folders are never read here.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import stat

from wx_crypto import aes_cbc_decrypt, pkcs7_unpad

from sns_snapshot import check_cancel


MAX_ROOTS = 4
MAX_FILES = 4096
MAX_CODES = 128
MAX_IDENTITIES = 4
MAX_MATERIALS = 4
MAX_PAYLOAD_BYTES = 64 * 1024 * 1024
BLOCK_BYTES = 64 * 1024
_STATISTIC = re.compile(r"key_([0-9]{1,10})_.{1,240}\.statistic", re.I)
_CHECKSUM = re.compile(r"[a-fA-F0-9]{32}")
_V2 = b"\x07\x08V2\x08\x07"


def _username(value):
    if (not isinstance(value, str) or not value or len(value) > 128
            or value.casefold() == "unknown"
            or any(char.isspace() or ord(char) < 32 or char in "\\/\x00" for char in value)):
        return None
    return value


def _without_folder_suffix(value):
    parts = value.rsplit("_", 1)
    return parts[0] if len(parts) == 2 and re.fullmatch(r"[a-zA-Z0-9]{4}", parts[1]) else value


def _safe_directory(path):
    try:
        info = path.lstat()
        return (stat.S_ISDIR(info.st_mode)
                and not getattr(info, "st_file_attributes", 0) & 0x400
                and path.resolve() == path)
    except (OSError, ValueError, RuntimeError):
        return False


def _cbc_plain(payload, key, cancel):
    """Require intact CBC padding; never treat truncated ciphertext as usable."""
    if not payload or len(payload) % 16:
        return None
    try:
        from chat_image_key import _valid_prefix
        prefix = aes_cbc_decrypt(key, key, payload[:16])
        if not _valid_prefix(prefix, len(payload)):
            return None
        # 先低成本校验末尾分组填充，再对大文件按块解密并支持取消
        previous = payload[-32:-16] if len(payload) >= 32 else key
        last = aes_cbc_decrypt(key, previous, payload[-16:])
        pad = last[-1]
        if not 1 <= pad <= 16 or last[-pad:] != bytes([pad]) * pad:
            return None
        chunks = []
        current_iv = key
        for start in range(0, len(payload), BLOCK_BYTES):
            check_cancel(cancel)
            block = payload[start:start + BLOCK_BYTES]
            chunks.append(aes_cbc_decrypt(key, current_iv, block))
            current_iv = block[-16:]
        plain = pkcs7_unpad(b"".join(chunks))
        check_cancel(cancel)
        return plain
    except (ValueError, TypeError):
        return None


def _matching_sticker(payload, key, hashes, cancel):
    plain = _cbc_plain(payload, key, cancel)
    if plain is None:
        return False
    digest = hashlib.md5()
    for start in range(0, len(plain), BLOCK_BYTES):
        check_cancel(cancel)
        digest.update(plain[start:start + BLOCK_BYTES])
    return digest.hexdigest() in hashes


class LocalMediaKeyHints:
    """Export-scoped hints. All positive caches are reverified per payload."""

    def __init__(self, account_root, *, statistics_roots=None, account_username=None):
        self._account_root = Path(account_root).absolute()
        self._account_username = _username(account_username)
        if statistics_roots is None:
            roaming = os.environ.get("APPDATA")
            profile = os.environ.get("USERPROFILE")
            base = Path(roaming) if roaming else Path(profile) / "AppData/Roaming" if profile else None
            statistics_roots = (base / "Tencent/xwechat/net/kvcomm",) if base else ()
        elif isinstance(statistics_roots, (str, os.PathLike)):
            statistics_roots = (statistics_roots,)
        self._roots = []
        for index, root in enumerate(statistics_roots):
            if index >= MAX_ROOTS:
                break
            try:
                path = Path(root).absolute()
                if path not in self._roots:
                    self._roots.append(path)
            except (TypeError, ValueError, OSError):
                continue
        self._materials = []
        self._sticker_keys = []
        self._codes_cache = None
        self._closed = False

    def clear(self):
        """Release export-specific candidates and authenticated materials."""
        self._materials.clear()
        self._sticker_keys.clear()
        self._codes_cache = None
        self._roots.clear()
        self._account_username = None
        self._account_root = None
        self._closed = True

    def _identities(self):
        values = []
        for raw in (self._account_username, self._account_root.name):
            if raw is None:
                continue
            for candidate in (_without_folder_suffix(raw), raw):
                candidate = _username(candidate)
                if candidate and candidate not in values:
                    values.append(candidate)
        return values[:MAX_IDENTITIES]

    def _codes(self, cancel):
        check_cancel(cancel)
        if self._codes_cache is not None:
            return self._codes_cache
        latest, scanned = {}, 0
        def selected():
            self._codes_cache = tuple(sorted(latest, key=lambda code: (latest[code], code), reverse=True)[:MAX_CODES])
            return self._codes_cache
        for root in self._roots:
            check_cancel(cancel)
            if not _safe_directory(root):
                continue
            try:
                with os.scandir(root) as entries:
                    for entry in entries:
                        check_cancel(cancel)
                        scanned += 1
                        if scanned > MAX_FILES:
                            return selected()
                        match = _STATISTIC.fullmatch(entry.name)
                        if not match:
                            continue
                        code = int(match[1])
                        if not 0 < code <= 0xffffffff:
                            continue
                        try:
                            info = entry.stat(follow_symlinks=False)
                            if (not stat.S_ISREG(info.st_mode)
                                    or getattr(info, "st_file_attributes", 0) & 0x400):
                                continue
                        except OSError:
                            continue
                        latest[code] = max(latest.get(code, 0), info.st_mtime_ns)
            except OSError:
                continue
        return selected()

    def _candidates(self, cancel):
        identities = self._identities()
        for code in self._codes(cancel):
            for username in identities:
                check_cancel(cancel)
                source = f"{code}{username}".encode("utf-8")
                yield (hashlib.md5(source).hexdigest()[:16].encode("ascii"),
                       code & 0xff, hashlib.md5(source + b"EMOTICON").digest())

    @staticmethod
    def _valid_image(payload, material, cancel):
        from chat_image_key import _valid_candidate, _valid_prefix
        from chat_media import decode_v2, _parse_asset_image

        key, xor, _ = material
        check_cancel(cancel)
        if not _valid_candidate(payload, key, full_check=False):
            return False
        plain = decode_v2(payload, key, xor, cancel=cancel)
        check_cancel(cancel)
        if plain is None:
            return False
        if plain.startswith(b"wxgf"):
            return _valid_prefix(plain[:16], len(plain))
        return _parse_asset_image(plain) is not None

    def image_material(self, payload, cancel=None):
        check_cancel(cancel)
        if (self._closed or not isinstance(payload, bytes)
                or not 31 <= len(payload) <= MAX_PAYLOAD_BYTES or not payload.startswith(_V2)):
            return None
        for material in self._materials:
            if self._valid_image(payload, material, cancel):
                return material
        for material in self._candidates(cancel):
            if material in self._materials:
                continue
            if self._valid_image(payload, material, cancel):
                if len(self._materials) < MAX_MATERIALS:
                    self._materials.append(material)
                return material
        return None

    def sticker_key(self, payload, hashes, cancel=None):
        check_cancel(cancel)
        if (self._closed or not isinstance(payload, bytes)
                or not 16 <= len(payload) <= MAX_PAYLOAD_BYTES or len(payload) % 16):
            return None
        if isinstance(hashes, str):
            hashes = (hashes,)
        allowed = set()
        try:
            for index, value in enumerate(hashes):
                if index >= 4:
                    break
                if isinstance(value, str) and _CHECKSUM.fullmatch(value):
                    allowed.add(value.lower())
        except TypeError:
            return None
        if not allowed:
            return None
        tested = set()
        cached = self._sticker_keys + [item[2] for item in self._materials]
        for key in cached:
            check_cancel(cancel)
            tested.add(key)
            if _matching_sticker(payload, key, allowed, cancel):
                if key not in self._sticker_keys and len(self._sticker_keys) < MAX_MATERIALS:
                    self._sticker_keys.append(key)
                return key
        for _, _, key in self._candidates(cancel):
            if key in tested:
                continue
            tested.add(key)
            if _matching_sticker(payload, key, allowed, cancel):
                if len(self._sticker_keys) < MAX_MATERIALS:
                    self._sticker_keys.append(key)
                return key
        return None
