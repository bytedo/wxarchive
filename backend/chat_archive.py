"""Standalone, version-bound chat exports with recoverable no-clobber publication."""
from __future__ import annotations

import base64
from collections import deque
from contextlib import contextmanager
import datetime as dt
import hashlib
import html
import io
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import threading
import warnings
import uuid

from PIL import Image, UnidentifiedImageError

from asset_minify import minify_css, minify_js
from brand_assets import brand_logo, favicon_link
from chat_export import readable_record
from chat_archive_cards import CARD_CSS, CARD_SCRIPT, card_body, card_for_record, card_html, reading_assets
from chat_archive_formats import FORMAT_FILENAMES, write_format
from chat_archive_resources import (
    RECORD_STREAM, RESOURCE_INDEX, ResourceError, ResourceMaterializer,
    inspect_resources, read_resource_index, resource_path,
)
from page_assets import TOKENS_CSS
from sns_snapshot import SnapshotCancelled, check_cancel


TIMEZONE = dt.timezone(dt.timedelta(hours=8))
PAGE_SIZE = 100
# 超过此阈值的超大会话仅在 <noscript> 中输出最新若干条，避免万条会话双份体积膨胀
NOSCRIPT_MESSAGE_LIMIT = 500
MARKER = "owner.json"
PRODUCT_MARKER = ".chat-export-product.json"
STAGE_PREFIX = ".chat-export-stage-"
STAGE_PATTERN = re.compile(r"\.chat-export-stage-([0-9a-f]{32})")
DEVICE_PATTERN = re.compile(r"^(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\.|$)", re.I)
FORMAT_VERSION = 1


class ArchiveError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


def _product_inventory(product, journal, resources, *, complete=False, cancel=None):
    """Accept only this transaction's exact files and verified resource tree."""
    allowed = {PRODUCT_MARKER, *(entry["stage"] for entry in journal["files"])}
    if journal.get("resource_layout") == 1:
        allowed.add("resources")
    for child in product.iterdir():
        check_cancel(cancel)
        info = child.lstat()
        if (child.name not in allowed or child.resolve() != child
                or getattr(info, "st_file_attributes", 0) & 0x400
                or (not stat.S_ISDIR(info.st_mode) if child.name == "resources" else
                    not stat.S_ISREG(info.st_mode) or info.st_nlink != 1)):
            raise ResourceError("会话目录含未知内容或外部引用，已保留现场。")
    if complete:
        if not all(_checked_child(product, entry["name"]).is_file() for entry in journal["files"]):
            raise ResourceError("会话文件缺失，已保留现场。")
    return inspect_resources(product, resources, complete=complete, cancel=cancel)


def _product_marker(journal):
    marker = {"kind": "chat-conversation-product", "token": journal["token"], "files": journal["files"]}
    if journal.get("resource_layout") == 1:
        marker["resources"] = journal["resources"]
    return marker


@contextmanager
def workspace():
    with tempfile.TemporaryDirectory(prefix="chat-archive-中文-") as temporary:
        yield temporary


def _safe_error(error):
    if isinstance(error, ArchiveError):
        return {"code": error.code, "message": error.message}
    if isinstance(error, ResourceError):
        return {"code": error.code, "message": str(error)}
    if isinstance(error, PermissionError):
        return {"code": "permission_denied", "message": "保存被拒绝，请检查文件占用和目录权限。"}
    if isinstance(error, OSError) and (error.errno == 28 or getattr(error, "winerror", None) == 112):
        return {"code": "disk_full", "message": "保存位置空间不足，已完成的会话文件仍保留。"}
    return {"code": "chat_export_failed", "message": "此会话未能完整保存；已完成的会话文件仍保留。"}


def _json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _script_json(value):
    return _json(value).replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


def _export_time(value):
    try:
        moment = dt.datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str) else value
        if not isinstance(moment, dt.datetime) or moment.tzinfo is None or moment.utcoffset() is None:
            raise ValueError
        return moment.astimezone(TIMEZONE)
    except (ValueError, TypeError, OverflowError):
        raise ArchiveError("invalid_export_time", "导出时间需要包含有效时区。") from None


def safe_basename(name, exported_at):
    moment = _export_time(exported_at)
    title = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', "_", str(name or "会话"))
    title = title.strip().rstrip(". ") or "会话"
    if DEVICE_PATTERN.match(title):
        title = "_" + title
    encoded = title.encode("utf-16-le", "replace")[:160]
    title = encoded.decode("utf-16-le", "ignore").rstrip(". ") or "会话"
    return title + "_" + moment.strftime("%Y-%m-%d_%H-%M-%S")


def _checked_child(root, name):
    if not isinstance(name, str) or not name or Path(name).name != name or name in {".", ".."}:
        raise ArchiveError("unsafe_export_path", "导出文件路径无效。")
    path = root / name
    if path.resolve() != path or path.parent != root:
        raise ArchiveError("unsafe_export_path", "导出目录含外部引用，已保留现有文件。")
    return path


def _write_marker(stage, value):
    temporary = _checked_child(stage, MARKER + ".tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as stream:
        stream.write(_json(value))
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, _checked_child(stage, MARKER))


@contextmanager
def _output_lock(root):
    lock_path = _checked_child(root, ".chat-export.lock")
    descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    locked = False
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ArchiveError("unsafe_export_path", "导出锁文件无效。")
        if os.fstat(descriptor).st_size == 0:
            os.write(descriptor, b"0")
        os.lseek(descriptor, 0, os.SEEK_SET)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except OSError:
            raise ArchiveError("export_busy", "此目录正在保存其他会话，请稍后重试。") from None
        yield
    finally:
        if locked:
            os.lseek(descriptor, 0, os.SEEK_SET)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


def _read_journal(root, stage):
    match = STAGE_PATTERN.fullmatch(stage.name)
    if not match or stage.parent != root or stage.resolve() != stage:
        raise ArchiveError("export_recovery_required", "导出准备目录无法安全恢复，已保留现场。")
    try:
        journal = json.loads(_checked_child(stage, MARKER).read_text(encoding="utf-8"))
        if (journal.get("kind") != "chat-conversation-export" or journal.get("token") != match[1]
                or journal.get("state") not in {"building", "prepared", "committed"}
                or not isinstance(journal.get("files"), list) or not 1 <= len(journal["files"]) <= len(FORMAT_FILENAMES)):
            raise ValueError
        if journal.get("layout") == "directory":
            target = _checked_child(root, journal["name"])
            if not target.name.startswith("聊天记录_") or journal.get("product") != "payload":
                raise ValueError
            formats = set()
            for entry in journal["files"]:
                extension = entry["format"]
                name = FORMAT_FILENAMES.get(extension)
                if name is None or extension in formats or entry["stage"] != name or entry["name"] != name:
                    raise ValueError
                formats.add(extension)
            product = _checked_child(stage, "payload")
            resources = read_resource_index(stage, journal)
            allowed_stage = {MARKER, MARKER + ".tmp", "payload"}
            if journal.get("resource_layout") == 1:
                allowed_stage.update((RESOURCE_INDEX, RECORD_STREAM))
            if any(child.name not in allowed_stage or child.resolve() != child
                   or (not child.is_dir() if child.name == "payload" else not child.is_file()) for child in stage.iterdir()):
                raise ValueError
            for child in stage.iterdir():
                info = child.lstat()
                if (getattr(info, "st_file_attributes", 0) & 0x400
                        or child.name != "payload" and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1)):
                    raise ValueError
            if product.exists():
                _product_inventory(product, journal, resources)
            return journal
        if journal.get("layout") is not None:
            raise ValueError
        if len(journal["files"]) > 2:
            raise ValueError
        formats = set()
        basenames = set()
        for entry in journal["files"]:
            extension = entry["format"]
            if extension not in {"html", "json"} or extension in formats or entry["stage"] != "archive." + extension:
                raise ValueError
            formats.add(extension)
            target = _checked_child(root, entry["name"])
            _checked_child(stage, entry["stage"])
            if target.suffix != "." + extension or target.name.startswith("."):
                raise ValueError
            basenames.add(target.stem)
        if len(basenames) != 1:
            raise ValueError
        allowed = {MARKER, MARKER + ".tmp", *(entry["stage"] for entry in journal["files"])}
        if any(child.name not in allowed or child.resolve() != child or not child.is_file() for child in stage.iterdir()):
            raise ValueError
        return journal
    except (OSError, ValueError, TypeError, KeyError, AttributeError, ResourceError):
        raise ArchiveError("export_recovery_required", "导出准备目录无法安全恢复，已保留现场。") from None


def _cleanup_stage(root, stage, *, rollback):
    journal = _read_journal(root, stage)
    if journal.get("layout") == "directory":
        product = _checked_child(stage, "payload")
        target = _checked_child(root, journal["name"])
        if rollback and journal["state"] == "prepared" and target.exists():
            if _owned_product(target, journal):
                _remove_product(target, journal)
            elif not product.exists():
                raise ArchiveError("export_recovery_required", "已发布会话目录发生变化，已保留现场。")
        if product.exists():
            _remove_product(product, journal, resources=read_resource_index(stage, journal))
        if journal.get("resource_layout") == 1:
            for temporary in (RESOURCE_INDEX, RECORD_STREAM):
                _checked_child(stage, temporary).unlink(missing_ok=True)
        _checked_child(stage, MARKER + ".tmp").unlink(missing_ok=True)
        _checked_child(stage, MARKER).unlink()
        stage.rmdir()
        return
    if rollback and journal["state"] == "prepared":
        for entry in journal["files"]:
            source, target = _checked_child(stage, entry["stage"]), _checked_child(root, entry["name"])
            if target.exists() and source.exists() and os.path.samefile(source, target):
                target.unlink()
    for entry in journal["files"]:
        _checked_child(stage, entry["stage"]).unlink(missing_ok=True)
    _checked_child(stage, MARKER + ".tmp").unlink(missing_ok=True)
    _checked_child(stage, MARKER).unlink()
    stage.rmdir()


def _recover(root):
    for stage in sorted(root.glob(STAGE_PREFIX + "*")):
        if not STAGE_PATTERN.fullmatch(stage.name):
            continue
        journal = _read_journal(root, stage)
        _cleanup_stage(root, stage, rollback=journal["state"] != "committed")


def _available_basename(root, title, exported_at):
    initial = "聊天记录_" + safe_basename(title, exported_at)
    existing = {child.name.casefold() for child in root.iterdir()}
    for ordinal in range(1, 100001):
        candidate = initial if ordinal == 1 else f"{initial}_{ordinal:02d}"
        if candidate.casefold() not in existing:
            return candidate
    raise ArchiveError("filename_conflict", "同名会话目录过多，请选择其他保存目录。")


def _owned_product(product, journal):
    """Only roll back this transaction's exact, unchanged published directory."""
    try:
        marker = json.loads(_checked_child(product, PRODUCT_MARKER).read_text(encoding="utf-8"))
        if marker != _product_marker(journal):
            return False
        _product_inventory(product, journal, journal.get("resources", []), complete=True)
        return all(_checked_child(product, entry["name"]).stat().st_size == entry["byte_length"]
                   and _file_hash(_checked_child(product, entry["name"])) == entry["sha256"] for entry in journal["files"])
    except (OSError, ValueError, KeyError, TypeError, ArchiveError, ResourceError):
        return False


def _remove_product(product, journal, *, resources=None):
    resources = journal.get("resources", []) if resources is None else resources
    try:
        directories = _product_inventory(product, journal, resources)
        # Every absolute path has been checked within the marked product tree;
        # removals use the finite inventory and never a recursive wildcard.
        for entry in resources:
            resource_path(product, entry["path"]).unlink()
        for directory in reversed(directories):
            directory.rmdir()
        for entry in journal["files"]:
            _checked_child(product, entry["stage"]).unlink(missing_ok=True)
        _checked_child(product, PRODUCT_MARKER).unlink(missing_ok=True)
        product.rmdir()
    except ResourceError as error:
        raise ArchiveError(error.code, str(error)) from None


