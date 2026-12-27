"""Bounded native media products; this module never launches another program."""
from __future__ import annotations

import json
import hashlib
import os
from pathlib import Path
import stat
import tempfile

from PIL import Image

from chat_archive_resources import inspect_resources, resource_path, validate_inventory
from chat_media import BLOCK_SIZE, TEMP_PREFIX, ChatMediaResolver, SourceUnavailable, _clean_temp
from sns_snapshot import check_cancel


MANIFEST = ".media-open-product.json"


class OpenProductError(ValueError):
    code = "media_open_invalid"


def regular(path, *, directory=False):
    info = path.lstat()
    if (path.resolve() != path or getattr(info, "st_file_attributes", 0) & 0x400
            or not (stat.S_ISDIR if directory else stat.S_ISREG)(info.st_mode)
            or not directory and info.st_nlink != 1):
        raise OpenProductError("本地媒体文件未通过完整性校验。")
    return info


def signature(info):
    return info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino, info.st_nlink


def bounded_hash(path, length, cancel=None):
    digest, remaining = hashlib.sha256(), length
    with path.open("rb") as stream:
        while remaining:
            check_cancel(cancel)
            block = stream.read(min(BLOCK_SIZE, remaining))
            if not block:
                raise OpenProductError("本地媒体文件未通过完整内容校验。")
            remaining -= len(block)
            digest.update(block)
        if stream.read(1):
            raise OpenProductError("本地媒体文件未通过完整内容校验。")
    return digest.hexdigest()


def _inventory(assets):
    inventory = {}
    for asset in assets or []:
        for prefix in ("", "original_"):
            if asset.get(prefix + "path") is not None:
                row = {"path": asset[prefix + "path"], "byte_length": asset.get(prefix + "byte_length"),
                       "sha256": asset.get(prefix + "sha256")}
                if row["path"] in inventory and inventory[row["path"]] != row:
                    raise OpenProductError("本地媒体资源清单不一致。")
                inventory[row["path"]] = row
        for row in asset.get("recovery_sources", []):
            if row["path"] in inventory and inventory[row["path"]] != row:
                raise OpenProductError("本地媒体资源清单不一致。")
            inventory[row["path"]] = row
    result = list(inventory.values())
    validate_inventory(result)
    return result


def _owned(product, parent, kind, *, committed=False):
    product, parent = Path(product).absolute(), Path(parent).absolute()
    regular(parent, directory=True)
    regular(product, directory=True)
    if product.parent != parent or not product.name.startswith("request-"):
        raise OpenProductError("本地媒体目录不属于当前连接。")
    owner = product / "owner.json"
    regular(owner)
    if json.loads(owner.read_text("utf-8")) != {"kind": kind}:
        raise OpenProductError("本地媒体目录所有权不一致。")
    allowed = {"owner.json", "resources"} | ({MANIFEST} if committed else set())
    for child in product.iterdir():
        if child.name not in allowed:
            raise OpenProductError("本地媒体目录含未知内容，已保留现场。")
        regular(child, directory=child.name == "resources")
    return product


class BoundedOpenResolver(ChatMediaResolver):
    """Apply native-open limits per private worker without changing exports."""
    open_limits = False

    def __init__(self, *args, file_limit, stage_limit, **kwargs):
        super().__init__(*args, **kwargs)
        self.file_limit, self.stage_limit = file_limit, stage_limit

    def _budget(self, length):
        if self.open_limits:
            used = sum(size for _path, size, _digest in self._created_paths or [])
            if length > self.file_limit or used + length > self.stage_limit:
                raise SourceUnavailable("文件超过当前打开缓存上限，请导出后查看。", "media_open_limit")

    def _write(self, product, category, payload, suffix, cancel):
        self._budget(len(payload))
        return super()._write(product, category, payload, suffix, cancel)

    def _copy(self, product, category, source, suffix, expected_md5, cancel):
        if not self.open_limits:
            return super()._copy(product, category, source, suffix, expected_md5, cancel)
        before = self._source_info(source)
        self._budget(before.st_size)
        temporary = None
        try:
            with source.open("rb") as input_stream:
                directory = self._directory(product, category)
                digest, md5, length = hashlib.sha256(), hashlib.md5(), 0
                with tempfile.NamedTemporaryFile(mode="wb", prefix=TEMP_PREFIX, suffix=".tmp",
                                                 dir=directory, delete=False) as output:
                    temporary = Path(output.name)
                    while block := input_stream.read(BLOCK_SIZE):
                        check_cancel(cancel)
                        length += len(block)
                        # A growing source is bounded before the next block is
                        # written, even if its original stat fit the cache.
                        self._budget(length)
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
        except OSError:
            raise SourceUnavailable("本地媒体文件读取失败。", "media_read_failed") from None
        finally:
            if temporary is not None:
                _clean_temp(temporary)


