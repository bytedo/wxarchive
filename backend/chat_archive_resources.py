"""Stream export records and keep a verified inventory of local resources.

The temporary record stream belongs to one marked export transaction. Resource
paths are relative, content-addressed files; no source file is linked or moved.
"""
from __future__ import annotations

import base64
import copy
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat

from sns_snapshot import check_cancel


RESOURCE_INDEX = "resources.jsonl"
RECORD_STREAM = "messages.jsonl"
RESOURCE_CATEGORIES = {"avatars", "images", "stickers", "voice", "videos", "files"}
HASH_PATTERN = re.compile(r"[0-9a-f]{64}")
LEAF_PATTERN = re.compile(r"([0-9a-f]{64})\.[a-z0-9]{1,10}")
MEDIA_TYPES = {2, 3, 34, 43, 47, 62}
MEDIA_KINDS = {"image", "sticker", "voice", "video", "file"}
MEDIA_STATUSES = {"available", "missing", "unsupported", "error"}
MIME_SUFFIXES = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "image/gif": "gif"}


class ResourceError(Exception):
    code = "export_recovery_required"


def _regular(path, *, directory=False):
    path = Path(path).absolute()
    info = path.lstat()
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if (path.resolve() != path or not expected(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & 0x400
            or not directory and info.st_nlink != 1):
        raise ResourceError("资源目录含外部引用或非常规文件，已保留现场。")
    return info


def resource_path(product, relative):
    if (not isinstance(relative, str) or "\\" in relative
            or not relative or "\x00" in relative or PurePosixPath(relative).as_posix() != relative):
        raise ResourceError("资源文件路径无效。")
    parts = relative.split("/")
    if (len(parts) != 3 or parts[0] != "resources" or parts[1] not in RESOURCE_CATEGORIES
            or not LEAF_PATTERN.fullmatch(parts[2])):
        raise ResourceError("资源文件必须使用归档内的内容标识路径。")
    product = Path(product).absolute()
    if product.resolve() != product:
        raise ResourceError("归档资源位置含外部引用。")
    result = product.joinpath(*parts)
    if result.resolve() != result or not result.is_relative_to(product):
        raise ResourceError("归档资源位置含外部引用。")
    for parent in (product, product / "resources", product / "resources" / parts[1]):
        if parent.exists():
            _regular(parent, directory=True)
    return result


def file_hash(path, cancel=None):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            check_cancel(cancel)
            digest.update(block)
    return digest.hexdigest()


def validate_inventory(entries):
    if not isinstance(entries, list):
        raise ResourceError("归档资源清单无效。")
    result = {}
    for entry in entries:
        if (not isinstance(entry, dict) or set(entry) != {"path", "byte_length", "sha256"}
                or type(entry["byte_length"]) is not int or entry["byte_length"] < 0
                or not isinstance(entry["sha256"], str) or not HASH_PATTERN.fullmatch(entry["sha256"])):
            raise ResourceError("归档资源清单无效。")
        relative = entry["path"]
        if not isinstance(relative, str):
            raise ResourceError("归档资源清单无效。")
        parts = relative.split("/")
        if (len(parts) != 3 or parts[0] != "resources" or parts[1] not in RESOURCE_CATEGORIES
                or not LEAF_PATTERN.fullmatch(parts[2]) or parts[2].split(".", 1)[0] != entry["sha256"]
                or relative in result):
            raise ResourceError("归档资源清单有重复或无效路径。")
        result[relative] = entry
    return result


def read_resource_index(stage, journal):
    """Read the append-only building inventory or the final published one."""
    if journal.get("resource_layout") is None:
        return []
    if (journal.get("resource_layout") != 1 or journal.get("resource_index") != RESOURCE_INDEX
            or journal.get("record_stream") != RECORD_STREAM):
        raise ResourceError("归档资源事务标识无效。")
    index = Path(stage) / RESOURCE_INDEX
    logged = []
    if index.exists():
        _regular(index)
        with index.open("r", encoding="utf-8") as stream:
            for line in stream:
                if not line.endswith("\n"):
                    raise ResourceError("归档资源清单未完整保存，已保留现场。")
                logged.append(json.loads(line))
        validate_inventory(logged)
    if journal["state"] != "building":
        final = journal.get("resources")
        validate_inventory(final)
        if index.exists() and logged != final:
            raise ResourceError("归档资源清单发生变化，已保留现场。")
        return final
    return logged


def inspect_resources(product, entries, *, complete=False, cancel=None):
    """Verify the entire bounded-depth tree before publishing or removing it."""
    expected = validate_inventory(entries)
    root = Path(product) / "resources"
    if not root.exists():
        if expected:
            raise ResourceError("归档资源文件缺失，已保留现场。")
        return []
    _regular(root, directory=True)
    directories = [root]
    found = set()
    for category in root.iterdir():
        if category.name not in RESOURCE_CATEGORIES:
            raise ResourceError("归档资源目录含未知内容，已保留现场。")
        _regular(category, directory=True)
        directories.append(category)
        for child in category.iterdir():
            check_cancel(cancel)
            info = _regular(child)
            relative = child.relative_to(product).as_posix()
            entry = expected.get(relative)
            if (entry is None or info.st_size != entry["byte_length"]
                    or file_hash(child, cancel) != entry["sha256"]):
                raise ResourceError("归档资源文件发生变化，已保留现场。")
            found.add(relative)
    if found != set(expected):
        raise ResourceError("归档资源文件缺失，已保留现场。")
    if complete and any(not any(path.startswith("resources/" + directory.name + "/") for path in expected)
                        for directory in directories[1:]):
        raise ResourceError("归档资源目录与清单不一致，已保留现场。")
    return directories


class ResourceMaterializer:
    def __init__(self, stage, product, cancel=None):
        self.stage, self.product, self.cancel = Path(stage), Path(product), cancel
        self._entries = {}
        self._index = (self.stage / RESOURCE_INDEX).open("x", encoding="utf-8", newline="\n")
        self.media_available = self.media_unavailable = 0
        self._media_issues = {}
        self.source_digest = hashlib.sha256()
        self.source_count = 0

    def close(self):
        if not self._index.closed:
            self._index.flush()
            os.fsync(self._index.fileno())
            self._index.close()

    @property
    def inventory(self):
        return list(self._entries.values())

    @property
    def media_issues(self):
        return list(self._media_issues.values())

    def _issue(self, asset, *, thumbnail=False):
        code = "image_thumbnail_only" if thumbnail else asset.get("error_code") or "media_not_restored"
        if not isinstance(code, str) or not re.fullmatch(r"[a-z][a-z0-9_]{1,80}", code):
            code = "media_not_restored"
        reason = (asset.get("full_image_reason") if thumbnail else asset.get("reason")) or "原图未取得，仅恢复本机缩略图。"
        key = (asset["kind"], code, str(reason)[:512])
        if key not in self._media_issues:
            self._media_issues[key] = {"kind": asset["kind"], "error_code": code,
                                       "reason": str(reason)[:512], "count": 0}
        self._media_issues[key]["count"] += 1

    def track(self, relative, length, digest, *, verify=True):
        entry = {"path": relative, "byte_length": length, "sha256": digest}
        validate_inventory([entry])
        path = resource_path(self.product, relative)
        if _regular(path).st_size != length:
            raise ResourceError("恢复的资源未通过内容校验。")
        previous = self._entries.get(relative)
        if previous is not None:
            if previous != entry:
                raise ResourceError("同一归档资源发生变化。")
            if verify and file_hash(path, self.cancel) != digest:
                raise ResourceError("恢复的资源未通过内容校验。")
            return
        self._index.write(json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n")
        self._index.flush()
        self._entries[relative] = entry
        if verify and file_hash(path, self.cancel) != digest:
            raise ResourceError("恢复的资源未通过内容校验。")

    def avatars(self, metadata):
        assets = {}
        for identifier, original in metadata["assets"].items():
            check_cancel(self.cancel)
            suffix = MIME_SUFFIXES[original["mime_type"]]
            relative = f"resources/avatars/{original['sha256']}.{suffix}"
            path = resource_path(self.product, relative)
            path.parent.mkdir(parents=True, exist_ok=True)
            payload = base64.b64decode(original["data_uri"].split(",", 1)[1], validate=True)
            created = not path.exists()
            if created:
                try:
                    with path.open("xb") as stream:
                        stream.write(payload)
                        stream.flush()
                        os.fsync(stream.fileno())
                    self.track(relative, len(payload), original["sha256"])
                except BaseException:
                    if relative not in self._entries and path.exists() and path.resolve() == path:
                        path.unlink()
                    raise
            else:
                self.track(relative, len(payload), original["sha256"])
            asset = {key: value for key, value in original.items() if key != "data_uri"}
            assets[identifier] = {**asset, "path": relative}
        metadata["assets"] = assets

    def _media(self, assets, *, forward=False):
        if not isinstance(assets, list) or len(assets) > (128 if forward else 64):
            raise ResourceError("消息资源结果无效。")
        for asset in assets:
            if (not isinstance(asset, dict) or asset.get("kind") not in MEDIA_KINDS
                    or asset.get("status") not in MEDIA_STATUSES
                    or not isinstance(asset.get("source_type"), str)
                    or asset.get("mime_type") is not None and not isinstance(asset.get("mime_type"), str)
                    or asset.get("reason") is not None and not isinstance(asset.get("reason"), str)):
                raise ResourceError("消息资源结果无效。")
            if forward or "forward_item_path" in asset:
                item_path = asset.get("forward_item_path")
                if (not isinstance(item_path, list) or not 1 <= len(item_path) <= 6
                        or any(type(index) is not int or not 0 <= index < 128 for index in item_path)):
                    raise ResourceError("转发内资源的消息位置无效。")
            if asset["status"] == "available":
                mime_type = asset.get("mime_type")
                allowed = {"image": set(MIME_SUFFIXES), "sticker": set(MIME_SUFFIXES),
                           "voice": {"audio/wav", "audio/x-wav", "audio/mpeg", "audio/ogg"},
                           "video": {"video/mp4", "video/webm"}}
                if (not mime_type or (asset["kind"] in allowed and mime_type not in allowed[asset["kind"]])
                        or asset["kind"] == "file" and mime_type not in {"application/octet-stream", "application/pdf",
                            "application/zip", "application/x-zip-compressed", "application/msword",
                            "application/vnd.ms-excel", "application/vnd.ms-powerpoint",
                            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                            "application/vnd.openxmlformats-officedocument.presentationml.presentation"}):
                    raise ResourceError("消息资源的展示格式不受支持。")
                self.track(asset.get("path"), asset.get("byte_length"), asset.get("sha256"), verify=False)
                self.media_available += 1
            else:
                if asset.get("path") is not None:
                    raise ResourceError("不可读资源不应引用显示文件。")
                self.media_unavailable += 1
                self._issue(asset)
            if asset.get("quality") == "thumbnail" and asset.get("full_image_status") != "available":
                self.media_unavailable += 1
                self._issue(asset, thumbnail=True)
            if asset.get("original_path") is not None:
                self.track(asset["original_path"], asset.get("original_byte_length"), asset.get("original_sha256"), verify=False)
            sources = asset.get("recovery_sources", [])
            if not isinstance(sources, list) or len(sources) > 8:
                raise ResourceError("媒体原始文件清单无效。")
            validate_inventory(sources)
            for source in sources:
                self.track(source["path"], source["byte_length"], source["sha256"], verify=False)
        for asset in assets:
            for prefix in ("", "original_"):
                if asset.get(prefix + "path") is not None:
                    path = resource_path(self.product, asset[prefix + "path"])
                    if file_hash(path, self.cancel) != asset[prefix + "sha256"]:
                        raise ResourceError("恢复的资源未通过内容校验。")
            for source in asset.get("recovery_sources", []):
                if file_hash(resource_path(self.product, source["path"]), self.cancel) != source["sha256"]:
                    raise ResourceError("恢复的媒体原始文件未通过内容校验。")
        return copy.deepcopy(assets)

    def records(self, source, entries):
        """Resolve each media message once and spool a repeatable JSONL stream."""
        resolver = source.get("resolve_media")
        stream_path = self.stage / RECORD_STREAM
        with stream_path.open("x", encoding="utf-8", newline="\n") as output:
            for entry in entries:
                check_cancel(self.cancel)
                original = json.dumps(entry, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
                self.source_digest.update(len(original).to_bytes(8, "big"))
                self.source_digest.update(original)
                self.source_count += 1
                record = entry["record"]
                forward = (record.get("base_type") == 49
                           and (record.get("content_fields") or {}).get("kind") == "forward")
                media_like = record.get("base_type") in MEDIA_TYPES or (
                    record.get("base_type") == 49 and (record.get("content_fields") or {}).get("kind") in {"file", "forward"})
                if media_like and callable(resolver):
                    assets = resolver(record, self.product, cancel=self.cancel)
                    entry = {**entry, "record": {**record, "media_assets": self._media(assets, forward=forward)}}
                output.write(json.dumps(entry, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n")
            output.flush()
            os.fsync(output.fileno())

        def repeat(cancel=None):
            with stream_path.open("r", encoding="utf-8") as input_stream:
                for line in input_stream:
                    check_cancel(cancel)
                    yield json.loads(line)

        return {**source, "iter_messages": repeat, "_export_record_count": self.source_count}

    def counts(self):
        return {"files": len(self._entries),
                "avatars": sum(entry.startswith("resources/avatars/") for entry in self._entries),
                "media_available": self.media_available, "media_unavailable": self.media_unavailable}