def _validate_assets(assets, cancel):
    if not isinstance(assets, dict):
        raise ArchiveError("invalid_avatar", "会话头像资料无效，请重新读取缓存。")
    allowed_formats = {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp", "GIF": "image/gif"}
    for asset_id, asset in assets.items():
        check_cancel(cancel)
        try:
            if not isinstance(asset, dict) or asset.get("id", asset_id) != asset_id:
                raise ValueError
            data_uri, mime_type = asset["data_uri"], asset["mime_type"]
            if mime_type not in allowed_formats.values() or not data_uri.startswith(f"data:{mime_type};base64,"):
                raise ValueError
            image_bytes = base64.b64decode(data_uri.split(",", 1)[1], validate=True)
            if not 0 < len(image_bytes) <= 5_000_000 or len(image_bytes) != asset["byte_length"]:
                raise ValueError
            if hashlib.sha256(image_bytes).hexdigest() != asset["sha256"]:
                raise ValueError
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                with Image.open(io.BytesIO(image_bytes)) as image:
                    if (allowed_formats.get(image.format) != mime_type or not 0 < image.width <= 4096
                            or not 0 < image.height <= 4096 or image.width != asset["width"] or image.height != asset["height"]):
                        raise ValueError
                    image.verify()
                with Image.open(io.BytesIO(image_bytes)) as image:
                    image.load()
        except (KeyError, TypeError, ValueError, OSError, UnidentifiedImageError,
                Image.DecompressionBombError, Image.DecompressionBombWarning):
            raise ArchiveError("invalid_avatar", "会话头像未通过完整性校验，请重新读取缓存。") from None


def _public_metadata(source, account, cache, exported_at):
    original = source.get("conversation") or {}
    conversation = {key: original[key] for key in (
        "id", "username", "source_username", "title", "display_name", "is_group", "kind",
        "message_count", "full_message_count", "first_time", "last_time", "decode_errors") if key in original}
    conversation.update(source.get("conversation_profile") or {})
    conversation.setdefault("source_username", conversation.get("username"))
    conversation.setdefault("display_name", conversation.get("title") or "会话")
    original_scope = (source.get("conversation_profile") or {}).get("participants_scope")
    allowed_scopes = {"record_senders_account_and_peer", "record_senders_and_account", "record_senders_and_peer"}
    if original_scope is not None and original_scope not in allowed_scopes:
        raise ArchiveError("invalid_participants", "会话人物范围标记无效，请重新读取缓存。")
    conversation["participants_scope"] = original_scope if original_scope else (
        "record_senders_and_account" if conversation.get("is_group") else "record_senders_account_and_peer")
    public_account = {key: account[key] for key in ("id", "account_id", "source_username", "title", "display_name", "synthetic") if key in account}
    profile = source.get("account_profile")
    if profile is not None:
        if not isinstance(profile, dict) or not profile.get("source_username"):
            raise ArchiveError("invalid_participants", "会话人物身份无效，请重新读取缓存。")
        public_account.update(profile)
    public_cache = {key: cache[key] for key in (
        "revision", "cache_revision", "account_id", "source_generation", "read_at", "captured_at",
        "capture_started_at", "capture_finished_at", "source_status", "sources", "synthetic",
        "account_identity_status") if key in cache}
    return {"format_version": FORMAT_VERSION, "record_schema_version": 1, "timezone": "+08:00",
            "account": public_account, "conversation": conversation, "cache": public_cache,
            "read_at": cache.get("read_at"), "exported_at": _export_time(exported_at).isoformat(timespec="seconds"),
            "record_scope": source.get("record_scope", "all"),
            "date_from": source.get("date_from"), "date_to": source.get("date_to"),
            "synthetic": bool(cache.get("synthetic") or account.get("synthetic")),
            "participants": source.get("participants") or [], "assets": source.get("assets") or {},
            "notes": ["头像、昵称及成员资料来自本次本机缓存，并不代表消息当日的历史状态。",
                      "媒体只包含本次导出成功恢复的文件；缺失或不可用项以占位说明显示。",
                      "阅读与查找使用 content_text，content_fields 保存可解析细节；content 保留微信原始解码文本。"]}


def _validate_metadata(metadata, cancel):
    _validate_assets(metadata["assets"], cancel)
    identities = set()
    for participant in metadata["participants"]:
        username = participant.get("source_username")
        if not isinstance(username, str) or not username or username in identities:
            raise ArchiveError("invalid_participants", "会话人物身份无效，请重新读取缓存。")
        identities.add(username)
    for person in [metadata["account"], metadata["conversation"], *metadata["participants"]]:
        avatar = person.get("avatar") or {}
        if avatar.get("asset_id") is not None and avatar["asset_id"] not in metadata["assets"]:
            raise ArchiveError("missing_avatar_asset", "会话头像引用不完整，请重新读取缓存。")


def _entries(source, cancel):
    iterator = source.get("iter_messages")
    if not callable(iterator):
        raise ArchiveError("invalid_source", "会话缓存不能读取，请重新准备缓存。")
    for expected_index, entry in enumerate(iterator(cancel=cancel)):
        check_cancel(cancel)
        if (not isinstance(entry, dict) or not isinstance(entry.get("record"), dict)
                or not isinstance(entry.get("message_id"), str) or not entry["message_id"]
                or type(entry.get("record_index")) is not int or entry["record_index"] != expected_index
                or "source_record_index" in entry and (
                    type(entry["source_record_index"]) is not int or entry["source_record_index"] < 0)):
            raise ArchiveError("invalid_record", "会话消息索引不完整，请重新读取缓存。")
        record = entry["record"]
        for field in ("server_id", "sort_seq", "local_type"):
            if not isinstance(record.get(field), str):
                raise ArchiveError("invalid_record", "会话消息编号格式无效，请重新读取缓存。")
        if not isinstance(record.get("content"), str) or not isinstance(record.get("sender_username"), str):
            raise ArchiveError("invalid_record", "会话消息字段无效，请重新读取缓存。")
        yield {**entry, "record": readable_record(record)}


def _signature_update(digest, entry):
    encoded = _json(entry).encode("utf-8")
    digest.update(len(encoded).to_bytes(8, "big"))
    digest.update(encoded)


def _display(entry, metadata, people=None):
    record = entry["record"]
    username = record["sender_username"]
    base_type = record.get("base_type")
    person = (people.get(username) if people is not None else
              next((value for value in metadata["participants"] if value["source_username"] == username), None))
    direction = "system" if base_type in (10000, 10002) else (
        "outgoing" if person and person.get("is_self") is True else
        "incoming" if person and person.get("is_self") is False else "unknown")
    avatar = (person or {}).get("avatar") or {}
    result = {"record_index": entry["record_index"], "message_id": entry["message_id"],
            "sender_username": username, "avatar_asset_id": avatar.get("asset_id"), "direction": direction,
            "content_text": record["content_text"], "content_format": record["content_format"],
            "content_parse_status": record["content_parse_status"], "content_fields": record["content_fields"]}
    if "media_assets" in record:
        result["media_assets"] = record["media_assets"]
    if "source_record_index" in entry:
        result["source_record_index"] = entry["source_record_index"]
    return result


def _write_json(path, source, metadata, cancel):
    digest, count, decode_errors = hashlib.sha256(), 0, 0
    people = {person["source_username"]: person for person in metadata["participants"]}
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(_json(metadata)[:-1] + ',"messages":[')
        for entry in _entries(source, cancel):
            if count:
                stream.write(",")
            stream.write(_json(entry["record"]))
            _signature_update(digest, entry)
            count += 1
            decode_errors += entry["record"].get("parse_status") == "error"
        stream.write('],"display_messages":[')
        second_digest, second_count = hashlib.sha256(), 0
        for entry in _entries(source, cancel):
            if second_count:
                stream.write(",")
            stream.write(_json(_display(entry, metadata, people)))
            _signature_update(second_digest, entry)
            second_count += 1
        if second_count != count or second_digest.digest() != digest.digest():
            raise ArchiveError("cache_changed", "会话缓存发生变化，本组文件未发布。")
        stream.write("]}\n")
        stream.flush()
        os.fsync(stream.fileno())
    return count, digest.hexdigest(), decode_errors


CSS = """
/* 微信归档 · 聊天记录离线阅读器样式（优化微信绿气泡 + Apple 极简双主题） */
:root{--color-paper:var(--color-chat-paper);--color-panel:var(--color-chat-panel);--color-glass:var(--color-chat-glass);--color-ink:var(--color-chat-ink);--color-secondary:var(--color-chat-secondary);--color-soft:var(--color-chat-soft);--color-border:var(--color-chat-border);--color-rule:var(--color-chat-rule);--color-control-border:var(--color-chat-control-border);--color-hover:var(--color-chat-hover);--color-pressed:var(--color-chat-pressed);--color-bubble:var(--color-chat-bubble);--color-avatar:var(--color-chat-avatar);--color-avatar-ink:var(--color-chat-avatar-ink)}
*,*::before,*::after{box-sizing:border-box}
html{height:100%;overflow-wrap:anywhere;overflow-x:clip}
body{height:100%;overflow-x:clip;margin:0;background:var(--color-paper);color:var(--color-ink);font:400 14.75px/1.6 var(--font-body);-webkit-font-smoothing:antialiased;text-rendering:optimizeLegibility;display:grid;grid-template-rows:auto minmax(0,1fr)}
button,input,select{font:inherit;color:inherit;max-width:100%}
button,summary{cursor:pointer;-webkit-tap-highlight-color:transparent}
button{white-space:nowrap}
button,input,select{border:1px solid var(--color-rule);border-radius:10px;background:var(--color-panel);padding:5px 11px;min-height:32px;font-size:13px;transition:background var(--dur-short) var(--ease-out),border-color var(--dur-short) var(--ease-out),color var(--dur-short) var(--ease-out),box-shadow var(--dur-short) var(--ease-out)}
button:hover:not(:disabled){background:var(--color-hover)}
button:active:not(:disabled){background:var(--color-pressed)}
button:disabled{opacity:.42;cursor:default}
:focus-visible{outline:2px solid var(--color-focus);outline-offset:2px}
a{color:var(--color-link)}
[hidden]{display:none!important}
svg.ui-ico{width:15px;height:15px;display:block;flex:none;fill:none;stroke:currentColor;stroke-width:1.75;stroke-linecap:round;stroke-linejoin:round}
mark.hl{background:var(--color-highlight);color:var(--color-highlight-ink);border-radius:4px;padding:0 2px}

/* 顶部毛玻璃导航与紧凑筛选栏 */
.topbar{position:relative;z-index:20;background:var(--color-glass);border-bottom:1px solid var(--color-rule);-webkit-backdrop-filter:blur(20px) saturate(180%);backdrop-filter:blur(20px) saturate(180%)}
.topbar-inner{max-width:980px;margin:auto;padding:12px 24px 10px}
.heading{display:flex;gap:12px;align-items:center;justify-content:space-between;min-width:0}
.head-title{display:flex;gap:11px;align-items:center;min-width:0;flex:1}
.head-title>.avatar{width:40px;height:40px;border-radius:11px}
.title-copy{min-width:0}
.brand-row{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-top:2px}
.brand-label{display:inline-flex;gap:4px;align-items:center;font-size:11.5px;color:var(--color-tertiary)}
.brand-label .brand-logo{width:13px;height:13px}
h1{font-size:17px;font-weight:600;font-style:normal;letter-spacing:-.015em;line-height:1.3;margin:0;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.count{flex:none;display:inline-flex;align-items:center;padding:1px 8px;border-radius:999px;background:var(--color-soft);color:var(--color-secondary);font-size:11.5px;font-variant-numeric:tabular-nums;white-space:nowrap}
.head-actions{display:flex;align-items:center;gap:6px;flex:none}
.icon-btn{display:inline-flex;align-items:center;justify-content:center;gap:5px;min-height:32px;padding:0 10px;border-radius:9px;background:var(--color-panel);color:var(--color-secondary);font-size:12.5px;font-weight:500}
.icon-btn:hover{color:var(--color-ink)}
.theme-sun{display:none}
:root[data-theme="dark"] .theme-sun{display:block}
:root[data-theme="dark"] .theme-moon{display:none}
@media(prefers-color-scheme:dark){:root:not([data-theme="light"]) .theme-sun{display:block}:root:not([data-theme="light"]) .theme-moon{display:none}}

/* 工具行：胶囊搜索 + 类型筛选 + 弹出浮层 */
.tools{display:flex;flex-wrap:wrap;gap:6px 8px;align-items:center;padding-top:10px}
.search-wrap{display:flex;align-items:center;gap:6px;flex:1 1 220px;min-width:0;max-width:340px;height:34px;padding:0 6px 0 10px;border-radius:10px;background:var(--color-soft);border:1px solid transparent;transition:background var(--dur-short) var(--ease-out),border-color var(--dur-short) var(--ease-out),box-shadow var(--dur-short) var(--ease-out)}
.search-wrap:focus-within{background:var(--color-panel);border-color:var(--color-focus);box-shadow:0 0 0 3px var(--color-link-soft)}
.search-wrap .ui-ico{color:var(--color-tertiary)}
.search-label{display:flex;flex:1;min-width:0}
.search-label input{width:100%;min-width:0;min-height:30px;padding:0;border:0;background:transparent;font-size:13px;outline:none}
.search-label input::placeholder{color:var(--color-tertiary)}
.search-submit{min-height:24px;padding:0 9px;border:0;border-radius:7px;background:var(--color-panel);color:var(--color-ink);font-size:12px;font-weight:500;box-shadow:var(--shadow-xs)}
.match-nav{display:inline-flex;align-items:center;gap:4px}
.match-nav button{min-height:32px;padding:0 9px;font-size:12px;border-radius:9px}
.light-button{border-color:transparent;background:transparent;color:var(--color-secondary)}
.light-button:hover:not(:disabled){color:var(--color-ink);background:var(--color-hover)}

.type-pills{display:inline-flex;align-items:center;gap:2px;padding:2px;border-radius:10px;background:var(--color-soft);overflow-x:auto;max-width:100%;scrollbar-width:none}
.type-pills::-webkit-scrollbar{display:none}
.type-pill{min-height:28px;padding:0 9px;border:0;border-radius:8px;background:transparent;color:var(--color-secondary);font-size:12px;font-weight:500}
.type-pill:hover{color:var(--color-ink);background:var(--color-hover)}
.type-pill[aria-pressed="true"]{background:var(--color-panel);color:var(--color-ink);font-weight:600;box-shadow:var(--shadow-xs)}

.popover-row{display:flex;flex-wrap:wrap;align-items:center;gap:6px;margin-left:auto}
.month-jump{min-height:32px;padding:0 8px;border-radius:9px;background:var(--color-panel);color:var(--color-secondary);font-size:12.5px}
.month-jump:hover{color:var(--color-ink);border-color:var(--color-border)}

/* 弹出浮层（复用了语义 details，不再撑高顶栏） */
.range-settings,.display-settings,.member-settings{position:relative;font-size:12.5px;color:var(--color-secondary)}
.range-settings>summary,.display-settings>summary,.member-settings>summary{display:inline-flex;align-items:center;gap:5px;min-height:32px;padding:0 10px;border:1px solid var(--color-rule);border-radius:9px;background:var(--color-panel);color:var(--color-secondary);font-weight:500;list-style:none;white-space:nowrap;transition:background var(--dur-short) var(--ease-out),color var(--dur-short) var(--ease-out),border-color var(--dur-short) var(--ease-out)}
.range-settings>summary::-webkit-details-marker,.display-settings>summary::-webkit-details-marker,.member-settings>summary::-webkit-details-marker{display:none}
.range-settings>summary:hover,.display-settings>summary:hover,.member-settings>summary:hover{background:var(--color-hover);color:var(--color-ink)}
.range-settings[open]>summary,.display-settings[open]>summary,.member-settings[open]>summary{background:var(--color-active);border-color:var(--color-active);color:var(--color-selected-text)}
.popover-panel{position:absolute;top:calc(100% + 8px);right:0;z-index:30;min-width:290px;max-width:min(360px,calc(100vw - 32px));padding:14px;border-radius:14px;background:var(--color-panel);border:1px solid var(--color-rule);box-shadow:var(--shadow-float);color:var(--color-ink)}
.popover-title{font-size:12px;font-weight:600;color:var(--color-secondary);margin:0 0 10px}
.popover-sep{height:1px;background:var(--color-rule);margin:10px 0}
.date-label{display:flex;align-items:center;justify-content:space-between;gap:8px;font-size:12.5px;color:var(--color-secondary)}
.date-label input,.range-controls input{width:154px;min-width:0;min-height:34px;font-size:12.5px;background:var(--color-soft);border-color:transparent}
.date-label input:focus,.range-controls input:focus{background:var(--color-panel);border-color:var(--color-focus)}
.range-controls{display:flex;flex-direction:column;gap:8px}
.range-controls label{display:flex;align-items:center;justify-content:space-between;gap:8px;font-size:12.5px;color:var(--color-secondary)}
.range-actions{display:flex;align-items:center;justify-content:flex-end;gap:6px;margin-top:4px}
.btn-primary{background:var(--color-accent);border-color:var(--color-accent);color:var(--color-on-accent);font-weight:500}
.btn-primary:hover:not(:disabled){background:var(--color-accent-hover);border-color:var(--color-accent-hover)}
.range-error{margin:2px 0 0;min-height:0;font-size:12px;color:var(--color-danger)}
.range-controls [aria-invalid="true"]{border-color:var(--color-danger)}
.range-state{margin:8px 0 0;padding:5px 10px;border-radius:8px;background:var(--color-soft);font-size:12px;color:var(--color-secondary)}
.self-picker{display:flex;flex-direction:column;gap:8px;font-size:12.5px;color:var(--color-secondary)}
.self-picker select,.member-picker select{width:100%;min-height:34px;background:var(--color-soft);border-color:transparent}
.self-picker-row{display:flex;align-items:center;justify-content:space-between;gap:8px}
.self-state{font-size:12px;color:var(--color-tertiary)}

/* 主阅读区 */
main{min-height:0;display:grid;grid-template-rows:auto minmax(0,1fr) auto}
.search-state{padding:6px 24px;margin:0;border-bottom:1px solid var(--color-rule);background:var(--color-surface);font-size:12.5px;color:var(--color-secondary);text-align:center}
.chat-scroll{grid-row:2;min-height:0;overflow-y:auto;overflow-x:clip;overscroll-behavior:contain;scrollbar-gutter:stable;overflow-anchor:none}
.message-stream,.noscript-stream{max-width:860px;padding:18px 24px 32px;margin:auto;min-height:100%}

/* 日期时间胶囊 */
.date{display:table;margin:22px auto 14px;padding:3px 12px;border-radius:999px;background:var(--color-soft);color:var(--color-secondary);font-size:11.5px;font-weight:500;font-variant-numeric:tabular-nums}

/* 消息行与连续消息聚合 */
.message{display:flex;gap:10px;align-items:flex-start;margin:14px 0 0;scroll-margin-top:24px}
.message.grouped{margin-top:4px}
.message.grouped>.avatar{visibility:hidden}
.message.grouped .sender{display:none}
.message.outgoing{flex-direction:row-reverse}
.message.outgoing .sender{text-align:right;justify-content:flex-end}
.message.outgoing .message-body{align-items:flex-end}
.message-body{display:flex;flex-direction:column;align-items:flex-start;min-width:0;max-width:min(74%,580px)}
.sender{display:flex;align-items:baseline;gap:7px;margin:0 0 4px;padding-inline:2px;font-size:12px;font-weight:500;color:var(--color-secondary);line-height:1.35}
.stamp{font-size:11px;font-weight:400;color:var(--color-tertiary);white-space:nowrap;font-variant-numeric:tabular-nums}
.avatar{width:38px;height:38px;border-radius:9px;object-fit:cover;flex:none;border:1px solid var(--color-rule)}
.placeholder{display:flex;align-items:center;justify-content:center;background:var(--color-avatar);color:var(--color-avatar-ink);font-size:14px;font-weight:500}
.placeholder[data-tone="0"]{background:var(--av-0-bg);color:var(--av-0-ink)}
.placeholder[data-tone="1"]{background:var(--av-1-bg);color:var(--av-1-ink)}
.placeholder[data-tone="2"]{background:var(--av-2-bg);color:var(--av-2-ink)}
.placeholder[data-tone="3"]{background:var(--av-3-bg);color:var(--av-3-ink)}
.placeholder[data-tone="4"]{background:var(--av-4-bg);color:var(--av-4-ink)}

/* 精致微信风气泡（优化柔和绿 + 纯净白/深石墨） */
.bubble{position:relative;display:inline-block;background:var(--color-chat-bubble-in);color:var(--color-chat-bubble-in-ink);padding:10px 14px;border-radius:6px 16px 16px 16px;white-space:pre-wrap;overflow-wrap:anywhere;border:1px solid var(--color-chat-bubble-in-border);box-shadow:var(--shadow-bubble);text-align:left;line-height:1.6}
.message.grouped .bubble{border-radius:14px 16px 16px 14px}
.outgoing .bubble{background:var(--color-chat-bubble);color:var(--color-chat-bubble-ink);border-color:var(--color-chat-bubble-border);border-radius:16px 6px 16px 16px}
.outgoing.grouped .bubble{border-radius:16px 14px 14px 16px}
.message.match-focus .bubble,.message.match-focus .message-card{box-shadow:0 0 0 2px var(--color-focus),var(--shadow-bubble)}

/* 富媒体与附件 */
.media-stack{display:flex;flex-direction:column;align-items:flex-start;gap:6px;min-width:0;max-width:100%}
.bubble+.media-stack,.message-card+.media-stack{margin-top:6px}
.outgoing .media-stack{align-items:flex-end}
.media{display:block;max-width:min(320px,100%);border-radius:13px;min-width:0}
img.media{height:auto;max-height:340px;object-fit:contain;background:var(--color-soft);border:1px solid var(--color-rule);transition:transform 220ms var(--ease-out)}
.media-open{padding:0;border:0;border-radius:13px;min-height:0;background:transparent;max-width:100%;display:block;overflow:hidden;cursor:zoom-in}
.media-open:hover img.media{transform:scale(1.02)}
.voice-card{display:flex;align-items:center;gap:8px;padding:6px 10px;border-radius:13px;background:var(--color-panel);border:1px solid var(--color-rule);box-shadow:var(--shadow-bubble);max-width:100%}
.outgoing .voice-card{background:var(--color-chat-bubble);border-color:var(--color-chat-bubble-border)}
audio.media{width:248px;max-width:100%;height:34px;border-radius:8px}
video.media{width:320px;max-width:100%;height:auto;background:#0d0d0f;border:1px solid var(--color-rule)}
.media-file{display:inline-flex;align-items:center;gap:10px;max-width:min(340px,100%);padding:11px 14px;background:var(--color-panel);border:1px solid var(--color-rule);border-radius:12px;color:var(--color-ink);font-size:13.5px;font-weight:500;text-decoration:none;box-shadow:var(--shadow-bubble);overflow-wrap:anywhere}
.media-file:hover{background:var(--color-hover);border-color:var(--color-border)}
.media-file::before{content:'';width:18px;height:22px;flex:none;border-radius:3px;border:1.5px solid var(--color-secondary);background:linear-gradient(135deg,transparent 56%,var(--color-soft) 56%);position:relative;box-sizing:border-box;opacity:.75}
.media-placeholder,.media-note{margin:0;padding:7px 11px;background:var(--color-soft);border-radius:10px;color:var(--color-secondary);font-size:12px;overflow-wrap:anywhere}

/* 系统消息 */
.system{display:block;text-align:center;color:var(--color-tertiary);font-size:12px;margin:16px 0}
.system .message-body{max-width:100%;align-items:center}
.system .bubble{background:transparent;border:0;box-shadow:none;padding:2px 10px;color:var(--color-tertiary);text-align:center;font-size:12px}
.system .sender,.system>.avatar,.system .media-stack{display:none}

/* 底栏状态 */
.archive-footer{grid-row:3;padding:6px 24px 8px;background:var(--color-paper);border-top:1px solid var(--color-rule)}
.footer-inner{max-width:860px;margin:auto;display:flex;align-items:center;justify-content:space-between;gap:12px}
.load-state{font-size:12px;color:var(--color-tertiary);margin:0;min-height:18px;font-variant-numeric:tabular-nums}
.empty{text-align:center;color:var(--color-secondary);padding:56px 16px;font-size:14px}

/* 沉浸式毛玻璃图片灯箱 */
.media-dialog{position:fixed;inset:0;width:100%;height:100dvh;max-width:none;max-height:none;margin:0;padding:16px 20px;border:0;background:var(--color-viewer);color:var(--color-viewer-text);-webkit-backdrop-filter:blur(22px);backdrop-filter:blur(22px)}
.media-dialog[open]{display:flex;flex-direction:column;gap:10px}
.media-dialog::backdrop{background:var(--color-chat-backdrop)}
.media-dialog-head{display:flex;gap:12px;align-items:center;justify-content:space-between;min-height:38px;flex:none;font-size:13px}
.media-dialog-actions{display:flex;align-items:center;gap:8px}
.media-dialog-actions a,.media-dialog-actions button{border:0;border-radius:999px;background:rgba(255,255,255,.12);color:#fff;min-height:34px;padding:0 13px;font-size:12.5px;text-decoration:none;display:inline-flex;align-items:center}
.media-dialog-actions a:hover,.media-dialog-actions button:hover:not(:disabled){background:rgba(255,255,255,.22)}
.media-dialog-stage{position:relative;flex:1;min-height:0;display:flex;align-items:center;justify-content:center;gap:12px;overflow:hidden}
.media-dialog-nav{border:0;width:40px;height:40px;border-radius:50%;background:rgba(255,255,255,.12);color:#fff;font-size:18px;display:grid;place-items:center;flex:none}
.media-dialog-nav:hover:not(:disabled){background:rgba(255,255,255,.24)}
.media-dialog-view{flex:1;min-width:0;height:100%;display:flex;align-items:center;justify-content:center;overflow:hidden}
.media-dialog img{display:block;max-width:100%;max-height:100%;width:auto;height:auto;object-fit:contain;border-radius:8px;cursor:zoom-in;transition:transform 160ms var(--ease-out)}
.media-dialog img.is-scaled{cursor:zoom-out}

@media(max-width:680px){
  .topbar-inner{padding:10px 14px 8px}
  .btn-text{display:none}
  .search-wrap{max-width:none;flex-basis:100%}
  .popover-row{margin-left:0}
  .popover-panel{left:0;right:auto}
  .message-stream,.noscript-stream{padding:12px 14px 24px}
  .message{gap:8px}
  .message-body{max-width:calc(100% - 48px)}
  .bubble{padding:9px 12px}
  .avatar{width:34px;height:34px;border-radius:9px}
  .archive-footer,.search-state{padding-inline:14px}
  .media-dialog-nav{position:absolute;top:50%;transform:translateY(-50%);z-index:2}
  #preview-prev{left:4px}
  #preview-next{right:4px}
}
@media(max-height:520px){body{height:auto;min-height:100%;grid-template-rows:auto auto}main{grid-template-rows:auto minmax(220px,auto) auto}.chat-scroll{height:max(220px,60vh);min-height:220px}}
@media(prefers-reduced-motion:reduce){*{scroll-behavior:auto!important;transition:none!important}}

/* 打印 / 另存为 PDF 清晰版式 */
@media print{
  :root,:root[data-theme="dark"]{color-scheme:light!important;--color-paper:#fff!important;--color-panel:#fff!important;--color-soft:#f3f4f6!important;--color-ink:#111!important;--color-secondary:#555!important;--color-tertiary:#777!important;--color-chat-bubble:#DDF0E4!important;--color-chat-bubble-ink:#111!important;--color-chat-bubble-in:#F8F9FA!important;--shadow-bubble:none!important}
  html,body{height:auto!important;display:block!important;background:#fff!important}
  .tools,.head-actions,.search-state,.archive-footer,.range-state{display:none!important}
  .topbar{position:static!important;background:#fff!important}
  .chat-scroll{overflow:visible!important;height:auto!important}
  .message-stream{max-width:100%!important;padding:12px 0!important}
  .message{break-inside:avoid;page-break-inside:avoid}
}
""" + CARD_CSS
CSS_MINIFIED = minify_css(CSS)
CHAT_THEME_BOOT_SCRIPT = (
    "<script>try{var t=localStorage.getItem('wechat-archive-chat-theme');"
    "if(t==='dark'||(!t&&matchMedia('(prefers-color-scheme: dark)').matches))"
    "document.documentElement.setAttribute('data-theme','dark');}catch(e){}</script>"
)


def _timestamp(value, *, date_only=False):
    try:
        if value is None or isinstance(value, bool) or value == "" or value == 0:
            return "未知时间"
        return dt.datetime.fromtimestamp(float(value), TIMEZONE).strftime("%Y-%m-%d" if date_only else "%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError, OverflowError, OSError):
        return "未知时间"


AVATAR_STATUS_LABELS = {"available": "已取得", "missing": "未取得", "unavailable": "来源不可用",
                        "invalid": "无法读取", "unknown": "未确认"}
AVATAR_REASON_LABELS = {
    "not_cached": "本机缓存未保存此人的头像",
    "source_missing": "本次缓存未取得头像来源",
    "source_unavailable": "本次头像来源无法读取",
    "ambiguous_identity": "头像来源中有重复的身份记录",
    "invalid_storage": "头像记录格式无法读取",
    "empty_image": "头像记录没有图片数据",
    "image_too_large": "头像图片超过读取大小上限",
    "dimensions_too_large": "头像图片尺寸超过读取上限",
    "image_decode_failed": "头像图片无法解码",
}


def _avatar_reason(avatar):
    return AVATAR_REASON_LABELS.get(avatar.get("reason"),
                                   "来自本机缓存" if avatar.get("status") == "available" else "未取得头像")


_RESOURCE_SOURCE_PATTERN = re.compile(
    r"resources/(?:avatars|images|stickers|voice|videos|files)/[0-9a-f]{64}\.[a-z0-9]{1,10}")


def _asset_source(value):
    """Only publish verified, archive-relative resources; never data or paths."""
    return value if isinstance(value, str) and _RESOURCE_SOURCE_PATTERN.fullmatch(value) else None


def _avatar_tone(name):
    """按发送者显示名稳定映射到 5 组低饱和莫兰迪中性石色。"""
    text = str(name or "?")
    total = 0
    for ch in text:
        total = (total * 31 + ord(ch)) & 0x7FFFFFFF
    return total % 5


def _avatar(person, assets):
    person = person or {}
    avatar = person.get("avatar") or {}
    asset = assets.get(avatar.get("asset_id"))
    source = _asset_source(asset.get("path") if asset else None)
    if source:
        return '<img class="avatar" src="' + html.escape(source, quote=True) + '" alt="">'
    name = str(person.get("display_name") or "?")
    reason = _avatar_reason(avatar)
    return '<span class="avatar placeholder" data-tone="' + str(_avatar_tone(name)) + '" title="' + html.escape(reason, quote=True) + '">' + html.escape(name[:1]) + '</span>'


def _profiles(metadata):
    cards = []
    state_labels = {"not_set": "未设置", "not_found": "未取得", "missing": "未取得", "unavailable": "来源不可用", "not_parsed": "尚未解析", "not_applicable": "不适用"}
    for person in metadata["participants"]:
        fields = []
        for key, label in (("remark", "备注"), ("nickname", "昵称"), ("alias", "微信号"), ("source_username", "来源身份"), ("group_display_name", "群内名称")):
            value = person.get(key)
            if value in (None, ""):
                state = (person.get("field_status") or {}).get(key)
                if isinstance(state, dict):
                    state = state.get("status")
                value = state_labels.get(state, "未取得")
            fields.append('<dt>' + label + '</dt><dd>' + html.escape(str(value)) + '</dd>')
        avatar = person.get("avatar") or {}
        cards.append('<article class="person"><div class="person-head">' + _avatar(person, metadata["assets"]) + '<span class="person-name">' + html.escape(str(person.get("display_name") or person["source_username"])) + '</span></div><dl>' + ''.join(fields) + '</dl><p>头像：' + AVATAR_STATUS_LABELS.get(avatar.get("status"), "未确认") + ' · ' + html.escape(_avatar_reason(avatar)) + '</p><p>资料读取：' + html.escape(str(person.get("observed_at") or "未记录")) + '</p></article>')
    group = metadata["conversation"].get("group")
    group_markup = '<details><summary>群资料与来源状态</summary><pre>' + html.escape(json.dumps(group, ensure_ascii=False, indent=2)) + '</pre></details>' if group else ''
    return '<details class="profile-details"><summary>人物资料与记录说明</summary><p>本会话相关人物；不代表完整群成员或历史成员名单。</p><div class="profile-grid">' + ''.join(cards) + '</div>' + group_markup + '<p class="note">' + html.escape(' '.join(metadata["notes"])) + '</p><details><summary>缓存与导出信息</summary><pre>' + html.escape(json.dumps({"cache": metadata["cache"], "exported_at": metadata["exported_at"]}, ensure_ascii=False, indent=2)) + '</pre></details></details>'


_MEDIA_LABELS = {"image": "图片", "sticker": "表情", "voice": "语音", "video": "视频", "file": "文件"}


def _media_kind(record):
    kind = {2: "image", 3: "image", 34: "voice", 43: "video", 47: "sticker", 62: "video"}.get(record.get("base_type"))
    if record.get("base_type") == 49 and (record.get("content_fields") or {}).get("kind") == "file":
        return "file"
    return kind


def _message_body(record):
    """A media control is already the message; keep only its real caption."""
    structured = card_body(record)
    if structured is not None:
        return structured
    text = str(record.get("content_text") or record.get("summary") or "")
    kind = _media_kind(record)
    if kind:
        lines = text.split("\n")
        label = _MEDIA_LABELS[kind]
        if re.fullmatch(r"\[" + label + r"(?:\s[^\]]*)?\]", lines[0].strip()):
            return "\n".join(lines[1:]).strip()
        if kind == "file" and lines[0].strip() == "[文件] " + str((record.get("content_fields") or {}).get("file_name") or ""):
            return "\n".join(lines[1:]).strip()
        if kind == "file" and text == (record.get("content_fields") or {}).get("file_name"):
            return ""
        if not text:
            return ""
    return text or "（空消息）"


def _html_metadata(metadata, count):
    """HTML carries the reading model, while the optional JSON keeps sources."""
    people, identities, confirmed_self = [], {}, []
    for index, person in enumerate(metadata["participants"]):
        identifier = "person-" + str(index)
        identities[person["source_username"]] = identifier
        if person.get("is_self") is True:
            confirmed_self.append(identifier)
        asset = metadata["assets"].get((person.get("avatar") or {}).get("asset_id")) or {}
        people.append({"id": identifier, "display_name": str(person.get("display_name") or "未知发送者"),
                       "avatar_path": _asset_source(asset.get("path"))})
    # Keep the four existing preference boundaries without embedding account,
    # conversation or cache source identifiers in the exported reader.
    preference = [metadata["account"].get("id") or metadata["account"].get("account_id") or "",
                  metadata["conversation"].get("id") or "",
                  metadata["cache"].get("cache_revision") or metadata["cache"].get("revision") or "",
                  metadata["exported_at"]]
    reading = {"conversation": {"display_name": str(metadata["conversation"]["display_name"]),
                              "is_group": bool(metadata["conversation"].get("is_group"))},
            "participants": people, "preference_key": hashlib.sha256(_json(preference).encode("utf-8")).hexdigest(),
            "self_id": confirmed_self[0] if len(confirmed_self) == 1 and not metadata["conversation"].get("is_group") else None,
            "message_count": count}
    if metadata.get("record_scope") == "range":
        reading.update(record_scope="range", date_from=metadata.get("date_from"), date_to=metadata.get("date_to"),
                       full_message_count=metadata["conversation"].get("full_message_count"))
    return reading, identities


def _html_entry(entry, identities, people):
    record = entry["record"]
    person = people.get(record["sender_username"]) or {}
    reading = {"content_text": record["content_text"], "time": record.get("time"),
               "sender_id": identities.get(record["sender_username"]),
               "sender_name": str(person.get("display_name") or
                                  (record.get("sender") if record.get("sender") != record["sender_username"] else "") or
                                  "未知发送者"),
               "system": record.get("base_type") in (10000, 10002)}
    kind = _media_kind(record)
    if kind:
        reading["media_kind"] = kind
    if record.get("parse_status") == "error":
        reading["parse_status"] = "error"
    if kind == "file" and (record.get("content_fields") or {}).get("file_name"):
        reading["file_name"] = str(record["content_fields"]["file_name"])
    card = card_for_record(record)
    if card:
        reading["card"] = card
    if isinstance(record.get("media_assets"), list):
        reading["media_assets"] = reading_assets([asset for asset in record["media_assets"]
                                                  if isinstance(asset, dict) and "forward_item_path" not in asset])
    return {"record_index": entry["record_index"], "record": reading}


def _message_html(entry, metadata, people=None, *, self_username):
    record = entry["record"]
    person = (people.get(record["sender_username"]) if people is not None else
              next((value for value in metadata["participants"] if value["source_username"] == record["sender_username"]), None))
    name = str((person or {}).get("display_name") or record.get("sender") or "未知发送者")
    if not person and name == record.get("sender_username"):
        name = "未知发送者"
    system = record.get("base_type") in (10000, 10002)
    body = _message_body(record)
    media = _media_html(record)
    card = card_html(card_for_record(record), _media_html)
    stamp = _timestamp(record.get("time"))
    clock = stamp[-8:-3] if stamp != "未知时间" else stamp
    own = bool(self_username and record["sender_username"] == self_username)
    return ('<article class="message ' + ("system" if system else "outgoing" if own else "incoming") + '" data-record-index="'
            + str(entry["record_index"]) + '">' + _avatar(person, metadata["assets"])
            + '<div class="message-body"><p class="sender">' + html.escape(name)
            + '<time class="stamp" title="' + html.escape(stamp, quote=True) + '">' + html.escape(clock)
            + '</time></p>' + ('<div class="bubble">' + html.escape(body) + '</div>' if body else '')
            + card + media + '</div></article>')


def _media_html(record):
    assets = record.get("media_assets")
    if isinstance(assets, list):
        assets = [asset for asset in assets if isinstance(asset, dict) and "forward_item_path" not in asset]
    labels = _MEDIA_LABELS
    if not isinstance(assets, list) or not assets:
        kind = _media_kind(record)
        if kind:
            return '<p class="media-placeholder">' + labels[kind] + '暂不可用</p>'
        return ""
    rendered = []
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        kind = labels.get(asset.get("kind"), "媒体")
        source = _asset_source(asset.get("path")) if asset.get("status") == "available" else None
        if source:
            mime = html.escape(str(asset.get("mime_type") or "application/octet-stream"), quote=True)
            if asset.get("kind") in ("image", "sticker"):
                dimensions = ""
                if asset.get("width") and asset.get("height"):
                    dimensions = ' width="' + html.escape(str(asset["width"]), quote=True) + '" height="' + html.escape(str(asset["height"]), quote=True) + '"'
                rendered.append('<a class="media-open" href="' + source + '" target="_blank" rel="noopener" aria-label="查看' + kind + '"><img class="media" src="' + source + '" alt="' + kind + '"' + dimensions + ' loading="lazy"></a>')
            elif asset.get("kind") == "voice":
                rendered.append('<div class="voice-card"><audio class="media" controls preload="metadata" src="' + source + '" type="' + mime + '"></audio></div>')
            elif asset.get("kind") == "video":
                rendered.append('<video class="media" controls preload="metadata" src="' + source + '"></video>')
            else:
                label = html.escape(str((record.get("content_fields") or {}).get("file_name") or kind), quote=True)
                rendered.append('<a class="media-file" href="' + source + '" download>' + label + '</a>')
        else:
            rendered.append('<p class="media-placeholder">' + html.escape(kind + "暂不可用") + '</p>')
        if source and asset.get("quality") == "thumbnail" and asset.get("full_image_status") != "available":
            rendered.append('<p class="media-note">缩略图</p>')
    if not rendered:
        return '<p class="media-placeholder">媒体暂不可用</p>'
    return '<div class="media-stack">' + ''.join(rendered) + '</div>'


SCRIPT = r"""
(()=>{'use strict';
// 外观主题初始化（跟随系统 + 手动切换持久化）
const THEME_KEY='wechat-archive-chat-theme',rootEl=document.documentElement;
const themeToggle=document.getElementById('theme-toggle'),printBtn=document.getElementById('print-chat');
const prefersDark=()=>window.matchMedia&&window.matchMedia('(prefers-color-scheme: dark)').matches;
const isDarkNow=()=>{const v=rootEl.getAttribute('data-theme');return v==='dark'?true:v==='light'?false:prefersDark();};
try{const saved=localStorage.getItem(THEME_KEY);if(saved==='dark'||saved==='light')rootEl.setAttribute('data-theme',saved);}catch{}
if(themeToggle)themeToggle.addEventListener('click',()=>{const next=isDarkNow()?'light':'dark';rootEl.classList.add('theme-switching');rootEl.setAttribute('data-theme',next);void rootEl.offsetHeight;requestAnimationFrame(()=>rootEl.classList.remove('theme-switching'));try{localStorage.setItem(THEME_KEY,next);}catch{}});
if(printBtn)printBtn.addEventListener('click',()=>window.print());

const metadata=JSON.parse(document.getElementById('archive-metadata').textContent);
const conversation=metadata.conversation||{};
const chunks=Array.from(document.querySelectorAll('script.message-chunk'));
const PAGE=100,MAX_DOM_MESSAGES=300,total=Number(metadata.message_count)||0,chunkCache=new Map();
const messages=document.getElementById('messages'),reader=document.getElementById('chat-scroll'),loadState=document.getElementById('load-state');
const picker=document.getElementById('self-picker'),select=document.getElementById('self-select'),resetSelf=document.getElementById('reset-self'),selfState=document.getElementById('self-state');
const memberSelect=document.getElementById('member-select');
const form=document.getElementById('search-form'),query=document.getElementById('query'),state=document.getElementById('search-state');
const priorMatch=document.getElementById('previous-match'),nextMatch=document.getElementById('next-match'),dateInput=document.getElementById('date'),latest=document.getElementById('latest');
const rangeFrom=document.getElementById('date-from'),rangeTo=document.getElementById('date-to'),rangeApply=document.getElementById('range-apply'),rangeClear=document.getElementById('range-clear'),rangeError=document.getElementById('range-error'),rangeState=document.getElementById('range-state');
const monthJump=document.getElementById('month-jump');
const typePills=Array.from(document.querySelectorAll('.type-pill'));
const popovers=Array.from(document.querySelectorAll('details.range-settings,details.display-settings,details.member-settings'));
const preview=document.getElementById('media-preview'),previewImage=document.getElementById('preview-image'),previewClose=document.getElementById('preview-close');
const previewPrev=document.getElementById('preview-prev'),previewNext=document.getElementById('preview-next'),previewCounter=document.getElementById('preview-counter'),previewDownload=document.getElementById('preview-download');

const people=new Map(metadata.participants.map(person=>[person.id,person]));
const isGroup=Boolean(conversation.is_group);
const storageKey='wechat-archive-self:'+metadata.preference_key;
const defaultSelf=!isGroup&&people.has(metadata.self_id)?metadata.self_id:null;
let selfUsername=defaultSelf,matches=[],matchPosition=-1,activeNeedle='',focusRecordIndex=-1;
let start=0,end=0,inputIntent=null,shifting=false,searchSequence=0;
let viewIndices=null,activeFrom='',activeTo='',activeKind='all',activeMember='',filterSequence=0;
let previewList=[],previewIndex=0,previewScaled=false;

// 浮层互斥与点击空白关闭
popovers.forEach(d=>d.addEventListener('toggle',()=>{if(d.open)popovers.forEach(o=>{if(o!==d)o.open=false;});}));
document.addEventListener('click',event=>{for(const d of popovers){if(d.open&&!d.contains(event.target))d.open=false;}});
document.addEventListener('keydown',event=>{if(event.key==='Escape')popovers.forEach(d=>{d.open=false;});if((event.ctrlKey||event.metaKey)&&event.key.toLocaleLowerCase()==='f'&&!preview.open){event.preventDefault();query.focus();query.select();}});

const node=(tag,text,className)=>{const element=document.createElement(tag);if(text!==undefined)element.textContent=String(text);if(className)element.className=className;return element;};
const localDate=value=>{if(value===null||value===undefined||value===''||value===0||typeof value==='boolean')return null;const valueDate=new Date(Number(value)*1000+28800000);return Number.isNaN(valueDate.getTime())?null:valueDate.toISOString().slice(0,19).replace('T',' ');};
const readable=record=>typeof record.content_text==='string'?record.content_text:record.summary||'';
const mediaLike=record=>Boolean(record.media_kind);
const bodyText=record=>{const structured=cardBody(record);if(structured!==null)return structured;const text=readable(record);if(!mediaLike(record))return text||'（空消息）';const labels={image:'图片',sticker:'表情',voice:'语音',video:'视频',file:'文件'},lines=text.split('\n'),pattern=new RegExp('^\\['+labels[record.media_kind]+'(?:\\s[^\\]]*)?\\]$');if(pattern.test(lines[0].trim())||record.media_kind==='file'&&lines[0].trim()==='[文件] '+(record.file_name||''))return lines.slice(1).join('\n').trim();if(record.media_kind==='file'&&text===record.file_name)return '';return text;};
const safeSource=value=>typeof value==='string'&&/^resources\/(?:avatars|images|stickers|voice|videos|files)\/[0-9a-f]{64}\.[a-z0-9]{1,10}$/.test(value)?value:null;
const identityOf=username=>people.get(username)||null;
const displayName=username=>identityOf(username)?.display_name||'未知发送者';
function getChunk(index){if(chunkCache.has(index)){const value=chunkCache.get(index);chunkCache.delete(index);chunkCache.set(index,value);return value;}const value=JSON.parse(chunks[index].textContent);chunkCache.set(index,value);while(chunkCache.size>3)chunkCache.delete(chunkCache.keys().next().value);return value;}
function getEntry(index){if(index<0||index>=total)return null;return getChunk(Math.floor(index/PAGE))[index%PAGE];}
const viewCount=()=>viewIndices===null?total:viewIndices.length;
const getViewEntry=position=>getEntry(viewIndices===null?position:viewIndices[position]);
function viewPosition(index){if(viewIndices===null)return index;let lo=0,hi=viewIndices.length;while(lo<hi){const mid=(lo+hi)>>>1;if(viewIndices[mid]<index)lo=mid+1;else hi=mid;}return viewIndices[lo]===index?lo:-1;}
function inRange(record,from=activeFrom,to=activeTo){if(!from&&!to)return true;const day=localDate(record.time)?.slice(0,10);return Boolean(day&&(!from||day>=from)&&(!to||day<=to));}
function matchKind(record,kind=activeKind){if(kind==='all')return true;if(kind==='image')return record.media_kind==='image'||record.media_kind==='sticker';if(kind==='video'||kind==='voice'||kind==='file')return record.media_kind===kind;if(kind==='link')return record.card&&['link','mini_program','forward'].includes(record.card.kind);return true;}
function matchMember(record,member=activeMember){return !member||record.sender_id===member;}
function matchAllFilters(record,from=activeFrom,to=activeTo,kind=activeKind,member=activeMember){return inRange(record,from,to)&&matchKind(record,kind)&&matchMember(record,member);}
function avatarTone(text){let h=0;const s=String(text||'?');for(let i=0;i<s.length;i++)h=(h*31+s.charCodeAt(i))|0;return Math.abs(h)%5;}
function avatar(person){const source=safeSource(person?.avatar_path);if(source){const image=node('img',undefined,'avatar');image.alt='';image.src=source;return image;}const name=person?.display_name||'?';const el=node('span',Array.from(name)[0],'avatar placeholder');el.dataset.tone=String(avatarTone(name));return el;}

// 沉浸多图灯箱（支持前后切换、双击与滚轮无级缩放）
let previewScale=1;
function applyPreviewScale(next){previewScale=Math.max(1,Math.min(4,Number(next.toFixed(2))));previewScaled=previewScale>1.05;previewImage.classList.toggle('is-scaled',previewScaled);previewImage.style.transform=previewScaled?'scale('+previewScale+')':'';}
function syncPreview(){const src=previewList[previewIndex];if(!src)return;applyPreviewScale(1);previewImage.src=src;if(previewDownload)previewDownload.href=src;if(previewCounter)previewCounter.textContent=(previewIndex+1)+' / '+previewList.length;if(previewPrev){previewPrev.hidden=previewList.length<2;previewPrev.disabled=previewIndex<=0;}if(previewNext){previewNext.hidden=previewList.length<2;previewNext.disabled=previewIndex>=previewList.length-1;}}
function openImage(source){const visible=[...messages.querySelectorAll('a.media-open')].map(a=>a.getAttribute('href')).filter(Boolean);previewList=visible.includes(source)?visible:[source];previewIndex=Math.max(0,previewList.indexOf(source));syncPreview();if(typeof preview.showModal==='function')preview.showModal();}
if(previewPrev)previewPrev.addEventListener('click',()=>{if(previewIndex>0){previewIndex--;syncPreview();}});
if(previewNext)previewNext.addEventListener('click',()=>{if(previewIndex<previewList.length-1){previewIndex++;syncPreview();}});
previewImage.addEventListener('dblclick',()=>applyPreviewScale(previewScaled?1:2.2));
preview.addEventListener('wheel',event=>{if(!preview.open)return;event.preventDefault();applyPreviewScale(previewScale*(event.deltaY<0?1.18:0.85));},{passive:false});
preview.addEventListener('keydown',event=>{if(event.key==='ArrowLeft'&&previewIndex>0){event.preventDefault();previewIndex--;syncPreview();}else if(event.key==='ArrowRight'&&previewIndex<previewList.length-1){event.preventDefault();previewIndex++;syncPreview();}else if(event.key==='0'){applyPreviewScale(1);}});

function mediaAsset(asset,record){const labels={image:'图片',sticker:'表情',voice:'语音',video:'视频',file:'文件'},kindLabel=labels[asset?.kind]||'媒体';const block=node('div',undefined,'media-stack'),source=asset?.status==='available'?safeSource(asset.path):null;
if(source){if(asset.kind==='image'||asset.kind==='sticker'){const image=node('img',undefined,'media');image.alt=kindLabel;image.loading='lazy';image.src=source;if(asset.width&&asset.height){image.width=Number(asset.width);image.height=Number(asset.height);}const link=node('a',undefined,'media-open');link.href=source;link.target='_blank';link.rel='noopener';link.setAttribute('aria-label','查看'+kindLabel);link.append(image);link.addEventListener('click',event=>{if(typeof preview.showModal==='function'){event.preventDefault();openImage(source);}});block.append(link);}
else if(asset.kind==='voice'){const wrap=node('div',undefined,'voice-card');const element=node('audio',undefined,'media');element.controls=true;element.preload='metadata';element.src=source;wrap.append(element);block.append(wrap);}
else if(asset.kind==='video'){const element=node('video',undefined,'media');element.controls=true;element.preload='metadata';element.src=source;block.append(element);}
else{const link=node('a',record.file_name||kindLabel,'media-file');link.href=source;link.download='';block.append(link);}
if(asset.quality==='thumbnail')block.append(node('p','缩略图','media-note'));
}else block.append(node('p',asset?.label||kindLabel+'暂不可用','media-placeholder'));return block;}
function mediaStack(record){const assets=Array.isArray(record.media_assets)?record.media_assets:[];if(!assets.length){const labels={image:'图片',sticker:'表情',voice:'语音',video:'视频',file:'文件'};return mediaLike(record)?node('p',(labels[record.media_kind]||'媒体')+'暂不可用','media-placeholder'):null;}const stack=node('div',undefined,'media-stack');for(const asset of assets)stack.append(mediaAsset(asset,record));return stack;}
/* CHAT_CARDS */

// 安全 DOM 关键词高亮（仅使用 TextNode 与 <mark>，绝不拼接 HTML）
function clearMsgHighlights(){for(const m of messages.querySelectorAll('mark.hl')){const p=m.parentNode;if(p){p.replaceChild(document.createTextNode(m.textContent||''),m);p.normalize();}}}
function highlightVisible(){clearMsgHighlights();if(!activeNeedle)return;const esc=activeNeedle.replace(/[.*+?^${}()|[\]\\]/g,'\\$&');const re=new RegExp('('+esc+')','giu');for(const host of messages.querySelectorAll('.bubble,.card-title,.card-text')){const walker=document.createTreeWalker(host,NodeFilter.SHOW_TEXT),nodes=[];let cur;while((cur=walker.nextNode())){if(cur.nodeValue&&re.test(cur.nodeValue))nodes.push(cur);re.lastIndex=0;}for(const n of nodes){const txt=n.nodeValue||'',frag=document.createDocumentFragment();let last=0,match;re.lastIndex=0;while((match=re.exec(txt))!==null){if(match.index>last)frag.append(document.createTextNode(txt.slice(last,match.index)));const mark=document.createElement('mark');mark.className='hl';mark.textContent=match[0];frag.append(mark);last=re.lastIndex;if(!match[0])break;}if(last<txt.length)frag.append(document.createTextNode(txt.slice(last)));n.parentNode?.replaceChild(frag,n);}}}

function messageArticle(entry){const record=entry.record,person=identityOf(record.sender_id),stamp=localDate(record.time);
const system=Boolean(record.system);
const direction=system?'system':(!isGroup&&selfUsername&&record.sender_id===selfUsername?'outgoing':'incoming');
const article=node('article',undefined,'message '+direction);article.dataset.recordIndex=entry.record_index;article.dataset.senderId=record.sender_id||'';article.dataset.system=String(system);article.id='record-'+entry.record_index;article.append(avatar(person));
const body=node('div',undefined,'message-body'),sender=node('p',person?.display_name||record.sender_name||'未知发送者','sender');if(stamp){const time=node('time',stamp.slice(11,16),'stamp');time.title=stamp;sender.append(time);}body.append(sender);
const text=bodyText(record);if(text)body.append(node('div',text,'bubble'));
const card=messageCard(record.card);if(card)body.append(card);
const media=mediaStack(record);if(media)body.append(media);
article.append(body);return article;}
function visibleAnchor(){const box=reader.getBoundingClientRect();for(const article of messages.querySelectorAll('article.message')){const rect=article.getBoundingClientRect();if(rect.bottom>box.top&&rect.top<box.bottom)return {index:Number(article.dataset.recordIndex),top:rect.top-box.top};}return null;}
function renderWindow(nextStart,nextEnd,anchor=null){const count=viewCount();start=Math.max(0,nextStart);end=Math.min(count,nextEnd);if(end-start>MAX_DOM_MESSAGES)start=end-MAX_DOM_MESSAGES;inputIntent=null;const existing=new Map([...messages.querySelectorAll('article.message')].map(element=>[Number(element.dataset.recordIndex),element])),ordered=[];let priorDay=null,priorEntry=null;
for(let index=start;index<end;index++){const entry=getViewEntry(index),stamp=localDate(entry.record.time),day=stamp?stamp.slice(0,10):'未知时间';
const gap=priorEntry&&stamp&&priorEntry.record.time?Number(entry.record.time)-Number(priorEntry.record.time):9999;
const showDivider=index===start||day!==priorDay||gap>300;
if(showDivider)ordered.push(node('p',stamp?stamp.slice(0,16):day,'date'));
const el=existing.get(entry.record_index)||messageArticle(entry);
const grouped=!showDivider&&priorEntry&&!entry.record.system&&!priorEntry.record.system&&entry.record.sender_id&&entry.record.sender_id===priorEntry.record.sender_id&&gap<=300;
el.classList.toggle('grouped',Boolean(grouped));
el.classList.toggle('match-focus',entry.record_index===focusRecordIndex);
ordered.push(el);priorDay=day;priorEntry=entry;}
if(!ordered.length)ordered.push(node('p',viewIndices===null?'此会话没有可读取的消息。':'当前筛选条件下没有消息。','empty'));const keep=new Set(ordered);let cursor=messages.firstChild;for(const element of ordered){if(element===cursor)cursor=cursor.nextSibling;else messages.insertBefore(element,cursor);}for(const child of [...messages.childNodes])if(!keep.has(child))child.remove();
messages.dataset.windowStart=String(start);messages.dataset.windowEnd=String(end);messages.dataset.total=String(total);messages.dataset.filteredTotal=String(count);messages.dataset.dateFrom=activeFrom;messages.dataset.dateTo=activeTo;loadState.textContent=(count?'已显示 '+(start+1)+'–'+end+' / '+count+' 条'+(start>0?' · 向上查看更多':'')+(end<count?' · 向下继续查看':''):viewIndices===null?'此会话没有消息':'当前筛选条件无消息')+(viewIndices===null?'':' · 全部 '+total+' 条');
highlightVisible();
if(anchor){const element=document.getElementById('record-'+anchor.index);if(element)reader.scrollTop+=element.getBoundingClientRect().top-reader.getBoundingClientRect().top-anchor.top;}}
function showAnchor(index){if(!Number.isInteger(index)||index<0||index>=total)return false;const position=viewPosition(index);if(position<0){reportState('此消息不在当前筛选范围内。');return false;}const nextStart=Math.max(0,position-Math.floor(PAGE/2));renderWindow(nextStart,Math.min(viewCount(),nextStart+PAGE));const target=document.getElementById('record-'+index);if(target)reader.scrollTop+=target.getBoundingClientRect().top-reader.getBoundingClientRect().top-reader.clientHeight/2+Math.min(target.offsetHeight/2,reader.clientHeight/3);try{history.replaceState(null,'','#record-'+index);}catch{}return true;}
function showLatest(){const count=viewCount();renderWindow(Math.max(0,count-PAGE),count);reader.scrollTop=reader.scrollHeight;inputIntent=null;}
function shiftWindow(direction){const count=viewCount();if(shifting||direction==='backward'&&start===0||direction==='forward'&&end===count)return;shifting=true;const anchor=visibleAnchor();if(direction==='backward'){const nextStart=Math.max(0,start-PAGE);renderWindow(nextStart,Math.min(end,nextStart+MAX_DOM_MESSAGES),anchor);}else{const nextEnd=Math.min(count,end+PAGE);renderWindow(Math.max(start,nextEnd-MAX_DOM_MESSAGES),nextEnd,anchor);}inputIntent=null;requestAnimationFrame(()=>{shifting=false;});}
function checkEdge(){if(!inputIntent||shifting)return;const intent=inputIntent;if((intent==='backward'||intent==='either')&&reader.scrollTop<140&&start>0){inputIntent=null;shiftWindow('backward');}else if((intent==='forward'||intent==='either')&&reader.scrollHeight-reader.clientHeight-reader.scrollTop<140&&end<viewCount()){inputIntent=null;shiftWindow('forward');}}
reader.addEventListener('wheel',event=>{if(event.deltaY){inputIntent=event.deltaY<0?'backward':'forward';requestAnimationFrame(checkEdge);}},{passive:true});reader.addEventListener('scroll',checkEdge,{passive:true});reader.addEventListener('pointerdown',()=>{inputIntent='either';},{passive:true});reader.addEventListener('pointermove',event=>{if(event.buttons||event.pointerType==='touch')inputIntent='either';},{passive:true});reader.addEventListener('keydown',event=>{if(event.target!==reader)return;if(['ArrowUp','PageUp','Home'].includes(event.key))inputIntent='backward';if(['ArrowDown','PageDown','End',' '].includes(event.key))inputIntent='forward';requestAnimationFrame(checkEdge);});
function reportState(text){state.textContent=text;state.hidden=!text;}
function clearMatches(){matches=[];matchPosition=-1;activeNeedle='';focusRecordIndex=-1;priorMatch.disabled=nextMatch.disabled=true;priorMatch.hidden=nextMatch.hidden=true;for(const el of messages.querySelectorAll('.match-focus'))el.classList.remove('match-focus');clearMsgHighlights();}
function invalidateSearch(){++searchSequence;clearMatches();reportState('');}
query.addEventListener('input',invalidateSearch);query.addEventListener('search',invalidateSearch);
function updateSelfState(){if(selfState)selfState.textContent=selfUsername?'右侧展示：'+displayName(selfUsername):'全部靠左展示';}
function applySelf(){selfUsername=!isGroup&&people.has(select.value)?select.value:null;try{localStorage.setItem(storageKey,selfUsername||'');}catch{}for(const article of messages.querySelectorAll('article.message')){if(article.dataset.system==='true')continue;article.classList.toggle('outgoing',Boolean(!isGroup&&selfUsername&&article.dataset.senderId===selfUsername));article.classList.toggle('incoming',!article.classList.contains('outgoing'));}updateSelfState();}
function visitMatch(position){if(!matches.length)return;matchPosition=(position+matches.length)%matches.length;focusRecordIndex=matches[matchPosition];showAnchor(focusRecordIndex);reportState('匹配 '+(matchPosition+1)+' / '+matches.length+' 条 · 查找'+(viewIndices===null?'全部记录':'当前筛选范围'));}
form.addEventListener('submit',async event=>{event.preventDefault();const sequence=++searchSequence,needle=query.value.trim().toLocaleLowerCase();clearMatches();if(!needle){reportState('');return;}activeNeedle=needle;reportState('正在查找'+(viewIndices===null?'全部记录':'当前筛选范围')+'…');const found=[];for(let index=0;index<chunks.length;index++){if(sequence!==searchSequence)return;for(const entry of JSON.parse(chunks[index].textContent)){const record=entry.record;if(matchAllFilters(record)&&record.parse_status!=='error'&&readable(record).toLocaleLowerCase().includes(needle))found.push(entry.record_index);}if(index%4===3)await new Promise(resolve=>setTimeout(resolve,0));}if(sequence!==searchSequence)return;matches=found;priorMatch.disabled=nextMatch.disabled=!matches.length;priorMatch.hidden=nextMatch.hidden=matches.length<2;if(matches.length)visitMatch(0);else reportState('没有匹配的可读内容。');});
priorMatch.addEventListener('click',()=>visitMatch(matchPosition-1));nextMatch.addEventListener('click',()=>visitMatch(matchPosition+1));

// 统一复合筛选（时间区间 + 消息类型 + 成员）
async function rebuildView(from,to,kind,member){const sequence=++filterSequence;const hasFilter=Boolean(from||to||kind!=='all'||member);if(!hasFilter){commitView(null,'','','all','');return;}const indices=[];for(let index=0;index<chunks.length;index++){if(sequence!==filterSequence)return;for(const entry of JSON.parse(chunks[index].textContent))if(matchAllFilters(entry.record,from,to,kind,member))indices.push(entry.record_index);if(index%4===3)await new Promise(resolve=>setTimeout(resolve,0));}if(sequence!==filterSequence)return;commitView(indices,from,to,kind,member);}
function commitView(indices,from,to,kind,member){invalidateSearch();viewIndices=indices;activeFrom=from;activeTo=to;activeKind=kind;activeMember=member;dateInput.value='';const parts=[];if(from||to)parts.push('时间：'+(from||'最早')+' 至 '+(to||'最新'));if(kind!=='all')parts.push('类型：'+({image:'图片',video:'视频',voice:'语音',file:'文件',link:'链接/转发'}[kind]||kind));if(member)parts.push('成员：'+displayName(member));rangeState.hidden=indices===null;rangeState.textContent=indices===null?'':parts.join(' · ')+' · '+indices.length+' 条 / 全部 '+total+' 条';showLatest();try{history.replaceState(null,'','#');}catch{}}

typePills.forEach(btn=>btn.addEventListener('click',()=>{const next=btn.dataset.kind||'all';typePills.forEach(b=>b.setAttribute('aria-pressed',String(b===btn)));void rebuildView(activeFrom,activeTo,next,activeMember);}));
if(memberSelect)memberSelect.addEventListener('change',()=>{void rebuildView(activeFrom,activeTo,activeKind,memberSelect.value);});

dateInput.addEventListener('change',()=>{invalidateSearch();if(!dateInput.value)return;let target=null;for(let index=0;index<chunks.length&&!target;index++)target=JSON.parse(chunks[index].textContent).find(entry=>matchAllFilters(entry.record)&&localDate(entry.record.time)?.slice(0,10)===dateInput.value);if(target){showAnchor(target.record_index);reportState('已定位 '+dateInput.value);popovers.forEach(d=>{d.open=false;});}else reportState('所选日期没有消息。');});

// 快速跳月（扫描每个分块生成可选月份）
if(monthJump&&chunks.length){const monthMap=new Map();for(let ci=0;ci<chunks.length;ci++){const list=JSON.parse(chunks[ci].textContent);for(const entry of list){const d=localDate(entry.record.time);if(d){const ym=d.slice(0,7);if(!monthMap.has(ym))monthMap.set(ym,entry.record_index);}}}const months=[...monthMap.keys()].sort().reverse();if(months.length>1){monthJump.hidden=false;for(const ym of months){const opt=document.createElement('option');opt.value=ym;opt.textContent=Number(ym.slice(0,4))+'年'+Number(ym.slice(5,7))+'月';monthJump.append(opt);}monthJump.addEventListener('change',()=>{const ym=monthJump.value;if(!ym)return;monthJump.value='';let idx=monthMap.get(ym);if(viewIndices!==null){const pos=viewIndices.findIndex(i=>localDate(getEntry(i)?.record.time)?.slice(0,7)===ym);idx=pos>=0?viewIndices[pos]:-1;}if(idx>=0){showAnchor(idx);reportState('已跳转至 '+Number(ym.slice(0,4))+'年'+Number(ym.slice(5,7))+'月');}else reportState('当前筛选下该月没有消息。');});}}

latest.addEventListener('click',()=>{invalidateSearch();dateInput.value='';query.value='';showLatest();try{history.replaceState(null,'','#');}catch{}});
function validDay(value){if(!/^\d{4}-\d{2}-\d{2}$/.test(value)||value.slice(0,4)==='0000')return false;const day=new Date(value+'T00:00:00Z');return !Number.isNaN(day.getTime())&&day.toISOString().slice(0,10)===value;}
rangeApply.addEventListener('click',async()=>{const from=rangeFrom.value,to=rangeTo.value;rangeFrom.removeAttribute('aria-invalid');rangeTo.removeAttribute('aria-invalid');rangeError.textContent='';if(from&&!validDay(from)||to&&!validDay(to)||from&&to&&from>to){rangeFrom.setAttribute('aria-invalid','true');rangeTo.setAttribute('aria-invalid','true');rangeError.textContent='请填写有效日期，起始日期不能晚于结束日期。';return;}rangeApply.disabled=true;try{await rebuildView(from,to,activeKind,activeMember);popovers.forEach(d=>{d.open=false;});}finally{rangeApply.disabled=false;}});
rangeClear.addEventListener('click',()=>{rangeFrom.value=rangeTo.value='';rangeFrom.removeAttribute('aria-invalid');rangeTo.removeAttribute('aria-invalid');rangeError.textContent='';void rebuildView('','',activeKind,activeMember);});
if(!isGroup&&picker){select.value=defaultSelf||'';select.addEventListener('change',applySelf);resetSelf.addEventListener('click',()=>{select.value=defaultSelf||'';applySelf();try{localStorage.removeItem(storageKey);}catch{}});try{const stored=localStorage.getItem(storageKey);if(stored!==null&&(stored===''||people.has(stored))){selfUsername=stored||null;select.value=stored;}}catch{}updateSelfState();}
previewClose.addEventListener('click',()=>preview.close());preview.addEventListener('close',()=>{previewImage.removeAttribute('src');previewScaled=false;previewImage.style.transform='';});preview.addEventListener('click',event=>{if(event.target===preview||event.target.classList.contains('media-dialog-view'))preview.close();});
document.querySelectorAll('[data-enhanced]').forEach(element=>element.hidden=false);
state.hidden=true;const hashIndex=/^#record-([0-9]+)$/.exec(location.hash);if(hashIndex&&Number(hashIndex[1])<total)showAnchor(Number(hashIndex[1]));else showLatest();window.addEventListener('hashchange',()=>{const match=/^#record-([0-9]+)$/.exec(location.hash);if(match)showAnchor(Number(match[1]));});
})();
""".replace("/* CHAT_CARDS */", CARD_SCRIPT)
SCRIPT_MINIFIED = minify_js(SCRIPT)


def _ui_icon(name: str) -> str:
    """聊天离线页内联极简线性 SVG 图标。"""
    paths = {
        "search": '<circle cx="10.5" cy="10.5" r="6.5"/><path d="m16 16 4 4"/>',
        "sun": '<circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/>',
        "moon": '<path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/>',
        "print": '<path d="M6 9V3h12v6"/><path d="M6 18H4a2 2 0 0 1-2-2v-5a2 2 0 0 1 2-2h16a2 2 0 0 1 2 2v5a2 2 0 0 1-2 2h-2"/><rect x="6" y="14" width="12" height="7" rx="1"/>',
        "calendar": '<rect x="3" y="4" width="18" height="17" rx="2"/><path d="M16 2v4M8 2v4M3 10h18"/>',
        "sliders": '<path d="M4 21v-7M4 10V3M12 21v-9M12 8V3M20 21v-5M20 12V3M1 14h6M9 8h6M17 16h6"/>',
        "users": '<path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M22 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/>',
    }
    return '<svg class="ui-ico" viewBox="0 0 24 24" aria-hidden="true">' + paths[name] + '</svg>'


def _write_html(path, source, metadata, cancel):
    title = str(metadata["conversation"]["display_name"])
    digest, count, decode_errors = hashlib.sha256(), 0, 0
    people = {person["source_username"]: person for person in metadata["participants"]}
    presentation, identities = _html_metadata(metadata, 0)
    self_username = next((username for username, identifier in identities.items()
                          if identifier == presentation["self_id"]), None)
    expected_count = source.get("_export_record_count", metadata["conversation"].get("message_count"))
    count_label = str(expected_count) + " 条消息" if expected_count is not None else "聊天记录"
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        stream.write('<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="color-scheme" content="light dark"><meta http-equiv="Content-Security-Policy" content="default-src \'none\'; img-src \'self\' file: data:; style-src \'unsafe-inline\'; script-src \'unsafe-inline\'; media-src \'self\' file:; base-uri \'none\'; form-action \'none\'; connect-src \'none\'"><title>' + html.escape(title) + '</title>' + favicon_link() + CHAT_THEME_BOOT_SCRIPT + '<style>' + TOKENS_CSS + CSS_MINIFIED + '</style></head><body><header class="topbar"><div class="topbar-inner"><div class="heading"><div class="head-title">' + _avatar(metadata["conversation"], metadata["assets"]) + '<div class="title-copy"><h1>' + html.escape(title) + '</h1><div class="brand-row"><span class="brand-label">' + brand_logo() + '微信归档' + (' · 演示' if metadata["synthetic"] else '') + '</span><span class="count" id="message-count">' + html.escape(count_label) + '</span></div></div></div><div class="head-actions"><button id="latest" class="icon-btn" type="button" data-enhanced hidden>最新</button><button id="print-chat" class="icon-btn" type="button" title="打印或另存为 PDF" aria-label="打印或另存为 PDF">' + _ui_icon("print") + '<span class="btn-text">打印</span></button><button id="theme-toggle" class="icon-btn" type="button" title="切换深浅外观" aria-label="切换深浅外观"><span class="theme-sun">' + _ui_icon("sun") + '</span><span class="theme-moon">' + _ui_icon("moon") + '</span></button></div></div>')
        stream.write('<div class="tools" data-enhanced hidden><form id="search-form" class="search-wrap">' + _ui_icon("search") + '<label class="search-label"><input id="query" type="search" maxlength="512" aria-label="查找会话正文" placeholder="查找聊天记录…"></label><button class="search-submit" type="submit">查找</button></form><div class="match-nav"><button id="previous-match" type="button" hidden disabled>上一处</button><button id="next-match" type="button" hidden disabled>下一处</button></div>')
        stream.write('<div class="type-pills" role="group" aria-label="消息类型"><button type="button" class="type-pill" data-kind="all" aria-pressed="true">全部</button><button type="button" class="type-pill" data-kind="image" aria-pressed="false">图片</button><button type="button" class="type-pill" data-kind="video" aria-pressed="false">视频</button><button type="button" class="type-pill" data-kind="voice" aria-pressed="false">语音</button><button type="button" class="type-pill" data-kind="file" aria-pressed="false">文件</button><button type="button" class="type-pill" data-kind="link" aria-pressed="false">链接</button></div>')
        stream.write('<div class="popover-row"><select id="month-jump" class="month-jump" aria-label="快速跳转月份" hidden><option value="">跳转月份</option></select>')
        stream.write('<details id="range-settings" class="range-settings"><summary>' + _ui_icon("calendar") + '<span>时间筛选</span></summary><div class="popover-panel"><p class="popover-title">按日期定位</p><label class="date-label">跳转日期 <input id="date" type="date" aria-label="定位消息日期"></label><div class="popover-sep"></div><p class="popover-title">限定时间范围（起止均含）</p><div class="range-controls"><label for="date-from">起始日期 <input id="date-from" type="date" aria-label="筛选起始日期" aria-describedby="range-error"></label><label for="date-to">结束日期 <input id="date-to" type="date" aria-label="筛选结束日期" aria-describedby="range-error"></label><div class="range-actions"><button id="range-clear" class="light-button" type="button">清除</button><button id="range-apply" class="btn-primary" type="button">应用筛选</button></div><p id="range-error" class="range-error" role="alert"></p></div></div></details>')
        if not metadata["conversation"].get("is_group"):
            stream.write('<details id="display-settings" class="display-settings"><summary>' + _ui_icon("sliders") + '<span>显示设置</span></summary><div class="popover-panel"><p class="popover-title">对话气泡方向</p><div id="self-picker" class="self-picker"><label for="self-select">谁是我</label><select id="self-select"><option value="">全部靠左</option>' + ''.join('<option value="' + person["id"] + '">' + html.escape(person["display_name"]) + '</option>' for person in presentation["participants"]) + '</select><div class="self-picker-row"><span id="self-state" class="self-state"></span><button id="reset-self" class="light-button" type="button">恢复默认</button></div></div></div></details>')
        elif presentation["participants"]:
            stream.write('<details id="member-settings" class="member-settings"><summary>' + _ui_icon("users") + '<span>成员</span></summary><div class="popover-panel"><p class="popover-title">只看指定成员发言</p><div class="member-picker"><select id="member-select" aria-label="按成员筛选发言"><option value="">全部成员（' + str(len(presentation["participants"])) + ' 人）</option>' + ''.join('<option value="' + person["id"] + '">' + html.escape(person["display_name"]) + '</option>' for person in presentation["participants"]) + '</select></div></div></details>')
        stream.write('</div></div>')
        if metadata.get("record_scope") == "range":
            scope_label = ("归档范围：" + str(metadata.get("date_from") or "最早") + " 至 "
                           + str(metadata.get("date_to") or "最新") + "，起止日均包含（UTC+08）。")
            stream.write('<p class="range-state">' + html.escape(scope_label) + '</p>')
        stream.write('<p id="range-state" class="range-state" aria-live="polite" hidden></p>')
        stream.write('</div></header><main><p id="search-state" class="search-state" aria-live="polite" hidden></p><div id="chat-scroll" class="chat-scroll" tabindex="0" aria-label="聊天阅读区"><section id="messages" class="message-stream" aria-label="聊天记录" data-enhanced hidden></section>')
        stream.write('<noscript><section class="noscript-stream" aria-label="全部聊天记录">')
        # 超过阈值的大会话仅在 <noscript> 保留最新 NOSCRIPT_MESSAGE_LIMIT 条，避免双份 HTML 膨胀
        limit_noscript = expected_count is not None and expected_count > NOSCRIPT_MESSAGE_LIMIT
        if limit_noscript:
            tail_entries = deque(maxlen=NOSCRIPT_MESSAGE_LIMIT)
            for entry in _entries(source, cancel):
                _signature_update(digest, entry)
                count += 1
                decode_errors += entry["record"].get("parse_status") == "error"
                tail_entries.append(entry)
            if count > NOSCRIPT_MESSAGE_LIMIT:
                stream.write(
                    f'<p class="date">当前会话共 {count} 条消息；无脚本模式仅展示最近 {NOSCRIPT_MESSAGE_LIMIT} 条，请在支持 JavaScript 的浏览器中查阅全部记录。</p>'
                )
            prior_date = None
            for entry in tail_entries:
                current_date = _timestamp(entry["record"].get("time"), date_only=True)
                if prior_date != current_date:
                    stream.write('<p class="date">' + current_date + '</p>')
                    prior_date = current_date
                stream.write(_message_html(entry, metadata, people, self_username=self_username))
        else:
            prior_date = None
            for entry in _entries(source, cancel):
                current_date = _timestamp(entry["record"].get("time"), date_only=True)
                if prior_date != current_date:
                    stream.write('<p class="date">' + current_date + '</p>')
                    prior_date = current_date
                stream.write(_message_html(entry, metadata, people, self_username=self_username))
                _signature_update(digest, entry)
                count += 1
                decode_errors += entry["record"].get("parse_status") == "error"
        if not count:
            stream.write('<p class="empty">此会话没有可读取的消息。</p>')
        stream.write('</section></noscript></div><footer class="archive-footer"><div class="footer-inner"><p id="load-state" class="load-state" data-enhanced hidden aria-live="polite"></p></div></footer></main><dialog id="media-preview" class="media-dialog" aria-label="查看图片"><div class="media-dialog-head"><span id="preview-counter">查看图片</span><div class="media-dialog-actions"><a id="preview-download" download>保存原图</a><button id="preview-close" type="button" aria-label="关闭图片预览">关闭</button></div></div><div class="media-dialog-stage"><button id="preview-prev" class="media-dialog-nav" type="button" aria-label="上一张" hidden>‹</button><div class="media-dialog-view"><img id="preview-image" alt="聊天图片"></div><button id="preview-next" class="media-dialog-nav" type="button" aria-label="下一张" hidden>›</button></div></dialog>')
        stream.write('<script type="application/json" id="archive-metadata">' + _script_json({**presentation, "message_count": count}) + '</script>')
        second_digest, second_count, chunk = hashlib.sha256(), 0, []
        for entry in _entries(source, cancel):
            chunk.append(_html_entry(entry, identities, people))
            _signature_update(second_digest, entry)
            second_count += 1
            if len(chunk) >= PAGE_SIZE:
                stream.write('<script type="application/json" class="message-chunk">' + _script_json(chunk) + '</script>')
                chunk = []
        if chunk:
            stream.write('<script type="application/json" class="message-chunk">' + _script_json(chunk) + '</script>')
        if second_count != count or second_digest.digest() != digest.digest():
            raise ArchiveError("cache_changed", "会话缓存发生变化，本组文件未发布。")
        stream.write('<script>' + SCRIPT_MINIFIED + '</script></body></html>\n')
        stream.flush()
        os.fsync(stream.fileno())
    return count, digest.hexdigest(), decode_errors


def _publish_file(source, target):
    os.link(source, target)


def _publish_directory(source, target):
    """Atomically publish without replacing even an existing empty directory."""
    if os.name == "nt":
        os.rename(source, target)  # Windows MoveFile without REPLACE_EXISTING.
        return
    if sys.platform.startswith("linux"):
        import ctypes
        import errno
        library = ctypes.CDLL(None, use_errno=True)
        rename = getattr(library, "renameat2", None)
        if rename is None:
            raise OSError(errno.ENOTSUP, "Atomic no-replace directory publication is unavailable")
        rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
        rename.restype = ctypes.c_int
        if rename(-100, os.fsencode(source), -100, os.fsencode(target), 1) != 0:
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code), str(target))
        return
    raise ArchiveError("unsupported_publication", "此系统不支持安全发布会话目录。")