def commit_product(product, parent, kind, assets, selected, cancel, *, file_limit):
    product = _owned(product, parent, kind)
    inventory = _inventory(assets)
    directories = inspect_resources(product, inventory, complete=True, cancel=cancel)
    mime = selected.get("mime_type")
    media_kind = selected.get("kind")
    allowed = {"image": {"image/png", "image/jpeg", "image/webp", "image/gif"},
               "sticker": {"image/png", "image/jpeg", "image/webp", "image/gif"},
               "voice": {"audio/wav", "audio/x-wav", "audio/mpeg", "audio/ogg"},
               "video": {"video/mp4", "video/webm"}, "file": {"application/pdf", "application/octet-stream"}}
    length = selected.get("byte_length")
    if (mime not in allowed.get(media_kind, set()) or type(length) is not int or length <= 0
            or length > file_limit):
        raise SourceUnavailable("文件超过当前打开缓存上限或格式不可用，请导出后查看。", "media_open_limit")
    path = resource_path(product, selected["path"])
    info = regular(path)
    if info.st_size != length or bounded_hash(path, length, cancel) != selected.get("sha256"):
        raise OpenProductError("本地媒体文件未通过完整内容校验。")
    animated = False
    if media_kind in {"image", "sticker"}:
        with Image.open(path) as image:
            animated = bool(getattr(image, "n_frames", 1) > 1)
    # Native viewing keeps the selected playable bytes. Raw recovery copies
    # remain an export responsibility and consume no retained native budget.
    retained = [row for row in inventory if row["path"] == selected["path"]]
    if len(retained) != 1:
        raise OpenProductError("本地媒体文件不在资源清单中。")
    for row in inventory:
        if row["path"] != selected["path"]:
            check_cancel(cancel)
            resource_path(product, row["path"]).unlink()
    for directory in reversed(directories):
        if directory.exists() and not any(directory.iterdir()):
            directory.rmdir()
    asset = {"mime_type": mime, "sha256": selected["sha256"], "byte_length": length, "animated": animated}
    manifest = {"kind": "chat-media-open-product", "product": product.name,
                "resources": retained, "path": selected["path"], "asset": asset}
    with (product / MANIFEST).open("x", encoding="utf-8") as stream:
        json.dump(manifest, stream, ensure_ascii=False, allow_nan=False)
        stream.flush()
        os.fsync(stream.fileno())
    return {"status": "available", "path": str(path), "asset": asset, "product": str(product),
            "manifest": manifest, "file_signature": signature(regular(path)),
            "manifest_signature": signature(regular(product / MANIFEST)), "owner_kind": kind}


def validate_cached(item, parent):
    product = _owned(item["product"], parent, item["owner_kind"], committed=True)
    if signature(regular(product / MANIFEST)) != item["manifest_signature"]:
        raise OpenProductError("本地媒体清单发生变化，已保留现场。")
    path = resource_path(product, item["manifest"]["path"])
    if str(path) != item["path"] or signature(regular(path)) != item["file_signature"]:
        raise OpenProductError("本地媒体文件发生变化，已保留现场。")
    # Polls reject added files, directories and references without database
    # reads. Stop immediately on an unknown child rather than walking it.
    expected = {path, path.parent, path.parent.parent}
    found = set()
    for directory, directories, files in os.walk(product / "resources", followlinks=False):
        for name in [*directories, *files]:
            child = Path(directory) / name
            if child not in expected:
                raise OpenProductError("本地媒体目录含未知内容，已保留现场。")
            regular(child, directory=name in directories)
            found.add(child)
    found.add(product / "resources")
    if found != expected:
        raise OpenProductError("本地媒体目录含未知内容，已保留现场。")
    # Windows creation time may stay unchanged when content is edited and
    # mtime restored. A bounded hash binds the final path to its exact bytes.
    if (bounded_hash(path, item["asset"]["byte_length"]) != item["asset"]["sha256"]
            or signature(regular(path)) != item["file_signature"]):
        raise OpenProductError("本地媒体文件未通过完整内容校验，已保留现场。")


def remove_product(item, parent):
    product = _owned(item["product"], parent, item["owner_kind"], committed=True)
    regular(product / MANIFEST)
    if json.loads((product / MANIFEST).read_text("utf-8")) != item["manifest"]:
        raise OpenProductError("本地媒体清单发生变化，已保留现场。")
    directories = inspect_resources(product, item["manifest"]["resources"], complete=True)
    # The file comes first: an associated Windows player may still hold it.
    # A failed unlink leaves the marker and every other owned file untouched.
    resource_path(product, item["manifest"]["path"]).unlink()
    for directory in reversed(directories):
        directory.rmdir()
    (product / MANIFEST).unlink()
    (product / "owner.json").unlink()
    product.rmdir()


def remove_stage(product, parent, kind, assets=None):
    product = _owned(product, parent, kind)
    inventory = [row for row in _inventory(assets) if resource_path(product, row["path"]).exists()]
    directories = inspect_resources(product, inventory)
    for row in inventory:
        resource_path(product, row["path"]).unlink()
    for directory in reversed(directories):
        directory.rmdir()
    (product / "owner.json").unlink()
    product.rmdir()
