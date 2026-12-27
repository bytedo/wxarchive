"""JSONL stdio entry point for the MyGO app; deliberately does not import Tk.

Request:  {"id":"1","method":"describe","params":{}}
Response: {"id":"1","result":{...}}
Failure:  {"id":"1","error":{"code":"...","message":"..."}}
Event:    {"event":"job","data":{...}}

Responses are serialized in request order; job events may be interleaved.
EOF and shutdown cancel the running job, wait for its safe point, and clean
the account session. --self-test exercises only synthetic, temporary data.
"""
from __future__ import annotations

import argparse
from contextlib import closing, redirect_stdout
import datetime as dt
import importlib
import io
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import wave

from desktop_backend import BackendError, DesktopBackend, FINAL_STATES, PROTOCOL_VERSION, public_error
from version import APP_NAME, APP_VERSION


MAX_REQUEST_CHARS = 1024 * 1024


class JsonLineWriter:
    def __init__(self, stream):
        self.stream = stream
        self.lock = threading.Lock()

    def send(self, packet):
        data = json.dumps(packet, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        with self.lock:
            self.stream.write(data + "\n")
            self.stream.flush()


def serve(input_stream, output_stream, *, backend=None, demo=False, data_dir=None, bundle_dir=None, cache_dir=None):
    writer = JsonLineWriter(output_stream)
    backend = backend or DesktopBackend(demo=demo, data_dir=data_dir, bundle_dir=bundle_dir, cache_dir=cache_dir)
    backend._sink = writer.send
    # Third-party/existing exporters sometimes print diagnostics. Keep the
    # original pipe exclusively for protocol packets, including on job threads.
    with redirect_stdout(sys.stderr):
        try:
            while True:
                try:
                    line = input_stream.readline(MAX_REQUEST_CHARS + 2)
                except UnicodeError:
                    writer.send({"id": "", "error": {"code": "invalid_encoding", "message": "请求必须使用 UTF-8。"}})
                    break
                if not line:
                    break
                identifier = ""
                shutdown = False
                try:
                    if len(line) > MAX_REQUEST_CHARS:
                        while line and not line.endswith("\n"):
                            line = input_stream.readline(MAX_REQUEST_CHARS + 2)
                        raise BackendError("request_too_large", "请求内容过长。")
                    if not line.strip():
                        continue
                    try:
                        packet = json.loads(line)
                    except (ValueError, RecursionError):
                        raise BackendError("invalid_json", "请求不是有效的 JSON。") from None
                    if not isinstance(packet, dict):
                        raise BackendError("invalid_request", "请求必须是对象。")
                    identifier = packet.get("id", "")
                    if not isinstance(identifier, str) or not identifier or len(identifier) > 256:
                        identifier = ""
                        raise BackendError("invalid_request", "请求需要非空的字符串 id。")
                    method = packet.get("method")
                    if not isinstance(method, str):
                        raise BackendError("invalid_request", "请求需要字符串 method。")
                    params = packet.get("params", {})
                    if not isinstance(params, dict):
                        raise BackendError("invalid_params", "请求参数必须是对象。")
                    result = backend.dispatch(method, params)
                    shutdown = method == "shutdown"
                    writer.send({"id": identifier, "result": result})
                except BrokenPipeError:
                    break
                except Exception as error:
                    try:
                        writer.send({"id": identifier, "error": public_error(error)})
                    except BrokenPipeError:
                        break
                if shutdown:
                    break
        finally:
            backend.shutdown()


def _wait_for_job(backend, job, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        state = backend.get_job({"job_id": job["id"]})
        if state["state"] in FINAL_STATES:
            return state
        thread = backend._thread
        if thread:
            thread.join(timeout=0.05)
    raise RuntimeError("synthetic job did not finish")


def _calendar_group_selftest(root, bundle_dir=None):
    """Exercise production cache/RPC/export paths with isolated synthetic rows."""
    check_names = (
        "chat_group_sender_prefix_cleaned", "chat_group_sender_raw_retained",
        "chat_calendar_dates", "chat_calendar_day_filter", "chat_calendar_clear_filter",
        "chat_calendar_cursor_bound", "chat_calendar_export_complete",
    )
    checks = dict.fromkeys(check_names, False)
    details = {}
    sender, group = "wxid_synthetic_calendar_member", "demo-pine@chatroom"
    plain = "合成闰日正文 A < B & C\n🌿"
    card = ('<msg><appmsg><type>5</type><title>合成闰日卡片</title>'
            '<des>日历筛选只影响预览</des><url>https://synthetic.invalid/card</url></appmsg></msg>')
    texts = ("合成午夜前消息", sender + ":\n" + plain, sender + ":\n" + card,
             "合成三月消息", sender + ":\n合成未知时间消息")
    stamps = tuple(int(dt.datetime.fromisoformat(value).timestamp()) for value in (
        "2024-02-28T15:59:59+00:00", "2024-02-28T16:00:00+00:00",
        "2024-02-29T15:59:59+00:00", "2024-02-29T16:00:00+00:00")) + (None,)
    backend = DesktopBackend(demo=True, data_dir=root / "calendar-state", bundle_dir=bundle_dir)
    base_sources = backend._demo_chat_sources
    source_paths = []

    def synthetic_sources(directory, cancel):
        shards, contact, avatar = base_sources(directory, cancel)
        source_paths.extend(shards)
        with closing(sqlite3.connect(shards[0])) as connection:
            connection.execute("INSERT INTO Name2Id(user_name) VALUES(?)", (sender,))
            sender_id = connection.execute("SELECT rowid FROM Name2Id WHERE user_name=?", (sender,)).fetchone()[0]
            table = "Msg_" + hashlib.md5(group.encode("utf-8")).hexdigest()
            connection.execute(f'DELETE FROM "{table}"')
            connection.executemany(f'INSERT INTO "{table}" VALUES(?,?,?,?,?,?,?,0)', (
                (index + 1, 9000 + index, 49 if index == 2 else 1, index, sender_id, stamps[index], content)
                for index, content in enumerate(texts)))
            connection.commit()
        return shards, contact, avatar

    # Override only this self-test instance; the user-facing demo stays unchanged.
    backend._demo_chat_sources = synthetic_sources
    try:
        connected = _wait_for_job(backend, backend.connect({"account_id": "demo-personal"}))
        if connected["state"] != "succeeded":
            raise RuntimeError("calendar synthetic connect failed")
        binding = {key: backend.status()[key] for key in ("account_id", "source_generation")}
        prepared = _wait_for_job(backend, backend.dispatch("chat.prepare_cache", binding))
        if prepared["state"] != "succeeded":
            raise RuntimeError("calendar synthetic cache failed")
        params = {**binding, "cache_revision": prepared["result"]["cache_revision"]}
        conversations = backend.dispatch("chat.conversations", params)
        conversation = next(row for row in conversations["items"] if row["username"] == group)
        read_params = {**params, "conversation_id": conversation["id"]}
        cached_bytes = backend._chat_revision.cache.path.read_bytes()
        source_hashes = {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in source_paths}
        complete = backend.dispatch("chat.messages", read_params)
        records = [item["record"] for item in complete["items"]]
        checks["chat_group_sender_prefix_cleaned"] = (
            records[1]["content_text"] == plain and records[2]["content_text"] == "合成闰日卡片\n日历筛选只影响预览"
            and records[2]["content_format"] == "wechat_xml" and records[2]["content_parse_status"] == "ok"
            and records[1]["content_fields"].get("group_sender_protocol_prefix") == sender
            and records[2]["content_fields"].get("group_sender_protocol_prefix") == sender
            and records[4]["content_text"] == "合成未知时间消息"
            and backend.dispatch("chat.search", {**read_params, "query": sender})["total"] == 0)
        checks["chat_group_sender_raw_retained"] = (
            [record["content"] for record in records] == list(texts)
            and all(backend.dispatch("chat.record", {**read_params, "message_id": item["message_id"],
                                                     "field": "content"})["text"] == texts[index]
                    for index, item in enumerate(complete["items"])))
        february = backend.dispatch("chat.dates", {**read_params, "month": "2024-02"})
        latest = backend.dispatch("chat.dates", read_params)
        checks["chat_calendar_dates"] = (
            february["items"] == [{"date": "2024-02-28", "message_count": 1},
                                   {"date": "2024-02-29", "message_count": 2}]
            and february["month"] == "2024-02" and february["first_date"] == "2024-02-28"
            and february["last_date"] == "2024-03-01" and february["unknown_time_count"] == 1
            and february["message_count"] == 5 and latest["month"] == "2024-03"
            and latest["items"] == [{"date": "2024-03-01", "message_count": 1}]
            and all(february[key] == read_params[key] for key in read_params))
        day = {**read_params, "date": "2024-02-29"}
        dated = backend.dispatch("chat.messages", day)
        searched = backend.dispatch("chat.search", {**day, "query": "闰日正文"})
        empty = backend.dispatch("chat.messages", {**read_params, "date": "2024-02-27"})
        checks["chat_calendar_day_filter"] = (
            dated["date"] == "2024-02-29" and dated["total"] == 2 and dated["message_count"] == 5
            and [item["record_index"] for item in dated["items"]] == [1, 2]
            and searched["date"] == "2024-02-29" and searched["total"] == 1 and searched["message_count"] == 5
            and empty["items"] == [] and empty["total"] == 0 and empty["message_count"] == 5
            and empty["next_cursor"] is None and empty["previous_cursor"] is None)
        cleared = backend.dispatch("chat.messages", {**read_params, "date": None})
        checks["chat_calendar_clear_filter"] = (
            cleared["date"] is None and cleared["total"] == cleared["message_count"] == 5
            and cleared["items"] == complete["items"])
        first = backend.dispatch("chat.messages", {**day, "limit": 1})
        second = backend.dispatch("chat.messages", {**day, "limit": 1, "cursor": first["next_cursor"]})
        invalid_cursors = [
            {**read_params, "cursor": first["next_cursor"]},
            {**read_params, "date": "2024-03-01", "cursor": first["next_cursor"]},
            {**day, "cursor": backend.dispatch("chat.messages", {**read_params, "limit": 1})["next_cursor"]},
        ]
        rejected = []
        for request in invalid_cursors:
            try:
                backend.dispatch("chat.messages", request)
            except Exception as error:
                rejected.append(getattr(error, "code", None) == "invalid_cursor")
            else:
                rejected.append(False)
        checks["chat_calendar_cursor_bound"] = (all(rejected)
            and [item["record_index"] for item in second["items"]] == [2]
            and second["next_cursor"] is None and second["previous_cursor"] is not None)
        saved = _wait_for_job(backend, backend.dispatch("chat.export", {
            **params, "scope": "current", "selected_ids": [conversation["id"]], "formats": ["html", "json"], "output": str(root / "calendar-current")}))
        current = json.loads(Path(saved["result"]["json_path"]).read_text(encoding="utf-8"))
        all_saved = _wait_for_job(backend, backend.dispatch("chat.export", {
            **params, "scope": "all", "formats": ["html", "json"], "output": str(root / "calendar-all")}))
        exported_group = next(row for row in all_saved["result"]["groups"] if row["conversation_id"] == conversation["id"])
        all_payload = json.loads(Path(exported_group["json_path"]).read_text(encoding="utf-8"))
        checks["chat_calendar_export_complete"] = (
            saved["state"] == all_saved["state"] == "succeeded"
            and current["messages"] == all_payload["messages"] == records
            and [record["content"] for record in current["messages"]] == list(texts)
            and [record["content_text"] for record in current["display_messages"]] == [record["content_text"] for record in records]
            and saved["result"]["counts"]["messages"] == 5
            and all_saved["result"]["counts"]["conversations"] == 3 and all_saved["result"]["counts"]["messages"] == 13
            and backend._chat_revision.cache.path.read_bytes() == cached_bytes
            and all(hashlib.sha256(path.read_bytes()).hexdigest() == digest for path, digest in source_hashes.items()))
        details.update(group_message_count=5, all_message_count=13, date_timezone="UTC+08:00", synthetic_only=True)
    except Exception as error:
        details["error_type"] = type(error).__name__
    finally:
        backend.shutdown()
    return checks, details


def _chat_on_demand_selftest(root):
    """Verify lazy catalog, single-conversation indexing and complete export."""
    checks = dict.fromkeys(("chat_on_demand_catalog", "chat_on_demand_prepare",
                            "chat_on_demand_export"), False)
    backend = DesktopBackend(demo=True, data_dir=root / "on-demand-state")
    try:
        connected = _wait_for_job(backend, backend.connect({"account_id": "demo-personal"}))
        if connected["state"] != "succeeded":
            raise RuntimeError("on-demand synthetic connect failed")
        binding = {key: backend.status()[key] for key in ("account_id", "source_generation")}
        prepared = _wait_for_job(backend, backend.dispatch(
            "chat.prepare_cache", {**binding, "load_mode": "on_demand"}))
        if prepared["state"] != "succeeded":
            raise RuntimeError("on-demand synthetic catalog failed")
        params = {**binding, "cache_revision": prepared["result"]["cache_revision"]}
        conversations = backend.dispatch("chat.conversations", params)
        checks["chat_on_demand_catalog"] = (
            prepared["result"]["load_mode"] == "on_demand"
            and prepared["result"]["counts_exact"] is False
            and prepared["result"]["indexed_conversations"] == 0
            and len(conversations["items"]) == 3
            and all(not row["records_ready"] and row["load_state"] == "pending"
                    and not row["counts_exact"] for row in conversations["items"]))
        target = conversations["items"][0]
        requested = backend.dispatch("chat.prepare_conversation", {**params, "conversation_id": target["id"]})
        indexing = _wait_for_job(backend, requested["job"])
        rows = backend.dispatch("chat.conversations", params)["items"]
        ready_rows = [row for row in rows if row["records_ready"]]
        target_row = next(row for row in rows if row["id"] == target["id"])
        checks["chat_on_demand_prepare"] = (
            requested["ready"] is False and indexing["state"] == "succeeded"
            and indexing["result"]["records_ready"] is True
            and len(ready_rows) == 1 and ready_rows[0]["id"] == target["id"]
            and target_row["load_state"] == "ready" and target_row["counts_exact"] is True
            and bool(backend.dispatch("chat.messages", {**params, "conversation_id": target["id"]})["items"]))
        complete = _wait_for_job(backend, backend.dispatch(
            "chat.export", {**params, "scope": "all", "formats": ["html", "json"], "output": str(root / "on-demand-exports")}))
        checks["chat_on_demand_export"] = (
            complete["state"] == "succeeded"
            and complete["result"]["counts"]["conversations"] == 3
            and complete["result"]["counts"]["messages"] == 12
            and len({group["path"] for group in complete["result"]["groups"]}) == 3
            and all((Path(group["path"]) / "messages.json").is_file() for group in complete["result"]["groups"]))
    except Exception as error:
        checks["chat_on_demand_catalog"] = checks["chat_on_demand_prepare"] = checks["chat_on_demand_export"] = False
        checks["chat_on_demand_error"] = False
        checks["details"] = {"error_type": type(error).__name__}
    finally:
        backend.shutdown()
    return checks


def _persistent_decrypt_reuse_selftest(root):
    """Prove a durable plaintext snapshot survives service close and reuse."""
    from chat_source_cache import DatabaseSnapshotCache
    from decrypt_service import DecryptService
    checks = dict.fromkeys(("persistent_database_capture", "persistent_database_reuse"), False)
    source_root = root / "persistent-sources"
    source_root.mkdir(parents=True, exist_ok=True)
    source = source_root / "message_0.db"
    if source.exists():
        source.unlink()
    with closing(sqlite3.connect(source)) as connection:
        connection.execute("CREATE TABLE marker(value TEXT PRIMARY KEY)")
        connection.execute("INSERT INTO marker VALUES(?)", ("synthetic-plaintext",))
        connection.commit()
    cache_root = root / "persistent-cache" / "databases"
    cache_root.mkdir(parents=True, exist_ok=True)
    first_service = None
    second_service = None
    reports = []
    logs = []
    try:
        first_service = DecryptService(0, workdir=root / "persistent-first", callback=logs.append)
        first_service.persistent_cache = DatabaseSnapshotCache(cache_root, "demo-personal")
        first_path = first_service.open(source)
        reports.append(dict(first_service.last_open_report))
        checks["persistent_database_capture"] = (
            first_path.is_file() and first_path.name == "message_0.sqlite"
            and first_service.last_open_report.get("persistent") is True
            and first_service.last_open_report.get("reused") is False)
        first_service.close()
        first_service = None
        second_service = DecryptService(0, workdir=root / "persistent-second")
        second_service.persistent_cache = DatabaseSnapshotCache(cache_root, "demo-personal")
        second_path = second_service.open(source)
        reports.append(dict(second_service.last_open_report))
        def deny_decrypt(db_path, output, cancel=None):
            raise AssertionError("persistent plaintext cache must not decrypt again")
        second_service._decrypt_database = deny_decrypt
        third_path = second_service.open(source)
        reports.append(dict(second_service.last_open_report))
        checks["persistent_database_reuse"] = (
            second_path.is_file() and second_path.name == "message_0.sqlite"
            and all(report.get("persistent") is True for report in reports[1:])
            and reports[1].get("reused") is True and reports[2].get("reused") is True
            and third_path == second_path)
    except Exception:
        checks["persistent_database_capture"] = False
        checks["persistent_database_reuse"] = False
    finally:
        if first_service is not None:
            first_service.close()
        if second_service is not None:
            second_service.close()
    return checks


def _chat_media_selftest(root, bundle_dir=None):
    """Exercise public media schemas using only isolated synthetic sources.

    The fixed WXGF/MP4 contain a generated 32x24 green frame. Only the
    synthetic image-key finder below is allowed; no live process API runs.
    """
    import base64
    import zlib
    from unittest import mock
    from PIL import Image
    from wx_crypto import aes_cbc_encrypt_pkcs7, aes_ecb_encrypt_pkcs7
    import chat_image_key
    import chat_media_keys
    import chat_media
    from chat_voice import synthetic_silk_fixture

    checks = dict.fromkeys(("chat_media_complete_export", "chat_media_image_file",
                            "chat_media_voice_files", "chat_media_resource_inventory",
                            "chat_media_statuses", "chat_media_packed_image",
                            "chat_media_packed_video", "chat_media_resource_binding",
                            "chat_media_v3_hardlink", "chat_media_v2_image",
                            "chat_media_wxgf_conversion", "chat_media_plain_voice_database",
                            "chat_media_signed_voice_id", "chat_media_original_sources",
                            "chat_media_synthetic_key_lifetime", "chat_media_sticker_cache",
                            "chat_media_local_key_hints", "chat_media_hint_account_validation"), False)
    details = {"synthetic_only": True, "message_count": 14, "live_process_access": False}
    backend = DesktopBackend(demo=True, data_dir=root / "media-state", bundle_dir=bundle_dir)
    base_sources = backend._demo_chat_sources
    peer = "demo-ran"
    image_stream = io.BytesIO()
    Image.new("RGB", (32, 24), (219, 232, 223)).save(image_stream, format="PNG")
    image_bytes = image_stream.getvalue()
    image_md5 = hashlib.md5(image_bytes).hexdigest()
    hint_stream, sticker_stream = io.BytesIO(), io.BytesIO()
    Image.new("RGB", (24, 18), (41, 81, 64)).save(hint_stream, format="PNG")
    Image.new("RGB", (24, 18), (60, 95, 45)).save(sticker_stream, format="GIF")
    hint_image, sticker_bytes = hint_stream.getvalue(), sticker_stream.getvalue()
    hint_md5, sticker_md5 = hashlib.md5(hint_image).hexdigest(), hashlib.md5(sticker_bytes).hexdigest()
    hint_code, hint_username = 1732517766, "wxid_synthetic_selftest"
    hint_source = f"{hint_code}{hint_username}".encode()
    hint_key = hashlib.md5(hint_source).hexdigest()[:16].encode()
    sticker_key = hashlib.md5(hint_source + b"EMOTICON").digest()
    statistic_root = root / "media-statistic"
    statistic_root.mkdir()
    (statistic_root / f"key_{hint_code}_synthetic.statistic").write_text("Synthetic metadata; never read.", encoding="utf-8")
    # Generated offline with PyAV 19.0.2. Keep fixtures fixed so packaged
    # self-tests need the decoder, never an encoder or a system FFmpeg.
    wxgf = zlib.decompress(base64.b64decode(
        "eNp1Vj2IJEUU3lEEDwRNVEykwjvuarand2dvb7FBbpU7Ay9TwWPhqqurp4vt7qqpqp7ZuUQTAzOTA7lIxFQuMjLSTAw0F0xMjQ5Dcf1e1czseuAwdL336qffe9/3XvXybFa/vHPpd+UzPEZvj14anZ+PHuzsPL/zBT3wf/PRl1do7vZo9MzEV7ffUI8eP7n++DlS4+OtV2jpO6Mf/K+fQ7g3euF883vtxte/X/nu9Tu/ff/BN/988uPf987ygym7Wg66rVg+uXmNcbY/3rs+4epWeXg4yY/uf6T7yiz9yf07x8dscjCejLOT+wf7rNThhB3ieX2SxWeOJ7bfHePI3bvvfnjMpKmUhOnY2JXTsyawPJvscTwO2VV5jb0/tEFL49RSOHWDvdfT4iYEe7S7S46NjZvBYmzQpvdHTNpBV8UEv2zvFqud6BQPjVOi8sWE9UMnuDWm9UVvesV6w5fW0mA7OJKENPje0ei97lhrZrxVC9UWGcVUKRua4pDp3g6BS29xcm19sZftTtZGp6DmZ/k+9KBcK6TC3mCCaHl0ykONR3JdScgNYudBK4ezhqbiZQWjU3WxR16ItjVLDpe5NH1tXCd6qTBtlQi8QXDKeSb6Xp2VcflQ0aBMmQZPQ+MqOFMb1gjfkDOqs8bBn1assB0WY1XPZ8ayTvf8VK3gepFP2VbKGCZ5a8ypoHdSMtaxAGouKmGxChKQFJ2u1rO81IJOd/LS1hzRbxTuWy1jQrxUvZJDKPaz6LH2gW9szImK8k+YWNpAEvxyAsmuke+GyTAUk4PovRy41w8VQMIqp2SIaekQmjjjYT2JtRAjQDxhOlkbcOjG0OpOB2yhCCoz3/KgWvUIUnKHPIyzbMMV6MzrWd/oRKfgTzUI5tKp5L9Lb0yhAE4Pu+5VlVYwqKafrZ3wnTGh0f0s+t0pN1MgRHIJUUdKG550IrBnHcJifigx5lCc6LFlevMC7W4R+Z6gqYaoNOD8UlH1RTWJiUm9aFcPFfdAz2rpWaXK1sjTIjsCXMLEsIWJ1FxPIU3w0asWWdcLRdPghxKuXfGYDJdSAh8E8E1RbzIVbTExA9jifau8B6O2iwj64Kr1QRUIK9qwQi6tXxEUOUGRZDPfAoMNyJZOBb89VpZza+qaiCfdVnSykK6GpS7yw3HG5tJ0FicdQLQ+KItgfBDB86XTgao6aS5VhLZOoBUVkzE4bMuNspcxMY8QARZIQFn1MyIYuQh6O6XYQ7QkMGJAsSU+BaclGkzp2Hy2pSzFI/mMSAOPwIvi4BYJur9EKb4oF8CHWGYWqG4paHYBUprYPkIxZYkbeLtpjbNOd3ANae59DXbmyYyVTp+R1jjTCeBL1NeAQaz4MrZ9OqFFRdzIYuW1aLEwEV+jmE+n1D9zThZr0AR8ibJcDBrtDhuI6mhKpKNDJWXdECK50dn53HJr/UYDlKA8YmxjCjdTHd0U3Arv0ypYN71j3YLG2XRzBuhVqTYIHB1pTtjQDRKroXKTbCvQclKq/2i6ctRWKLdgtdIsForXxIPBq22X2Jq9QCn8z1xrRPXMHABrFYpBBuPSRQD2bnvIhaouzXYLZGwtoxVywITdFFUiRmoTVLQydrnarO1mGbNWoUuut29dCyubKGJXVP94AcEoBiLjxj1QOCZo0xC3leaBLqKg9FA21UIi0XFiEZNYa4VPCoAbrw6qlJ4nUsaq2KIn6O4HUkV26fZbs49T2argWfx4oCvJhGA6YqmibwsXeYcyVClY1AUSASwu6BLJI32oo2ulkxf90clP8XV0dfTkxQdP/zg5//bVpz/99fMv8uM//wU4O03D"))
    video_bytes = zlib.decompress(base64.b64decode(
        "eNp9VL9vEzEUdlpACJAQPwQdOhjRIob2encNUal0UqGqiARILCAhIU6O7eudYp8vtpM2nRgYgIUNVjbEX8CE1IEBBpgpYmFBwAAzAwrP15SkhdY533v2+957ft/zBSGEE9stMqMkQiPISZgh6dBAFtUAIXQw0ZyDTUhGLMilA/t7vUuflr69+rJRf/lk6gPeOPvj52pYq+JpTJXmOKhdALXuwdbM9RtLV6ar+NKtRbAxTsGwqIqu4InFoe/PTod+6NCptcX8zMzKyorXyRhXguSe0sszLq6XWikAowqbqdzMY0oahEY+1jyJAsx4QyjajPx5+GGSE9E13K2w5BHLCDbtBmg+LkwX4PCONYsCzwcIvLDMVjmLXSznEWuSL/MoqGGaaiVJDK4BtpoLkRlAzK3OMWpBoS0Jb8YJW1M5j8JgKghwQoyNC9PMCnDqB2gVsUoSw52TTTU4GDAKpZokhUU82DMio3yw4eNclyloJol1x8hyy7UgAIL9hmhr0o2pkgUpDwTcWE2yHEIAUBOHSTSR3IVa4dlyagvQmrwL5ii8sKXGMstddspzTtsuVOnuKNHcpI5oGlGdYNkAHhyTsIjCWc/HLZc98r0aqIULU0qyGtUugmIsL6IqzgogFVoHnFehQa3IR/fgYp3mD+7PH3uERk611tHC3Tl0cPLtu+8P1+GO/ZZKdQAiZCdlaNsY/VrOCnLPYFS2o3auF9CeYwSe81ByE/Q7tlnmHP03msu9d57/5sUwx8rlBGfWgBznwtiBRz9u6Vt5JuHOOi/Jdta+UM6br8vFdMqE3rK4b2YYect9Q3WSM8EdpnIVepOAcrIjy6DDx5xgm7ZxBg0fKuNIWwu8qVcOG9sQoD831rAhzFP3R7ELFa7wMVQHWd8VsXOM9XquNIi6WLm8fqj3GZ1aBvlx8hdxHXFcoZHHx889q6B96fujb1xJcCn7XJ7AW2GMLXneSlrpd2Icjk+37/+dJ8G21r8ObLBH1RDeh0nazLr+3Ja8lG6cGe4F9E+TohDDdU1lmw2feGGVKrkmpXPJyDXSSWqzXuAFfvgHEEYz+w=="))
    synthetic_key = b"synth-image-key!"
    other_key = b"synth-other-key!"

    def encrypted_image(payload, key=synthetic_key):
        return (b"\x07\x08V2\x08\x07" + (16).to_bytes(4, "little") + bytes(5)
                + aes_ecb_encrypt_pkcs7(key, payload[:16]) + payload[16:])

    def packed(storage, kind="image", resource=False):
        top, inner = (2, 1) if resource else (3, 4) if kind == "image" else (4, 8)
        nested = bytes([inner * 8 + 2, 32]) + storage.encode("ascii")
        return bytes([top * 8 + 2, len(nested)]) + nested

    storage = {name: hashlib.md5(("synthetic-storage/" + name).encode()).hexdigest()
               for name in ("v2", "video", "resource", "wxgf", "raw", "fallback")}
    encrypted_png = encrypted_image(image_bytes)
    encrypted_hint_image = encrypted_image(hint_image, hint_key)
    encrypted_sticker = aes_cbc_encrypt_pkcs7(sticker_key, sticker_key, sticker_bytes)
    encrypted_wxgf = encrypted_image(wxgf)
    raw_image = encrypted_image(image_bytes, other_key)
    raw_hd = encrypted_image(wxgf, other_key)
    pcm = io.BytesIO()
    with wave.open(pcm, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(24000)
        audio.writeframes(b"\x20\x00" * 2400)
    wave_bytes = pcm.getvalue()
    silk = synthetic_silk_fixture(bundle_dir=bundle_dir)
    texts = ("合成完整媒体正文 A < B & C\n🌿",
             f'<msg><img md5="{image_md5}" filename="{image_md5}.dat"/></msg>',
             '<msg><voicemsg voicelength="1000"/></msg>',
             '<msg><img md5="00000000000000000000000000000000"/></msg>',
             f'<msg><img md5="{image_md5}"/></msg>\n<msgsource><silence>1</silence></msgsource>',
             '<msg><videomsg/></msg>', '<msg><img/></msg>', '<msg><img/></msg>',
             '<msg><voicemsg voicelength="1000"/></msg>',
             '<msg><voicemsg voicelength="100"/></msg>', '<msg><img/></msg>', '<msg><img/></msg>')
    types = (1, 3, 34, 3, 3, 43, 3, 3, 34, 34, 3, 3)
    texts += (f'<msg><emoji md5="{sticker_md5}"/></msg>',
              f'<msg><img md5="{hint_md5}" filename="{hint_md5}.dat"/></msg>')
    types += (47, 3)
    blobs = {4: packed(storage["v2"]), 5: packed(storage["video"], "video"),
             7: packed(storage["wxgf"]), 10: packed(storage["raw"]), 11: packed(storage["fallback"])}
    source_hashes = {}
    database_reads, key_scans = [], []
    image_keys = chat_image_key.ValidatedImageKeyProvider(424242)
    actual_resolver = chat_media.ChatMediaResolver

    def synthetic_key_finder(pid, payload, **kwargs):
        if pid != 424242 or payload not in (encrypted_png, encrypted_wxgf, raw_image, raw_hd):
            raise AssertionError("self-test must use only its synthetic image sample")
        key_scans.append(pid)
        return synthetic_key if chat_image_key._valid_candidate(payload, synthetic_key) else None

    class SyntheticResolver(actual_resolver):
        def __init__(self, account, provider, **kwargs):
            if kwargs.get("image_key_provider") is not None:
                raise AssertionError("demo self-test must not create a real image-key provider")
            kwargs["image_key_provider"] = image_keys
            if image_keys.local_hints is None:
                image_keys.local_hints = chat_media_keys.LocalMediaKeyHints(account,
                    statistics_roots=(statistic_root,), account_username=hint_username)
            def tracked_provider(original, cancel=None):
                database_reads.append(Path(original).name)
                return provider(original, cancel)
            super().__init__(account, tracked_provider, **kwargs)

    def synthetic_sources(directory, cancel):
        shards, contact, avatar = base_sources(directory, cancel)
        table = "Msg_" + hashlib.md5(peer.encode("utf-8")).hexdigest()
        with closing(sqlite3.connect(shards[0])) as connection:
            connection.execute(f'DELETE FROM "{table}"')
            connection.execute(f'ALTER TABLE "{table}" ADD COLUMN packed_info_data BLOB')
            connection.executemany(f'INSERT INTO "{table}" VALUES(?,?,?,?,?,?,?,0,?)', (
                (index + 1, -1 if index == 9 else 9101 + index, types[index], index,
                 1 if index in (2, 8, 9) else 2, 1794009600 + index * 120, content, blobs.get(index))
                for index, content in enumerate(texts)))
            connection.commit()
        media_root = directory.parent / "demo-media"
        image_file = (media_root / "msg" / "attach" / hashlib.md5(peer.encode()).hexdigest()
                      / "2026-11" / "Img" / (image_md5 + ".dat"))
        image_file.parent.mkdir(parents=True)
        image_file.write_bytes(image_bytes)
        created_sources = [shards[0], contact, avatar, image_file]
        hint_file = image_file.parent / (hint_md5 + ".dat")
        hint_file.write_bytes(encrypted_hint_image)
        sticker_file = media_root / "business/emoticon/Persist" / sticker_md5[:2] / sticker_md5
        sticker_file.parent.mkdir(parents=True)
        sticker_file.write_bytes(encrypted_sticker)
        created_sources.extend((hint_file, sticker_file))
        for name, payload, suffix in (("v2", encrypted_png, ""), ("resource", image_bytes, ""),
                                     ("wxgf", encrypted_wxgf, ""), ("raw", raw_image, ""),
                                     ("fallback", raw_image, ""), ("fallback", raw_hd, "_h"),
                                     ("fallback", image_bytes, "_t")):
            path = image_file.parent.parent.parent / "2026-12" / "Img" / (storage[name] + suffix + ".dat")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(payload)
            created_sources.append(path)
        video_file = media_root / "msg" / "video" / "2026-12" / (storage["video"] + ".mp4")
        video_file.parent.mkdir(parents=True)
        video_file.write_bytes(video_bytes)
        created_sources.append(video_file)
        hardlink_db = media_root / "db_storage" / "hardlink" / "hardlink.db"
        hardlink_db.parent.mkdir(parents=True)
        with closing(sqlite3.connect(hardlink_db)) as connection:
            connection.execute("CREATE TABLE dir2id(username TEXT)")
            connection.executemany("INSERT INTO dir2id(rowid,username) VALUES(?,?)",
                                   ((7, hashlib.md5(peer.encode()).hexdigest()), (11, "2026-12")))
            connection.execute("CREATE TABLE image_hardlink_info_v3("
                               "md5 TEXT,file_name TEXT,dir1 INTEGER,dir2 INTEGER)")
            connection.execute("INSERT INTO image_hardlink_info_v3 VALUES(?,?,7,11)",
                               (image_md5, storage["v2"] + ".dat"))
            connection.commit()
        created_sources.append(hardlink_db)
        resource_db = media_root / "db_storage" / "message" / "message_resource.db"
        resource_db.parent.mkdir(parents=True)
        with closing(sqlite3.connect(resource_db)) as connection:
            connection.execute("CREATE TABLE ChatName2Id(user_name TEXT)")
            connection.execute("INSERT INTO ChatName2Id(rowid,user_name) VALUES(7,?)", (peer,))
            connection.execute("CREATE TABLE MessageResourceInfo(chat_id INTEGER,message_local_id INTEGER,"
                               "message_create_time INTEGER,message_local_type INTEGER,packed_info BLOB)")
            connection.execute("INSERT INTO MessageResourceInfo VALUES(7,7,?,3,?)",
                               (1794009600 + 6 * 120, packed(storage["resource"], resource=True)))
            connection.commit()
        created_sources.append(resource_db)
        voice_db = media_root / "db_storage" / "message" / "media_17.db"
        with closing(sqlite3.connect(voice_db)) as connection:
            connection.execute("CREATE TABLE VoiceInfo(message_svr_id INTEGER,voice_data BLOB)")
            connection.execute("INSERT INTO VoiceInfo VALUES(?,?)", (9103, silk))
            connection.commit()
        plain_voice_db = voice_db.with_name("media.db")
        with closing(sqlite3.connect(plain_voice_db)) as connection:
            connection.execute("CREATE TABLE VoiceInfo(svr_id INTEGER,voice_data BLOB)")
            connection.executemany("INSERT INTO VoiceInfo VALUES(?,?)", ((9109, silk), (-1, wave_bytes)))
            connection.commit()
        created_sources.extend((voice_db, plain_voice_db))
        for source in created_sources:
            source_hashes[source] = hashlib.sha256(source.read_bytes()).hexdigest()
        return shards, contact, avatar

    backend._demo_chat_sources = synthetic_sources
    try:
        connected = _wait_for_job(backend, backend.connect({"account_id": "demo-personal"}))
        if connected["state"] != "succeeded":
            raise RuntimeError("media synthetic connect failed")
        binding = {key: backend.status()[key] for key in ("account_id", "source_generation")}
        prepared = _wait_for_job(backend, backend.dispatch("chat.prepare_cache", {
            **binding, "load_mode": "on_demand"}))
        params = {**binding, "cache_revision": prepared["result"]["cache_revision"]}
        conversation = next(row for row in backend.dispatch("chat.conversations", params)["items"]
                            if row["username"] == peer)
        read_params = {**params, "conversation_id": conversation["id"]}
        ready = backend.dispatch("chat.prepare_conversation", read_params)
        if ready.get("job"):
            _wait_for_job(backend, ready["job"])
        backend.dispatch("chat.messages", {**read_params, "date": "2024-02-29"})
        before = list(backend._chat_revision.cache.iter_messages(conversation["id"]))
        with mock.patch.object(chat_media, "ChatMediaResolver", new=SyntheticResolver), \
                mock.patch.object(chat_image_key, "find_image_key", new=synthetic_key_finder), \
                mock.patch.object(chat_image_key, "windows_api", side_effect=AssertionError("no live process API")):
            exported = _wait_for_job(backend, backend.dispatch("chat.export", {
                **params, "scope": "current", "selected_ids": [conversation["id"]],
                "formats": ["html", "json"], "output": str(root / "media-products")}), timeout=20)
        saved = exported["result"]
        product = Path(saved["output"])
        payload = json.loads(Path(saved["json_path"]).read_text("utf-8"))
        checks["chat_media_complete_export"] = (
            exported["state"] in ("succeeded", "partial")
            and saved["counts"]["messages"] == len(payload["messages"]) == len(texts)
            and [item["content"] for item in payload["messages"]] == list(texts)
            and [{key: value for key, value in record.items() if key != "media_assets"}
                 for record in payload["messages"]] == [entry["record"] for entry in before]
            and Path(saved["html_path"]).is_file())
        image = payload["messages"][1]["media_assets"][0]
        checks["chat_media_image_file"] = (image["kind"] == "image" and image["status"] == "available"
            and image["mime_type"] == "image/png" and (product / image["path"]).read_bytes() == image_bytes)
        voice = payload["messages"][2]["media_assets"][0]
        with wave.open(io.BytesIO((product / voice["path"]).read_bytes()), "rb") as audio:
            frames, rate, channels = audio.getnframes(), audio.getframerate(), audio.getnchannels()
        checks["chat_media_voice_files"] = (voice["status"] == "available"
            and voice["mime_type"] == "audio/wav" and (frames, rate, channels) == (24000, 24000, 1)
            and (product / voice["original_path"]).read_bytes() == silk)
        messages = payload["messages"]
        packed_image = messages[4]["media_assets"][0]
        checks["chat_media_packed_image"] = (messages[4]["media_reference"]["md5"] == storage["v2"]
            and messages[4]["media_reference"]["source"] == "message_packed_info"
            and messages[4]["content_text"] == "[图片]" and packed_image["status"] == "available")
        checks["chat_media_v2_image"] = ((product / packed_image["path"]).read_bytes() == image_bytes
            and chat_media.decode_v2(encrypted_png, synthetic_key) == image_bytes)
        original_md5 = chat_media.ChatMediaResolver._references("image", messages[4])[1]
        checks["chat_media_v3_hardlink"] = (storage["v2"] != image_md5
            and original_md5 == image_md5
            and hashlib.md5((product / packed_image["path"]).read_bytes()).hexdigest() == original_md5
            and packed_image["quality"] == "full_image"
            and packed_image["full_image_status"] == "available" and "hardlink.db" in database_reads)
        video = messages[5]["media_assets"][0]
        checks["chat_media_packed_video"] = (messages[5]["media_reference"]["kind"] == "video"
            and messages[5]["media_reference"]["md5"] == storage["video"]
            and video["status"] == "available" and video["mime_type"] == "video/mp4"
            and (product / video["path"]).read_bytes() == video_bytes)
        associated = messages[6]["media_assets"][0]
        checks["chat_media_resource_binding"] = ("media_reference" not in messages[6]
            and messages[6]["local_id"] == "7" and associated["status"] == "available"
            and "message_resource.db" in database_reads
            and (product / associated["path"]).read_bytes() == image_bytes)
        converted = messages[7]["media_assets"][0]
        with Image.open(product / converted["path"]) as picture:
            picture.load()
            checks["chat_media_wxgf_conversion"] = (converted["status"] == "available"
                and picture.format == "PNG" and picture.size == (32, 24)
                and all(abs(a - b) < 8 for a, b in zip(picture.convert("RGB").getpixel((1, 1)), (10, 125, 35))))
        checks["chat_media_wxgf_conversion"] = (checks["chat_media_wxgf_conversion"]
            and (product / converted["original_path"]).read_bytes() == wxgf)
        plain_voice = messages[8]["media_assets"][0]
        checks["chat_media_plain_voice_database"] = (plain_voice["status"] == "available"
            and (product / plain_voice["path"]).read_bytes() == (product / voice["path"]).read_bytes()
            and "media.db" in database_reads)
        signed_voice = messages[9]["media_assets"][0]
        checks["chat_media_signed_voice_id"] = (messages[9]["server_id"] == "-1"
            and signed_voice["status"] == "available"
            and (product / signed_voice["path"]).read_bytes() == wave_bytes)
        raw = messages[10]["media_assets"][0]
        fallback = messages[11]["media_assets"][0]
        checks["chat_media_original_sources"] = (raw["status"] == "unsupported" and raw["path"] is None
            and raw["error_code"] == "image_key_not_resident"
            and (product / raw["original_path"]).read_bytes() == raw_image
            and fallback["status"] == "available" and fallback["quality"] == "thumbnail"
            and (product / fallback["path"]).read_bytes() == image_bytes
            and (product / fallback["original_path"]).read_bytes() == raw_image
            and len(fallback.get("recovery_sources", [])) == 1
            and (product / fallback["recovery_sources"][0]["path"]).read_bytes() == raw_hd)
        sticker = messages[12]["media_assets"][0]
        local_hint_image = messages[13]["media_assets"][0]
        checks["chat_media_sticker_cache"] = (sticker["status"] == "available" and sticker["kind"] == "sticker"
            and sticker["path"].startswith("resources/stickers/")
            and (product / sticker["path"]).read_bytes() == sticker_bytes)
        checks["chat_media_local_key_hints"] = (local_hint_image["status"] == "available"
            and (product / local_hint_image["path"]).read_bytes() == hint_image
            and image_keys.local_hints is not None)
        wrong_account_key = hashlib.md5(f"{hint_code}wxid_synthetic_other".encode()).hexdigest()[:16].encode()
        checks["chat_media_hint_account_validation"] = image_keys.local_hints.image_material(
            encrypted_image(hint_image, wrong_account_key)) is None
        resources = saved.get("resources", [])
        resource_paths = {resource["relative_path"] for resource in resources}
        media_paths = set()
        for message in messages:
            for asset in message.get("media_assets", []):
                media_paths.update(asset[key] for key in ("path", "original_path") if asset.get(key))
                media_paths.update(item["path"] for item in asset.get("recovery_sources", []))
        checks["chat_media_resource_inventory"] = (len(resources) >= 3
            and media_paths <= resource_paths
            and all(resource["relative_path"].startswith("resources/")
                    and Path(resource["path"]).is_relative_to(product)
                    and Path(resource["path"]).stat().st_size == resource["byte_length"]
                    and hashlib.sha256(Path(resource["path"]).read_bytes()).hexdigest() == resource["sha256"]
                    for resource in resources)
            and all(asset.get("path", "").startswith("resources/avatars/")
                    and "data_uri" not in asset and (product / asset["path"]).is_file()
                    for asset in payload["assets"].values())
            and all(hashlib.sha256(path.read_bytes()).hexdigest() == digest
                    for path, digest in source_hashes.items()))
        missing = payload["messages"][3]["media_assets"][0]
        checks["chat_media_statuses"] = (missing["status"] == "missing" and bool(missing["reason"])
            and missing["path"] is None and saved.get("partial") is True
            and saved["resource_counts"]["media_unavailable"] >= 1
            and any(item["code"] == "chat_media_incomplete" and "图片" in item["message"]
                    and "微信当前未驻留图片密钥" in item["message"] for item in saved["warnings"])
            and any(item["error_code"] == "image_key_not_resident" for item in saved["media_issues"])
            and payload["media_issues"] == saved["media_issues"])
        image_keys.clear()
        checks["chat_media_synthetic_key_lifetime"] = (1 <= len(key_scans) <= 2
            and not image_keys._keys and synthetic_key.decode() not in json.dumps(payload)
            and hint_key.decode() not in json.dumps(payload) and image_keys.local_hints._closed
            and not image_keys.local_hints._materials and not image_keys.local_hints._sticker_keys)
        details.update(resource_count=len(resources), voice_frames=frames, voice_sample_rate=rate,
                       resources_separate=True, synthetic_key_scans=len(key_scans), source_files=len(source_hashes))
    except Exception as error:
        details["error_type"] = type(error).__name__
    finally:
        image_keys.clear()
        backend.shutdown()
    return checks, details


def _moments_preview_selftest(backend, album_id):
    names = ("moments_preview_reader", "moments_preview_local_png", "moments_preview_avatar",
             "moments_preview_remote_opt_in", "moments_preview_source_bound")
    checks = dict.fromkeys(names, False)
    details = {"synthetic_only": True}
    try:
        source = {key: backend.status()[key] for key in ("account_id", "source_generation")}
        catalog = backend.list_items({**source, "domain": "moments"})
        catalog_album = next(item for item in catalog["items"] if item["id"] == album_id)
        scope = {**source, "album_id": album_id, "preview_revision": catalog["preview_revision"]}

        def asset(identifier, allow_remote=False):
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                result = backend.dispatch("moments.asset", {**scope, "asset_id": identifier, "allow_remote": allow_remote})
                if result["status"] != "loading":
                    return result
                time.sleep(0.01)
            return result

        catalog_avatar = asset(catalog_album["avatar_asset_id"])
        catalog_posts_blocked = False
        try:
            backend.dispatch("moments.posts", scope)
        except BackendError as error:
            catalog_posts_blocked = error.code == "preview_not_ready"
        prepared = backend.dispatch("moments.prepare_album", {**source, "album_id": album_id})
        if prepared["job"]:
            _wait_for_job(backend, prepared["job"])
        ready = backend.dispatch("moments.prepare_album", {**source, "album_id": album_id})
        scope = {**source, "album_id": album_id, "preview_revision": ready["preview_revision"]}
        page = backend.dispatch("moments.posts", {**scope, "limit": 20})
        next_page = backend.dispatch("moments.posts", {**scope, "limit": 20, "cursor": page["next_cursor"]})
        search = backend.dispatch("moments.posts", {**scope, "query": "第 35 条动态"})
        day = dt.datetime.fromtimestamp(page["items"][0]["timestamp"], dt.timezone(dt.timedelta(hours=8))).date().isoformat()
        dated = backend.dispatch("moments.posts", {**scope, "date_from": day, "date_to": day})
        months = backend.dispatch("moments.months", scope)
        anchor_id = next_page["items"][10]["post_id"]
        anchored = backend.dispatch("moments.posts", {**scope, "anchor_id": anchor_id})
        previous = backend.dispatch("moments.posts", {**scope, "cursor": anchored["previous_cursor"]})
        filters_bound = False
        searched_page = backend.dispatch("moments.posts", {**scope, "query": "合成演示", "limit": 1})
        try:
            backend.dispatch("moments.posts", {**scope, "cursor": searched_page["next_cursor"], "limit": 1})
        except BackendError as error:
            filters_bound = error.code == "invalid_cursor"
        checks["moments_preview_reader"] = (ready["ready"] and page["total"] == 40
            and len(page["items"]) == len(next_page["items"]) == 20 and next_page["next_cursor"] is None
            and page["items"][0]["likes_total"] == 60 and page["items"][0]["comments_total"] == 40
            and all("_media" not in post for post in page["items"])
            and search["total"] == 1 and search["post_count"] == 40
            and "第 35 条动态" in search["items"][0]["text"]
            and dated["total"] == 1 and dated["post_count"] == 40
            and dated["date_from"] == dated["date_to"] == day
            and months["months_complete"] and months["post_count"] == 40 and months["unknown_time_count"] == 1
            and sum(item["post_count"] for item in months["items"]) == 39
            and months["timezone"] == "UTC+08:00"
            and anchored["anchor_id"] == anchor_id and anchored["items"][0]["post_id"] == anchor_id
            and [post["record_index"] for post in previous["items"]] == list(range(10, 30))
            and filters_bound)

        images = page["items"][0]["media"]
        local = asset(images[0]["asset_id"])
        avatar = asset(ready["album"]["avatar_asset_id"])
        missing = asset(images[1]["asset_id"])
        remote = asset(images[1]["asset_id"], True)
        checks["moments_preview_local_png"] = (local["status"] == "available" and local["asset"]["width"] >= 640
            and local["asset"]["height"] >= 420 and local["text"].startswith("data:image/png;base64,"))
        checks["moments_preview_avatar"] = (catalog_posts_blocked and catalog_avatar["status"] == "available"
            and catalog_avatar["asset"]["source"] == "local_avatar"
            and catalog_album["moments_avatar"]["asset_id"] == ready["album"]["avatar_asset_id"]
            and avatar == catalog_avatar and avatar["asset"]["width"] == 256 and avatar["asset"]["height"] == 256)
        checks["moments_preview_remote_opt_in"] = (missing["status"] == "missing" and missing["can_load_remote"]
            and remote["status"] == "available" and remote["asset"]["synthetic"] is True)
        try:
            backend.dispatch("moments.posts", {**scope, "source_generation": source["source_generation"] + 1})
        except BackendError as error:
            checks["moments_preview_source_bound"] = error.code == "stale_source"
        details.update(post_count=page["total"], media_count=ready["album"]["media_count"],
                       thumbnail_dimensions=[local["asset"]["width"], local["asset"]["height"]])
    except Exception as error:
        details["error_type"] = type(error).__name__
    return checks, details


def self_test(bundle_dir=None):
    """Exercise the pipe and real module imports without a live account."""
    checks = {}
    details = {}
    try:
        for name in ("engine", "decrypt_service", "chat_export", "contact_export",
                     "build_moments_archive",
                     "analysis_export", "analysis_view", "brand_assets",
                     "wx_isaac64", "wx_crypto", "wx_zstd",
                     "desktop_chat", "desktop_moments", "chat_cache", "chat_profiles", "chat_archive", "chat_content",
                     "chat_source_cache", "chat_archive_resources", "chat_media", "chat_voice", "chat_media_index",
                     "chat_image_key", "chat_image_conversion", "chat_media_keys"):
            importlib.import_module(name)
        checks["backend_imports"] = True
    except Exception as error:
        checks["backend_imports"] = False
        details["backend_imports"] = type(error).__name__
    checks["no_tk"] = "tkinter" not in sys.modules and "customtkinter" not in sys.modules
    try:
        from _paths import runtime_root, web_asset_path
        import wx_crypto
        import wx_isaac64

        bundle = runtime_root(bundle_dir)
        required_templates = ("tokens.css", "moments.css", "moments.js")
        required = ("assets/brand/app-mark.svg", "assets/brand/app-mark-small.svg",
                    "resources/silk/silk_codec.exe", "resources/silk/SILK-LICENSE.txt",
                    "resources/image/runtime/ffmpeg.exe")
        checks["resources"] = (
            all(web_asset_path(name, bundle).is_file() for name in required_templates)
            and all((bundle / name).is_file() for name in required)
        )
        manifest_path = bundle / "resources" / "resource-manifest.json"
        if manifest_path.is_file():
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            checked_count = 0
            valid = True
            for entry in manifest["files"]:
                path = (bundle / "resources" / entry["path"]).resolve()
                if not path.is_relative_to(bundle / "resources"):
                    valid = False
                    break
                if not path.is_file():
                    # 精简版已用纯 Python wx_isaac64 替代 node.exe / wechat_wasm 且无需随包携带源码归档
                    if entry["path"].startswith(("node.exe", "NODE-LICENSE", "wechat_wasm/", "silk/silk-sdk-", "silk/silk_codec.c")):
                        continue
                    valid = False
                    break
                digest = hashlib.sha256()
                with path.open("rb") as stream:
                    for block in iter(lambda: stream.read(1024 * 1024), b""):
                        digest.update(block)
                valid = valid and digest.hexdigest() == entry["sha256"]
                checked_count += 1
            checks["resource_hashes"] = valid and checked_count > 0
        else:
            checks["resource_hashes"] = checks["resources"]
        # 保留 node_wasm 检查键名兼容旧自检协议，底层改由纯 Python wx_isaac64 + 原生 CNG AES 校验
        checks["node_wasm"] = wx_isaac64.self_check() and wx_crypto.self_check()
        from chat_voice import voice_selftest
        codec_report = voice_selftest(bundle)
        checks["chat_silk_voice_decode"] = codec_report["ok"]
        details["chat_silk_voice"] = codec_report
    except Exception as error:
        checks["resources"] = False
        checks["chat_silk_voice_decode"] = False
        details["resources"] = type(error).__name__
    try:
        with tempfile.TemporaryDirectory(prefix="moments-desktop-selftest-") as temporary:
            root = Path(temporary)
            events = []
            backend = DesktopBackend(demo=True, data_dir=root / "state", bundle_dir=bundle_dir, event_sink=events.append)
            try:
                connected = _wait_for_job(backend, backend.connect({"account_id": "demo-personal"}))
                checks["demo_connect"] = connected["state"] == "succeeded"
                read = _wait_for_job(backend, backend.start_job({"action": "read", "domain": "chat"}))
                rows = backend.list_items({"domain": "chat"})
                checks["demo_read"] = read["state"] == "succeeded" and rows["loaded"] and rows["total"] > 0
                exported = _wait_for_job(backend, backend.start_job({"domain": "chat", "scope": "selected",
                                          "selected_ids": [rows["items"][0]["id"]], "output": str(root / "exports"), "analysis": True}))
                path = Path((exported.get("result") or {}).get("html_path", ""))
                checks["demo_export"] = (exported["state"] == "succeeded" and path.is_file()
                                          and "合成" in path.read_text(encoding="utf-8"))
                from analysis_export import TABLES, check_dataset
                dataset = check_dataset(path.parent, account_id="demo-personal", domain="chat", demo=True)
                location = backend.open_archive_info({"account_id": "demo-personal", "job_id": exported["id"]})
                checks["demo_analysis"] = (dataset["counts"]["records"] > 0 and dataset["counts"]["conversations"] == 1
                    and Path(location["analysis_path"]).is_file() and Path(location["data_path"]).is_dir())
                full = _wait_for_job(backend, backend.start_job({"domain": "full", "output": str(root / "exports"),
                                                                 "analysis": True}), timeout=20)
                full_root = Path(full["result"]["output"])
                combined = check_dataset(full_root, account_id="demo-personal", domain="full", demo=True)
                checks["demo_account_analysis"] = (full["state"] == "succeeded" and (full_root / "analysis.html").is_file()
                    and set(combined["covered_domains"]) == {"chat"}
                    and set(combined["counts"]) == set(TABLES)
                    and combined["counts"]["records"] > 0 and combined["counts"]["identities"] > 0)
                albums = backend.list_items({"domain": "moments"})["items"]
                single_album = _wait_for_job(backend, backend.start_job({
                    "domain": "moments", "selected_ids": [albums[0]["id"]], "output": str(root / "single-products"), "analysis": True}))
                album_root = Path(single_album["result"]["output"])
                checks["moments_default_single_directory"] = (single_album["state"] == "succeeded"
                    and single_album["plan"]["scope"] == "current"
                    and album_root.name.startswith("朋友圈_") and (album_root / "index.html").is_file()
                    and single_album["result"]["counts"]["albums"] == 1)
                album_location = backend.open_archive_info({"job_id": single_album["id"]})
                checks["moments_analysis_disabled"] = (single_album["plan"]["analysis"] is False
                    and not (album_root / "analysis.html").exists() and not (album_root / "data").exists()
                    and "data-analysis-entry" not in (album_root / "index.html").read_text(encoding="utf-8")
                    and not album_location.get("analysis_path") and not album_location.get("data_path"))
                checks["moments_analysis_preference_preserved"] = backend.describe()["settings"]["analysis"] is True
                preview_checks, preview_details = _moments_preview_selftest(backend, albums[-1]["id"])
                checks.update(preview_checks)
                details["moments_preview_fixture"] = preview_details
                binding = {key: backend.status()[key] for key in ("account_id", "source_generation")}
                cached = _wait_for_job(backend, backend.dispatch("chat.prepare_cache", binding))
                cache_params = {**binding, "cache_revision": cached["result"]["cache_revision"]}
                conversations = backend.dispatch("chat.conversations", cache_params)
                read_params = {**cache_params, "conversation_id": conversations["items"][0]["id"]}
                messages = backend.dispatch("chat.messages", {**read_params, "limit": 1})
                checks["chat_reader"] = (cached["state"] == "succeeded" and messages["total"] == 4
                                          and "合成" in messages["items"][0]["record"]["content"])
                measured = [event["data"].get("progress_detail", {}) for event in events
                            if event.get("event") == "job" and event["data"].get("id") == cached["id"]]
                checks["chat_measured_progress"] = (any(detail.get("unit") == "messages"
                    and detail.get("completed") == detail.get("total") == 12 for detail in measured)
                    and "elapsed_seconds" in cached["progress_detail"]
                    and cached["progress_detail"]["eta_seconds"] is None)
                found = backend.dispatch("chat.search", {**read_params, "query": "JSON"})
                checks["chat_search"] = found["total"] == 1
                complete_messages = backend.dispatch("chat.messages", read_params)["items"]
                protocol_messages = [item for item in complete_messages
                                     if item["record"]["content_format"] == "wechat_xml"]
                checks["chat_protocol_cleaned"] = (len(protocol_messages) == 2
                    and all(item["record"]["content_parse_status"] == "ok"
                            and item["record"]["content"] != item["record"]["content_text"]
                            and "synthetic-protocol-" not in item["record"]["content_text"] for item in protocol_messages)
                    and protocol_messages[-1]["record"]["content_fields"].get("app_type") == 57
                    and protocol_messages[-1]["record"]["content_fields"]["quote"]["content"] == "原消息：普通正文 A < B & C\n🌿"
                    and backend.dispatch("chat.search", {**read_params, "query": "synthetic-protocol-"})["total"] == 0)
                cleaned = backend.dispatch("chat.record", {**read_params,
                    "message_id": protocol_messages[0]["message_id"], "field": "content_text"})
                checks["chat_clean_record"] = cleaned["text"] == protocol_messages[0]["record"]["content_text"]
                independent = _wait_for_job(backend, backend.dispatch("chat.export", {
                    **cache_params, "selected_ids": [read_params["conversation_id"]], "formats": ["html", "json"], "output": str(root / "standalone")}))
                saved = independent["result"]
                json_payload = json.loads(Path(saved["json_path"]).read_text(encoding="utf-8"))
                checks["chat_independent_export"] = (independent["state"] == "succeeded"
                    and saved["counts"]["files"] == 2 and len(json_payload["messages"]) == 4
                    and bool(json_payload["assets"]) and Path(saved["html_path"]).is_file())
                checks["chat_default_single_directory"] = (independent["plan"]["scope"] == "current"
                    and Path(saved["output"]).name.startswith("聊天记录_")
                    and Path(saved["html_path"]) == Path(saved["output"]) / "index.html"
                    and Path(saved["json_path"]) == Path(saved["output"]) / "messages.json")
                checks["chat_export_content_fields"] = (json_payload["messages"] == [item["record"] for item in complete_messages]
                    and [item["content_text"] for item in json_payload["display_messages"]]
                        == [item["record"]["content_text"] for item in complete_messages])
                reading = _wait_for_job(backend, backend.dispatch("chat.export", {
                    **cache_params, "selected_ids": [read_params["conversation_id"]], "output": str(root / "reading-only")}))
                reading_result = reading["result"]
                reading_root = Path(reading_result["output"])
                checks["chat_reading_only_default"] = (reading["state"] == "succeeded"
                    and reading["plan"]["formats"] == ["html"]
                    and reading_result["counts"]["files"] == 1 and reading_result["counts"]["messages"] == 4
                    and Path(reading_result["html_path"]) == reading_root / "index.html"
                    and not reading_result["json_path"] and not list(reading_root.rglob("messages.json")))
                reading_resources = reading_result.get("resources", [])
                checks["chat_reading_only_resources"] = (bool(reading_resources)
                    and any(item["relative_path"].startswith("resources/avatars/") for item in reading_resources)
                    and all(Path(item["path"]).is_relative_to(reading_root)
                            and Path(item["path"]).stat().st_size == item["byte_length"]
                            and hashlib.sha256(Path(item["path"]).read_bytes()).hexdigest() == item["sha256"]
                            for item in reading_resources))
                all_chat = _wait_for_job(backend, backend.dispatch("chat.export", {
                    **cache_params, "scope": "all", "formats": ["html", "json"], "output": str(root / "batch-products")}))
                checks["chat_all_independent_directories"] = (all_chat["state"] == "succeeded"
                    and all_chat["result"]["counts"]["conversations"] == 3
                    and all_chat["result"]["counts"]["messages"] == 12
                    and len({group["path"] for group in all_chat["result"]["groups"]}) == 3
                    and all(Path(group["path"]).name.startswith("聊天记录_")
                            and (Path(group["path"]) / "index.html").is_file()
                            and (Path(group["path"]) / "messages.json").is_file()
                            for group in all_chat["result"]["groups"]))
                checks["job_events"] = any(e.get("event") == "job" and e["data"]["state"] == "succeeded" for e in events)
            finally:
                backend.shutdown()
            calendar_checks, calendar_details = _calendar_group_selftest(root, bundle_dir)
            checks.update(calendar_checks)
            details["chat_calendar_fixture"] = calendar_details
            output = io.StringIO()
            requests = "\n".join(json.dumps(x) for x in (
                {"id": "a", "method": "describe", "params": {}},
                {"id": "b", "method": "no_such_method", "params": {}},
                {"id": "c", "method": "shutdown", "params": {}})) + "\n"
            serve(io.StringIO(requests), output, demo=True, data_dir=root / "pipe-state", bundle_dir=bundle_dir)
            packets = [json.loads(line) for line in output.getvalue().splitlines()]
            checks["jsonl_protocol"] = ([p["id"] for p in packets] == ["a", "b", "c"]
                                         and packets[0]["result"]["protocol_version"] == PROTOCOL_VERSION
                                         and packets[1]["error"]["code"] == "unknown_method"
                                         and packets[2]["result"]["closed"])
            checks.update(_chat_on_demand_selftest(root))
            checks.update(_persistent_decrypt_reuse_selftest(root))
            media_checks, media_details = _chat_media_selftest(root, bundle_dir)
            checks.update(media_checks)
            details["chat_media_fixture"] = media_details
    except Exception as error:
        checks["synthetic_flow"] = False
        details["synthetic_flow"] = type(error).__name__
    return {"ok": all(checks.values()), "version": APP_VERSION, "protocol_version": PROTOCOL_VERSION,
            "checks": checks, "details": details, "frozen": bool(getattr(sys, "frozen", False))}


def main(argv=None):
    parser = argparse.ArgumentParser(description=f"{APP_NAME} MyGO 后台助手")
    parser.add_argument("--demo", action="store_true", help="仅使用明确标识的合成数据")
    parser.add_argument("--data-dir", type=Path, help="后台设置与临时会话目录")
    parser.add_argument("--bundle-dir", type=Path, help="固定解码与页面资源所在目录")
    parser.add_argument("--cache-dir", type=Path, help="持久解密数据库缓存，默认位于软件目录")
    parser.add_argument("--self-test", action="store_true", help="仅用临时合成数据验证接口后退出")
    args = parser.parse_args(argv)
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="strict")
    if args.self_test:
        with redirect_stdout(sys.stderr):
            report = self_test(args.bundle_dir)
        JsonLineWriter(sys.stdout).send({"id": "self-test", "result": report})
        return 0 if report["ok"] else 1
    try:
        serve(sys.stdin, sys.stdout, demo=args.demo, data_dir=args.data_dir, bundle_dir=args.bundle_dir,
              cache_dir=args.cache_dir)
    except (BrokenPipeError, KeyboardInterrupt):
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