def _file_hash(path, cancel=None):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            check_cancel(cancel)
            digest.update(block)
    return digest.hexdigest()


def _export_group(root, source, account, cache, exported_at, formats, cancel, publishing):
    metadata = _public_metadata(source, account, cache, exported_at)
    _validate_metadata(metadata, cancel)
    basename = _available_basename(root, metadata["conversation"]["display_name"], exported_at)
    token = uuid.uuid4().hex
    stage = _checked_child(root, STAGE_PREFIX + token)
    stage.mkdir()
    journal = {"kind": "chat-conversation-export", "token": token, "state": "building",
               "layout": "directory", "name": basename, "product": "payload",
               "resource_layout": 1, "resource_index": RESOURCE_INDEX, "record_stream": RECORD_STREAM,
               "files": [{"format": extension, "stage": FORMAT_FILENAMES[extension],
                          "name": FORMAT_FILENAMES[extension]} for extension in formats]}
    try:
        _write_marker(stage, journal)
    except BaseException:
        for filename in (MARKER + ".tmp", MARKER):
            _checked_child(stage, filename).unlink(missing_ok=True)
        stage.rmdir()
        raise
    committed = False
    in_publication = False
    materializer = None
    try:
        product = _checked_child(stage, "payload")
        product.mkdir()
        materializer = ResourceMaterializer(stage, product, cancel)
        original_source = source
        try:
            materializer.avatars(metadata)
            source = materializer.records(source, _entries(source, cancel))
        finally:
            materializer.close()
        journal["resources"] = materializer.inventory
        metadata["resource_export"] = materializer.counts()
        metadata["media_issues"] = materializer.media_issues
        metadata["export_formats"] = list(formats)
        expected = None
        for file_entry in journal["files"]:
            check_cancel(cancel)
            source_path = _checked_child(product, file_entry["stage"])
            extension = file_entry["format"]
            if extension in {"html", "json"}:
                result = (_write_html if extension == "html" else _write_json)(source_path, source, metadata, cancel)
            else:
                result = write_format(source_path, extension, source, metadata, cancel,
                                      entries=_entries, signature_update=_signature_update, display=_display)
            if expected is not None and result != expected:
                raise ArchiveError("cache_changed", "会话缓存发生变化，本组文件未发布。")
            expected = result
            file_entry.update(sha256=_file_hash(source_path, cancel), byte_length=source_path.stat().st_size,
                              message_count=result[0], entry_sha256=result[1], decode_errors=result[2])
        announced_count = metadata["conversation"].get("message_count")
        if announced_count is not None and announced_count != expected[0]:
            raise ArchiveError("cache_changed", "会话消息数量与缓存不符，本组文件未发布。")
        source_digest, source_count = hashlib.sha256(), 0
        for entry in _entries(original_source, cancel):
            _signature_update(source_digest, entry)
            source_count += 1
        if source_count != materializer.source_count or source_digest.digest() != materializer.source_digest.digest():
            raise ArchiveError("cache_changed", "会话缓存发生变化，本组文件未发布。")
        check_cancel(cancel)
        _product_inventory(product, journal, journal["resources"], complete=True, cancel=cancel)
        product_marker = _product_marker(journal)
        with _checked_child(product, PRODUCT_MARKER).open("x", encoding="utf-8") as stream:
            stream.write(_json(product_marker))
            stream.flush()
            os.fsync(stream.fileno())
        journal["state"] = "prepared"
        _write_marker(stage, journal)
        if publishing:
            publishing(True)
        in_publication = True
        check_cancel(cancel)
        destination = _checked_child(root, basename)
        _publish_directory(product, destination)
        journal["state"] = "committed"
        _write_marker(stage, journal)
        committed = True
        files = [{"format": entry["format"], "path": str(destination / entry["name"]), "name": entry["name"],
                  "sha256": entry["sha256"], "byte_length": entry["byte_length"],
                  "message_count": entry["message_count"], "entry_sha256": entry["entry_sha256"],
                  "decode_errors": entry["decode_errors"]} for entry in journal["files"]]
        return {"conversation_id": metadata["conversation"].get("id"), "display_name": metadata["conversation"]["display_name"], "basename": basename,
                "path": str(destination), "product_path": str(destination),
                **{extension + "_path": str(destination / filename) if extension in formats else ""
                   for extension, filename in FORMAT_FILENAMES.items()},
                "message_count": expected[0], "entry_sha256": expected[1], "decode_errors": expected[2], "files": files,
                "resource_counts": materializer.counts(),
                "media_issues": materializer.media_issues,
                "resources": [{**entry, "relative_path": entry["path"], "path": str(destination / entry["path"])}
                              for entry in journal["resources"]]}
    finally:
        try:
            try:
                _cleanup_stage(root, stage, rollback=not committed)
            except (OSError, ArchiveError):
                if not committed:
                    raise
        finally:
            if in_publication and publishing:
                publishing(False)


