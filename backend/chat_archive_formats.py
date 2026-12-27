"""Streaming standalone chat formats over the archive's frozen record stream.

The standalone JSONL contract is one ``{message_id, record_index, record,
display}`` object per line, with optional ``source_record_index``. Its ``record``
equals the corresponding raw message in the standalone JSON document. This is
a separate interface from the legacy chat_export CLI's raw-record JSONL.
"""
from __future__ import annotations

import csv
import datetime as dt
import hashlib
import json
import os
import re
from urllib.parse import quote

from sns_snapshot import check_cancel


FORMAT_FILENAMES = {
    "html": "index.html", "json": "messages.json", "jsonl": "messages.jsonl",
    "txt": "messages.txt", "csv": "messages.csv", "markdown": "messages.md",
}
CSV_COLUMNS = (
    "record_index", "source_record_index", "message_id", "conversation_id",
    "sender_username", "sender_display_name", "time", "time_iso", "kind", "base_type",
    "local_type", "server_id", "sort_seq", "parse_status", "content", "content_text",
    "content_format", "content_parse_status", "content_fields_json", "media_assets_json",
    "csv_escaped_fields",
)
TIMEZONE = dt.timezone(dt.timedelta(hours=8))


def _json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _when(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value == 0:
        return "未知时间"
    try:
        return dt.datetime.fromtimestamp(value, TIMEZONE).isoformat(timespec="seconds")
    except (ValueError, OverflowError, OSError):
        return "未知时间"


def _markdown(value):
    text = str(value or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return re.sub(r"([\\`*_{}\[\]()#!|])", r"\\\1", text)


def _sender(entry, people):
    username = entry["record"].get("sender_username", "")
    return str((people.get(username) or {}).get("display_name") or username or "未知发送者")


def _body(record):
    return str(record.get("content_text") or record.get("summary") or "")


def _media_lines(record, *, markdown=False):
    labels = {"image": "图片", "sticker": "表情", "voice": "语音", "video": "视频", "file": "文件"}
    for asset in record.get("media_assets", []):
        label = str(asset.get("file_name") or asset.get("name") or labels.get(asset.get("kind"), "附件"))
        path = asset.get("path")
        if asset.get("status") == "available" and isinstance(path, str):
            if markdown:
                prefix = "!" if asset.get("kind") in {"image", "sticker"} else ""
                yield prefix + "[" + _markdown(label) + "](" + quote(path, safe="/._-") + ")"
            else:
                yield label + "：" + path
        else:
            message = label + "：" + str(asset.get("reason") or "本机未取得可用文件")
            yield _markdown(message) if markdown else message


def _csv_cell(value):
    text = "" if value is None else str(value)
    if text and (text.lstrip().startswith(("=", "+", "-", "@")) or text.startswith(("\t", "\r", "\n"))):
        return "'" + text, True
    return text, False


def _csv_row(entry, metadata, people):
    record = entry["record"]
    values = {
        "record_index": entry["record_index"], "source_record_index": entry.get("source_record_index"),
        "message_id": entry["message_id"], "conversation_id": metadata["conversation"].get("id"),
        "sender_username": record.get("sender_username"), "sender_display_name": _sender(entry, people),
        "time": record.get("time"), "time_iso": _when(record.get("time")),
        "content_fields_json": _json(record.get("content_fields") or {}),
        "media_assets_json": _json(record.get("media_assets") or []),
    }
    values.update({key: record.get(key) for key in (
        "kind", "base_type", "local_type", "server_id", "sort_seq", "parse_status", "content",
        "content_text", "content_format", "content_parse_status")})
    cells, escaped = {}, []
    for column in CSV_COLUMNS[:-1]:
        cells[column], changed = _csv_cell(values.get(column))
        if changed:
            escaped.append(column)
    # The extra column makes the protective apostrophe reversible, including
    # cases where an original message already started with an apostrophe.
    cells["csv_escaped_fields"] = _json(escaped)
    return [cells[column] for column in CSV_COLUMNS]


def write_format(path, format_name, source, metadata, cancel, *, entries, signature_update, display):
    """Write one non-HTML/JSON format, preserving the common entry signature."""
    if format_name not in {"jsonl", "txt", "csv", "markdown"}:
        raise ValueError("unsupported standalone format")
    digest, count, decode_errors = hashlib.sha256(), 0, 0
    people = {person["source_username"]: person for person in metadata["participants"]}
    encoding = "utf-8-sig" if format_name == "csv" else "utf-8"
    with path.open("x", encoding=encoding, newline="" if format_name == "csv" else "\n") as stream:
        writer = csv.writer(stream, lineterminator="\r\n") if format_name == "csv" else None
        if writer:
            writer.writerow(CSV_COLUMNS)
        elif format_name in {"txt", "markdown"}:
            title = str(metadata["conversation"]["display_name"])
            if format_name == "markdown":
                stream.write("# " + _markdown(title) + "\n\n")
                stream.write("导出时间：" + _markdown(metadata["exported_at"]) + "\n\n")
                for person in metadata["participants"]:
                    avatar = metadata["assets"].get((person.get("avatar") or {}).get("asset_id"), {})
                    if avatar.get("path"):
                        stream.write("![" + _markdown(person["display_name"]) + "](" + quote(avatar["path"], safe="/._-") + ") ")
                stream.write("\n\n")
            else:
                stream.write(title + "\n导出时间：" + metadata["exported_at"] + "\n\n")
            if metadata.get("record_scope") == "range":
                scope = "时间范围：" + str(metadata.get("date_from") or "不限") + " 至 " + str(metadata.get("date_to") or "不限")
                stream.write((_markdown(scope) if format_name == "markdown" else scope) + "\n\n")
        for entry in entries(source, cancel):
            check_cancel(cancel)
            record = entry["record"]
            if format_name == "jsonl":
                stream.write(_json({**entry, "display": display(entry, metadata, people)}) + "\n")
            elif writer:
                writer.writerow(_csv_row(entry, metadata, people))
            elif format_name == "markdown":
                stream.write("## " + _markdown(_when(record.get("time")) + " · " + _sender(entry, people)) + "\n\n")
                stream.write(_markdown(_body(record)) + "\n\n")
                fields = record.get("content_fields") or {}
                if fields.get("url"):
                    url = str(fields["url"])
                    if url.startswith(("https://", "http://")):
                        stream.write("[打开链接](" + quote(url, safe="/:?&=#%._-~") + ")\n\n")
                for line in _media_lines(record, markdown=True):
                    stream.write(line + "\n\n")
            else:
                stream.write(_when(record.get("time")) + " · " + _sender(entry, people) + "\n")
                stream.write(_body(record) + "\n")
                for line in _media_lines(record):
                    stream.write(line + "\n")
                stream.write("\n")
            signature_update(digest, entry)
            count += 1
            decode_errors += record.get("parse_status") == "error"
        check_cancel(cancel)
        stream.flush()
        os.fsync(stream.fileno())
    return count, digest.hexdigest(), decode_errors