def export_conversations(output, sources, *, account, cache, exported_at,
                         formats=("html", "json"), cancel=None, progress=None, publishing=None):
    """Export each source independently; only completely published groups count.

    A source contains conversation metadata, participants, assets, optional
    account_profile/conversation_profile, and a repeatable iter_messages(cancel)
    factory. All iterators must refer to the same immutable cache revision.
    Explicit date ranges are selected by the source factory before this call;
    source_record_index can retain the original ordinal of filtered entries.
    """
    _export_time(exported_at)
    if (not isinstance(formats, (tuple, list)) or not formats
            or any(not isinstance(value, str) or value not in FORMAT_FILENAMES for value in formats)
            or len(set(formats)) != len(formats)):
        raise ArchiveError("invalid_formats", "请选择 HTML、JSON、JSONL、TXT、CSV 或 Markdown，格式不能重复。")
    if not isinstance(account, dict) or not isinstance(cache, dict):
        raise ArchiveError("invalid_source", "会话缓存来源无效。")
    root = Path(output).expanduser().absolute()
    if root.resolve() != root:
        raise ArchiveError("unsafe_export_path", "保存路径含外部引用，请选择其他目录。")
    root.mkdir(parents=True, exist_ok=True)
    result = {"output": str(root), "groups": [], "files": [], "counts": {"conversations": 0, "messages": 0, "files": 0, "decode_errors": 0},
              "resources": [], "resource_counts": {"files": 0, "avatars": 0, "media_available": 0, "media_unavailable": 0},
              **{extension + "_path": "" for extension in FORMAT_FILENAMES},
              "formats": list(formats), "media_issues": [], "partial": False, "cancelled": False, "errors": []}
    total = len(sources) if hasattr(sources, "__len__") else 0
    with _output_lock(root):
        _recover(root)
        try:
            for source in sources:
                check_cancel(cancel)
                try:
                    group = _export_group(root, source, account, cache, exported_at, formats, cancel, publishing)
                except SnapshotCancelled:
                    raise
                except Exception as error:
                    if not result["groups"]:
                        safe = _safe_error(error)
                        raise ArchiveError(safe["code"], safe["message"]) from None
                    result["partial"] = True
                    result["errors"].append(_safe_error(error))
                    break
                result["groups"].append(group)
                result["files"].extend(group["files"])
                result["resources"].extend(group["resources"])
                result["media_issues"].extend(group["media_issues"])
                for key, count in group["resource_counts"].items():
                    result["resource_counts"][key] += count
                result["counts"]["conversations"] += 1
                result["counts"]["messages"] += group["message_count"]
                result["counts"]["files"] += len(group["files"])
                result["counts"]["decode_errors"] += group["decode_errors"]
                for file_entry in group["files"]:
                    key = file_entry["format"] + "_path"
                    if not result[key]:
                        result[key] = file_entry["path"]
                if progress:
                    progress(result["counts"]["conversations"], total)
        except SnapshotCancelled:
            result["cancelled"] = True
            result["partial"] = bool(result["groups"])
        except ArchiveError:
            raise
        except Exception as error:
            if not result["groups"]:
                safe = _safe_error(error)
                raise ArchiveError(safe["code"], safe["message"]) from None
            result["partial"] = True
            result["errors"].append(_safe_error(error))
    if not result["groups"] and not result["cancelled"]:
        raise ArchiveError("empty_selection", "请至少选择一个会话。")
    result["summary"] = f"已独立保存 {result['counts']['conversations']} 个会话、{result['counts']['messages']} 条消息"
    result["path"] = result["groups"][0]["path"] if len(result["groups"]) == 1 else str(root)
    return result
