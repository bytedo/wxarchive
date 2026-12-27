r"""Offline engine QA with real SQLite/WAL fixtures and no Weixin UI actions.

Run from the project root with the project virtualenv:
    .venv\Scripts\python.exe -m unittest discover -s tests -v

The opt-in current-account scan is disabled by default and never downloads media:
    set MOMENTS_REAL_SCAN=1
    ... -m unittest tests.test_engine.RealAccountReadOnlyTest -v
"""
from __future__ import annotations

import contextlib
import ctypes
import ctypes.util
import hashlib
import hmac
import importlib
import io
import json
import os
from pathlib import Path
import queue
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from types import SimpleNamespace
import xml.etree.ElementTree as ET

APP_DIR = Path(__file__).resolve().parents[1]
TEST_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(APP_DIR))
sys.path.insert(0, str(APP_DIR / "backend"))
import batch_sns_export as batch
import sns_snapshot as snapshots
from wx_crypto import aes_cbc_encrypt

PAGE = 4096
RESERVE = 80
SYNTHETIC_KEY = bytes(range(32))
SYNTHETIC_SALT = bytes(range(16, 32))


def temp_workspace():
    return tempfile.TemporaryDirectory(prefix="QA 中文 space ", dir=TEST_DIR)


def sqlite_with_reserve(path: Path) -> None:
    """Use SQLite's actual reserve-bytes file control, rather than fake pages."""
    candidates = [Path(sys.base_prefix) / "DLLs" / "sqlite3.dll"]
    library = next((str(p) for p in candidates if p.is_file()), None)
    library = library or ctypes.util.find_library("sqlite3")
    if not library:
        raise unittest.SkipTest("SQLite C library unavailable for reserved-page fixture")
    api = ctypes.CDLL(library)
    api.sqlite3_open.argtypes = [ctypes.c_char_p, ctypes.POINTER(ctypes.c_void_p)]
    api.sqlite3_open.restype = ctypes.c_int
    api.sqlite3_file_control.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int, ctypes.c_void_p]
    api.sqlite3_file_control.restype = ctypes.c_int
    api.sqlite3_exec.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    api.sqlite3_exec.restype = ctypes.c_int
    api.sqlite3_close.argtypes = [ctypes.c_void_p]
    api.sqlite3_close.restype = ctypes.c_int
    handle = ctypes.c_void_p()
    if api.sqlite3_open(str(path).encode("utf-8"), ctypes.byref(handle)):
        raise RuntimeError("Synthetic SQLite open failed")
    try:
        reserve = ctypes.c_int(RESERVE)
        if api.sqlite3_file_control(handle, b"main", 38, ctypes.byref(reserve)):
            raise RuntimeError("SQLite reserve-bytes file control failed")
        sql = b"PRAGMA page_size=4096;VACUUM;CREATE TABLE marker(value INTEGER);INSERT INTO marker VALUES(1);"
        if api.sqlite3_exec(handle, sql, None, None, None):
            raise RuntimeError("Synthetic SQLite schema creation failed")
    finally:
        api.sqlite3_close(handle)
    if path.read_bytes()[20] != RESERVE:
        raise RuntimeError("Synthetic SQLite reserve bytes were not applied")


def checksum(data: bytes, previous=(0, 0), *, big_endian=False):
    if len(data) % 8:
        raise ValueError("WAL checksum input must be a multiple of 8")
    values = struct.unpack((">" if big_endian else "<") + "I" * (len(data) // 4), data)
    first, second = previous
    for offset in range(0, len(values), 2):
        first = (first + values[offset] + second) & 0xFFFFFFFF
        second = (second + values[offset + 1] + first) & 0xFFFFFFFF
    return first, second


def encrypt_page(page: bytes, number: int) -> bytes:
    start = 16 if number == 1 else 0
    iv = bytes([number % 256]) * 16
    ciphertext = aes_cbc_encrypt(SYNTHETIC_KEY, iv, page[start:PAGE - RESERVE])
    prefix = SYNTHETIC_SALT if number == 1 else b""
    unsigned = prefix + ciphertext + iv
    mac = snapshots.mac_key(SYNTHETIC_KEY, SYNTHETIC_SALT)
    tag = hmac.new(mac, unsigned[start:] + struct.pack("<I", number), hashlib.sha512).digest()
    return unsigned + tag


def encrypt_database(database: bytes) -> bytes:
    return b"".join(encrypt_page(database[offset:offset + PAGE], offset // PAGE + 1)
                    for offset in range(0, len(database), PAGE))


def encrypted_wal(wal: bytes, *, uncommitted=False, corrupt_checksum=False) -> bytes:
    """Encrypt valid SQLite frames and recalculate the actual WAL checksum chain."""
    magic = struct.unpack(">I", wal[:4])[0]
    big_endian = magic == 0x377F0683
    previous = checksum(wal[:24], big_endian=big_endian)
    result = bytearray(wal[:24] + struct.pack(">2I", *previous))
    for offset in range(32, len(wal), 24 + PAGE):
        frame = wal[offset:offset + 24 + PAGE]
        if len(frame) != 24 + PAGE:
            break
        number, _size = struct.unpack(">2I", frame[:8])
        header = frame[:4] + (b"\0" * 4 if uncommitted else frame[4:8])
        page = encrypt_page(frame[24:], number)
        previous = checksum(header + page, previous, big_endian=big_endian)
        result += header + frame[8:16] + struct.pack(">2I", *previous) + page
    if corrupt_checksum:
        result[32 + 16] ^= 1
    return bytes(result)


@contextlib.contextmanager
def real_wal_fixture(directory: Path):
    source = directory / "sqlite source.db"
    sqlite_with_reserve(source)
    connection = sqlite3.connect(source)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA wal_autocheckpoint=0")
    connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    connection.execute("UPDATE marker SET value=2")
    connection.commit()
    try:
        database = source.read_bytes()
        journal = Path(str(source) + "-wal").read_bytes()
        assert len(journal) >= 32 + 24 + PAGE
        yield source, database, journal
    finally:
        connection.close()


def marker(path: Path) -> int:
    with contextlib.closing(sqlite3.connect(f"file:{path.resolve().as_posix()}?mode=ro&immutable=1", uri=True)) as connection:
        if connection.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise AssertionError("Synthetic snapshot integrity check failed")
        return connection.execute("SELECT value FROM marker").fetchone()[0]


def synthetic_content(username="selected_account", nickname="测试作者", tid=1, kind=1, media=0):
    root = ET.Element("SnsObject")
    timeline = ET.SubElement(root, "TimelineObject")
    for name, value in [("id", tid), ("username", username), ("createTime", 1720000000 + tid),
                        ("contentDesc", f"synthetic record {tid}"), ("private", 0)]:
        ET.SubElement(timeline, name).text = str(value)
    content = ET.SubElement(timeline, "ContentObject")
    ET.SubElement(content, "type").text = str(kind)
    media_list = ET.SubElement(content, "mediaList")
    for index in range(media):
        item = ET.SubElement(media_list, "media")
        ET.SubElement(item, "id").text = str(index + 100)
        ET.SubElement(item, "type").text = "2"
        ET.SubElement(item, "url").text = f"https://mmbiz.qpic.cn/synthetic/{tid}/{index}"
    local = ET.SubElement(root, "LocalExtraInfo")
    ET.SubElement(local, "nickname").text = nickname
    return ET.tostring(root, encoding="utf-8")


def profile_database(path: Path, *, media_count=1):
    """Match the actual local SNS table names, column names and XML nesting."""
    with contextlib.closing(sqlite3.connect(path)) as connection:
        connection.executescript("""
          CREATE TABLE SnsTimeLine(tid INTEGER PRIMARY KEY,user_name TEXT,content TEXT,pack_info_buf TEXT);
          CREATE TABLE SnsUserTimeLineBreakFlagV2(tid INTEGER,tid_heigh_bit INTEGER,tid_low_bit INTEGER,break_flag INTEGER,user_name TEXT);
        """)
        rows = [(1, "selected_account", synthetic_content(tid=1, media=media_count)),
                (2, "selected_account", synthetic_content(tid=2, kind=7)),
                (3, "unselected_account", synthetic_content("unselected_account", "另一作者", tid=3, media=1))]
        connection.executemany("INSERT INTO SnsTimeLine(tid,user_name,content) VALUES(?,?,?)", rows)
        connection.execute("INSERT INTO SnsUserTimeLineBreakFlagV2 VALUES(1,0,1,0,'selected_account')")
        connection.commit()


class SnapshotConsistencyTests(unittest.TestCase):
    def test_plain_database_includes_committed_wal(self):
        with temp_workspace() as temporary, real_wal_fixture(Path(temporary)) as (source, _database, _journal):
            output = Path(temporary) / "plain snapshot.db"
            snapshots.snapshot(0, source, output, callback=lambda _event: None)
            self.assertEqual(marker(output), 2, "Committed WAL changes were dropped from the plain snapshot")

    def encrypted_case(self, *, uncommitted=False, corrupt_checksum=False):
        with temp_workspace() as temporary, real_wal_fixture(Path(temporary)) as (_source, database, journal):
            path = Path(temporary) / "encrypted source.db"
            path.write_bytes(encrypt_database(database))
            Path(str(path) + "-wal").write_bytes(encrypted_wal(journal, uncommitted=uncommitted,
                                                            corrupt_checksum=corrupt_checksum))
            output = Path(temporary) / "snapshot.db"
            with mock.patch.object(snapshots, "find_sns_key", return_value=SYNTHETIC_KEY):
                try:
                    report = snapshots.snapshot(123, path, output, callback=lambda _event: None)
                except (ValueError, RuntimeError):
                    if corrupt_checksum:
                        return None, None
                    raise
            return marker(output), report

    def test_encrypted_committed_wal_is_applied(self):
        value, report = self.encrypted_case()
        self.assertEqual(value, 2)
        self.assertGreater(report["wal_frames"], 0)

    def test_encrypted_uncommitted_wal_is_ignored(self):
        value, _report = self.encrypted_case(uncommitted=True)
        self.assertEqual(value, 1)

    def test_encrypted_bad_wal_checksum_cannot_publish_new_data(self):
        value, _report = self.encrypted_case(corrupt_checksum=True)
        self.assertIn(value, (None, 1), "A WAL frame with invalid checksum was published as committed")

    def test_cancel_before_snapshot_preserves_previous_output(self):
        with temp_workspace() as temporary:
            output = Path(temporary) / "old snapshot.db"
            output.write_bytes(b"previous complete snapshot")
            stop = threading.Event()
            stop.set()
            with self.assertRaises(snapshots.SnapshotCancelled):
                snapshots.snapshot(0, Path(temporary) / "unused.db", output, cancel=stop)
            self.assertEqual(output.read_bytes(), b"previous complete snapshot")

    def test_corrupt_encrypted_page_preserves_previous_snapshot(self):
        with temp_workspace() as temporary, real_wal_fixture(Path(temporary)) as (_source, database, _journal):
            path = Path(temporary) / "corrupt encrypted source.db"
            corrupted = bytearray(encrypt_database(database))
            corrupted[64] ^= 1
            path.write_bytes(corrupted)
            output = Path(temporary) / "old snapshot.db"
            output.write_bytes(b"previous complete snapshot")
            with mock.patch.object(snapshots, "find_sns_key", return_value=SYNTHETIC_KEY):
                with self.assertRaises(ValueError):
                    snapshots.snapshot(123, path, output, callback=lambda _event: None)
            self.assertEqual(output.read_bytes(), b"previous complete snapshot")


class ExportIsolationTests(unittest.TestCase):
    def test_actual_schema_target_query_excludes_other_authors(self):
        with temp_workspace() as temporary:
            database = Path(temporary) / "sns.db"
            profile_database(database)
            ordinary, extra, flags = batch.load_posts(database, "selected_account")
            self.assertEqual([post["id"] for post in ordinary], ["1"])
            self.assertEqual([post["id"] for post in extra], ["2"])
            self.assertTrue(all(post["username"] == "selected_account" for post in ordinary + extra))
            self.assertEqual(flags, [(0, 1)])
            self.assertEqual(batch.load_posts(database, "selected_account' OR 1=1 --"), ([], [], []))

    def test_mismatched_xml_author_never_enters_selected_export(self):
        with temp_workspace() as temporary:
            database = Path(temporary) / "sns.db"
            profile_database(database)
            with contextlib.closing(sqlite3.connect(database)) as connection:
                connection.execute("INSERT INTO SnsTimeLine(tid,user_name,content) VALUES(?,?,?)",
                                   (4, "selected_account", synthetic_content("unselected_account", tid=4)))
                connection.commit()
            try:
                ordinary, extra, _flags = batch.load_posts(database, "selected_account")
            except ValueError:
                return  # Rejecting an inconsistent cache row is also safe.
            self.assertTrue(all(post["username"] == "selected_account" for post in ordinary + extra),
                            "A mismatched cache row exposed a different XML author")

    def test_mid_export_cancel_preserves_existing_manifest(self):
        with temp_workspace() as temporary:
            directory = Path(temporary)
            database = directory / "sns.db"
            profile_database(database)
            output = directory / "archive"
            output.mkdir()
            manifest = output / "manifest.json"
            old = b'{"complete":true,"revision":"previous"}'
            manifest.write_bytes(old)
            stop = threading.Event()

            def cancel_when_download_starts(event):
                if event.get("type") == "phase" and event.get("phase") == "download":
                    stop.set()

            with mock.patch.object(batch, "prepare_decoder"), mock.patch.object(batch, "save_media") as save:
                with self.assertRaises(batch.ExportCancelled):
                    batch.export(database, "selected_account", output, directory / "wasm", workers=1,
                                 cancel=stop, callback=cancel_when_download_starts)
                save.assert_not_called()
            self.assertEqual(manifest.read_bytes(), old)
            self.assertFalse(list(output.rglob("*.part")))


class FakeStop:
    """A deterministic Event substitute that advances the watch debounce clock."""
    def __init__(self, on_wait=None):
        self.now = 0.0
        self.stopped = False
        self.on_wait = on_wait
        self.waits = 0

    def is_set(self):
        return self.stopped

    def set(self):
        self.stopped = True

    def wait(self, seconds):
        self.now += seconds
        self.waits += 1
        if self.waits > 40:
            raise AssertionError("Synthetic watcher never observed the cache change")
        if self.on_wait:
            self.on_wait(self)
        return self.stopped


class FakeHook:
    def __init__(self):
        self.callback = None
        self.detaches = 0
        self.code = ""

    def create_script(self, code):
        self.code = code
        return self

    def on(self, _name, callback):
        self.callback = callback

    def load(self):
        self.emit(event="hooks_ready", hooks=5)

    def emit(self, **payload):
        self.callback({"type": "send", "payload": payload}, None)

    def detach(self):
        self.detaches += 1


class EngineIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            cls.engine_module = importlib.import_module("engine")
        except ModuleNotFoundError as error:
            if error.name == "engine":
                raise unittest.SkipTest("engine.py not written yet") from error
            raise

    @contextlib.contextmanager
    def connected_client(self, *, media_count=0, callback=None):
        with temp_workspace() as temporary:
            directory = Path(temporary)
            account = directory / "账号 data"
            database = account / "db_storage" / "sns" / "sns.db"
            database.parent.mkdir(parents=True)
            profile_database(database, media_count=media_count)
            client = self.engine_module.MomentsEngine(directory / "session data", APP_DIR, callback)
            info = {"pid": 123, "dll_path": "", "version": "synthetic", "sha256": "", "hook_supported": False}
            try:
                with mock.patch.object(client, "detect_weixin", return_value=info):
                    profiles = client.connect(account)
                yield client, directory, database, profiles
            finally:
                client.disconnect()

    def test_connect_reads_actual_schema_and_profiles_are_independent(self):
        with self.connected_client() as (client, _directory, _database, profiles):
            selected = next(item for item in profiles if item["username"] == "selected_account")
            self.assertEqual(selected["nickname"], "测试作者")
            self.assertEqual(selected["ordinary_count"], 1)
            self.assertEqual(selected["extra_count"], 1)
            self.assertEqual(selected["count"], 1)
            self.assertTrue(selected["oldest"] and selected["newest"])
            selected["nickname"] = "caller mutation"
            self.assertNotEqual(client.list_profiles()[0]["nickname"], "caller mutation")
            private_directory = client.snapshot_path.parent
            self.assertTrue(client.snapshot_path.is_file())
        self.assertFalse(private_directory.exists(), "Disconnect retained the decrypted SNS snapshot")

    def test_full_export_isolated_to_selected_author_and_extra_page_linked(self):
        with self.connected_client() as (client, directory, _database, _profiles):
            output = directory / "离线 备份"
            report = client.run_export("selected_account", output)
            manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
            extra = json.loads((output / "其他记录" / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(report["statistics"]["posts"], 1)
            self.assertEqual(manifest["profile_username"], "selected_account")
            self.assertTrue(all(post["username"] == "selected_account" for post in manifest["posts"] + extra["posts"]))
            page = (output / "index.html").read_text(encoding="utf-8")
            self.assertIn("补充缓存记录", page)
            self.assertNotIn("unselected_account", page)
            self.assertFalse(list(output.rglob("*.part")))

    def test_cancel_mid_export_preserves_complete_manifest_html_and_markdown(self):
        stop = threading.Event()
        events = []
        def callback(event):
            events.append(event)
            if event.get("type") == "phase" and event.get("phase") == "download":
                stop.set()
        with self.connected_client(media_count=1, callback=callback) as (client, directory, _database, _profiles):
            output = directory / "old archive"
            output.mkdir()
            previous = {"manifest.json": b'{"profile_username":"selected_account","posts":[]}',
                        "index.html": b"previous complete HTML", "朋友圈.md": b"previous complete Markdown"}
            for name, data in previous.items():
                (output / name).write_bytes(data)
            with mock.patch.object(batch, "save_media") as save:
                result = client.run_export("selected_account", output, stop_event=stop)
                save.assert_not_called()
            self.assertTrue(result["cancelled"])
            for name, data in previous.items():
                self.assertEqual((output / name).read_bytes(), data)
            self.assertTrue(any(event.get("cancelled") for event in events))
            self.assertFalse(list(output.rglob("*.part")))

    def test_output_owned_by_another_author_is_never_overwritten(self):
        with self.connected_client() as (client, directory, _database, _profiles):
            output = directory / "another author archive"
            output.mkdir()
            previous = b'{"profile_username":"unselected_account","posts":[]}'
            (output / "manifest.json").write_bytes(previous)
            with self.assertRaises(ValueError):
                client.run_export("selected_account", output)
            self.assertEqual((output / "manifest.json").read_bytes(), previous)

    def test_cancelled_connect_creates_no_decrypted_cache(self):
        with temp_workspace() as temporary:
            directory = Path(temporary)
            client = self.engine_module.MomentsEngine(directory, APP_DIR)
            stop = threading.Event()
            stop.set()
            self.assertEqual(client.connect(directory / "unused account", cancel=stop), [])
            self.assertIsNone(client.snapshot_path)
            self.assertFalse(list(directory.iterdir()))
            self.assertFalse(client._operation_lock.locked())

    def test_publish_failure_restores_prior_complete_files(self):
        with self.connected_client() as (client, directory, _database, _profiles):
            output = directory / "rollback archive"
            output.mkdir()
            previous = {"manifest.json": b'{"profile_username":"selected_account","posts":[]}',
                        "index.html": b"old HTML", "朋友圈.md": b"old Markdown"}
            for name, data in previous.items():
                (output / name).write_bytes(data)
            original_atomic = self.engine_module._atomic_text
            failed = False
            def fail_once(path, text):
                nonlocal failed
                if path == output / "manifest.json" and not failed:
                    failed = True
                    raise OSError("synthetic disk write failure")
                original_atomic(path, text)
            with mock.patch.object(self.engine_module, "_atomic_text", side_effect=fail_once):
                with self.assertRaises(OSError):
                    client.run_export("selected_account", output)
            for name, data in previous.items():
                self.assertEqual((output / name).read_bytes(), data)
            self.assertFalse(list(output.rglob("*.part")))

    def test_metadata_watcher_publishes_new_cache_then_cleans_up(self):
        stop = FakeStop()
        events = []
        def callback(event):
            events.append(event)
            completed = [item for item in events if item.get("type") == "complete" and not item.get("cancelled")]
            if len(completed) == 2:
                stop.set()
        with self.connected_client(callback=callback) as (client, directory, database, _profiles):
            changed = False
            def add_cache_row(_stop):
                nonlocal changed
                if changed:
                    return
                changed = True
                with contextlib.closing(sqlite3.connect(database)) as connection:
                    connection.execute("INSERT INTO SnsTimeLine(tid,user_name,content) VALUES(?,?,?)",
                                       (5, "selected_account", synthetic_content(tid=5)))
                    connection.commit()
            stop.on_wait = add_cache_row
            with mock.patch.object(self.engine_module.time, "monotonic", side_effect=lambda: stop.now):
                result = client.run_export("selected_account", directory / "watch archive", watch=True, stop_event=stop)
            self.assertEqual(result["statistics"]["posts"], 2)
            self.assertIsNone(client._session)
            self.assertIsNone(client._active_cancel)
            self.assertFalse(client._operation_lock.locked())
            self.assertEqual(len([event for event in events if event.get("type") == "complete" and not event.get("cancelled")]), 2)
            self.assertTrue(events[-1].get("cancelled"))

    def test_compat_path_notice_logged_once_with_version(self):
        events = []
        with self.connected_client(callback=events.append) as (client, _directory, _database, _profiles):
            client._start_hook("selected_account")
            client._start_hook("selected_account")
        notices = [event.get("message") for event in events
                   if event.get("type") == "log" and "兼容路径" in str(event.get("message", ""))]
        self.assertEqual(notices, ["使用兼容路径（微信 synthetic）"],
                         "the compat notice appears exactly once per connection")

    def test_error_records_carry_version_and_hook_support(self):
        with self.connected_client() as (client, _directory, _database, _profiles):
            client._error(ValueError("synthetic failure"))
            record = json.loads(client.diagnostic_path.read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(record["version"], "synthetic")
        self.assertFalse(record["hook_supported"])


@unittest.skipUnless(os.name == "nt", "Windows process-selection behaviour")
class ProcessSelectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine_module = importlib.import_module("engine")

    @contextlib.contextmanager
    def process_inventory(self, processes, modules, window_pids=()):
        """Replace OS discovery only; hash and read small real module fixtures."""
        with temp_workspace() as temporary:
            directory = Path(temporary)
            paths = {}
            for pid, value in modules.items():
                if isinstance(value, Exception):
                    paths[pid] = value
                else:
                    dll = directory / f"实例 {pid}" / "Weixin.dll"
                    dll.parent.mkdir()
                    dll.write_bytes(value)
                    paths[pid] = dll

            def locate(pid):
                if pid not in paths:
                    raise RuntimeError("Synthetic helper process has no main module")
                value = paths[pid]
                if isinstance(value, Exception):
                    raise value
                return value

            with (mock.patch.object(self.engine_module, "_list_weixin_processes", return_value=processes) as listing,
                  mock.patch.object(self.engine_module, "_process_window_pids", return_value=set(window_pids)) as windows,
                  mock.patch.object(self.engine_module, "_dll_path", side_effect=locate) as lookup,
                  mock.patch.object(self.engine_module, "_file_version", return_value="4.1.synthetic")):
                yield paths, listing, windows, lookup

    def test_stale_access_denied_root_does_not_hide_active_root_with_children(self):
        processes = [(44284, 27576), (53256, 14404), (34844, 53256),
                     (50988, 53256), (44700, 53256), (23164, 53256)]
        with self.process_inventory(processes, {44284: PermissionError("Synthetic stale root"),
                                                53256: b"active synthetic main module"}, {53256}) as (paths, _listing, _windows, lookup):
            result = self.engine_module.MomentsEngine.detect_weixin()
            self.assertEqual(result["pid"], 53256)
            self.assertEqual(result["dll_path"], str(paths[53256]))
            self.assertEqual(result["sha256"], hashlib.sha256(paths[53256].read_bytes()).hexdigest())
            self.assertEqual({call.args[0] for call in lookup.call_args_list}, {44284, 53256},
                             "Child processes should not be mistaken for independent main instances")

    def test_process_that_exits_during_probe_is_ignored(self):
        with self.process_inventory([(10, 1), (20, 2)], {10: FileNotFoundError("Synthetic process exited"),
                                                        20: b"active module"}):
            self.assertEqual(self.engine_module.MomentsEngine.detect_weixin()["pid"], 20)

    def test_module_file_read_denied_is_ignored_when_another_root_is_usable(self):
        with self.process_inventory([(10, 1), (20, 2)], {10: b"blocked module", 20: b"usable module"}) as (paths, _listing, _windows, _lookup):
            original_read = Path.read_bytes
            def read_module(path):
                if path == paths[10]:
                    raise PermissionError("Synthetic DLL read denial")
                return original_read(path)
            with mock.patch.object(Path, "read_bytes", read_module):
                self.assertEqual(self.engine_module.MomentsEngine.detect_weixin()["pid"], 20)

    def test_unique_visible_window_disambiguates_only_verified_roots(self):
        with self.process_inventory([(10, 1), (20, 2)], {10: b"first module", 20: b"second module"}, {20}):
            self.assertEqual(self.engine_module.MomentsEngine.detect_weixin()["pid"], 20)

    def test_two_usable_visible_instances_request_selection_with_candidates(self):
        with self.process_inventory([(10, 1), (20, 2)], {10: b"first module", 20: b"second module"}, {10, 20}):
            with self.assertRaises(self.engine_module.WeixinProcessSelectionRequired) as caught:
                self.engine_module.MomentsEngine.detect_weixin()
            candidates = caught.exception.candidates
            self.assertEqual({candidate["pid"] for candidate in candidates}, {10, 20})
            self.assertTrue(all({"pid", "dll_path", "version", "sha256", "hook_supported"} <= candidate.keys()
                                for candidate in candidates))

    def test_child_or_unverified_window_does_not_resolve_real_ambiguity(self):
        processes = [(10, 1), (20, 2), (30, 10), (40, 3)]
        with self.process_inventory(processes, {10: b"first module", 20: b"second module",
                                                40: PermissionError("Unreadable root")}, {30, 40}):
            with self.assertRaises(self.engine_module.WeixinProcessSelectionRequired) as caught:
                self.engine_module.MomentsEngine.detect_weixin()
            self.assertEqual({candidate["pid"] for candidate in caught.exception.candidates}, {10, 20})

    def test_explicit_pid_failure_is_not_replaced_by_another_instance(self):
        with self.process_inventory([(10, 1), (20, 2)], {10: PermissionError("Explicit PID unavailable"),
                                                        20: b"another module"}) as (_paths, listing, windows, lookup):
            with self.assertRaises(PermissionError):
                self.engine_module.MomentsEngine.detect_weixin(pid=10)
            lookup.assert_called_once_with(10)
            listing.assert_not_called()
            windows.assert_not_called()

    def test_explicit_pid_can_select_a_nondefault_usable_instance(self):
        with self.process_inventory([(10, 1), (20, 2)], {10: b"first module", 20: b"second module"}, {10}) as (_paths, listing, windows, lookup):
            self.assertEqual(self.engine_module.MomentsEngine.detect_weixin(pid=20)["pid"], 20)
            lookup.assert_called_once_with(20)
            listing.assert_not_called()
            windows.assert_not_called()

    def test_permission_denial_has_priority_when_no_root_is_usable(self):
        with self.process_inventory([(10, 1), (20, 2)], {10: PermissionError("Permission denied"),
                                                        20: RuntimeError("Module not ready")}):
            with self.assertRaises(PermissionError):
                self.engine_module.MomentsEngine.detect_weixin()

    def test_no_weixin_processes_returns_none_without_module_probe(self):
        with self.process_inventory([], {}) as (_paths, _listing, _windows, lookup):
            self.assertIsNone(self.engine_module.MomentsEngine.detect_weixin())
            lookup.assert_not_called()

    def test_roots_without_ready_module_report_not_ready(self):
        with self.process_inventory([(10, 1)], {10: RuntimeError("Module not ready")}):
            with self.assertRaises(RuntimeError) as caught:
                self.engine_module.MomentsEngine.detect_weixin()
            self.assertNotIsInstance(caught.exception, self.engine_module.WeixinProcessSelectionRequired)


class PackagedDecoderTests(unittest.TestCase):
    """校验内置纯 Python ISAAC-64 媒体解码器在含中文与空格路径下稳定工作。"""

    def test_pure_python_isaac64_decodes_media_without_external_node_runtime(self):
        import wx_isaac64

        plain = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 17
        seed = "424242"
        keystream = wx_isaac64.generate_keystream(seed, len(plain))
        self.assertEqual(len(keystream), len(plain))
        encrypted = wx_isaac64.xor_bytes(plain, keystream)
        decoded = batch.decrypt(encrypted, seed, False)
        self.assertEqual(decoded, plain)


@unittest.skipUnless(os.environ.get("MOMENTS_REAL_SCAN") == "1", "Opt-in current-account scan; no media downloads")
class RealAccountReadOnlyTest(unittest.TestCase):
    def test_current_account_connect_once(self):
        reference_setting = os.environ.get("MOMENTS_REFERENCE_MANIFEST")
        if not reference_setting:
            self.skipTest("Set MOMENTS_REFERENCE_MANIFEST to an authorised reference manifest for the opt-in live scan")
        engine_module = importlib.import_module("engine")
        accounts = engine_module.MomentsEngine.discover_accounts()
        explicit_account = os.environ.get("MOMENTS_REAL_ACCOUNT")
        if explicit_account:
            account = Path(explicit_account)
        else:
            self.assertEqual(len(accounts), 1, "Select the authorised account explicitly via MOMENTS_REAL_ACCOUNT")
            account = Path(accounts[0]["path"])
        reference_path = Path(reference_setting)
        reference = json.loads(reference_path.read_text(encoding="utf-8-sig"))
        selected_username = reference.get("profile_username")
        self.assertTrue(selected_username, "Reference archive must name the authorised profile")
        with temp_workspace() as temporary:
            events = []
            client = engine_module.MomentsEngine(Path(temporary), APP_DIR, events.append)
            private_directory = None
            try:
                profiles = client.connect(account)
                private_directory = client.snapshot_path.parent
                selected = next((profile for profile in profiles if profile["username"] == selected_username), None)
                self.assertIsNotNone(selected, "The authorised profile is missing from the live snapshot")
                ordinary, extra, _flags = batch.load_posts(client.snapshot_path, selected_username)
                self.assertTrue(all(post["username"] == selected_username for post in ordinary + extra),
                                "The selected live profile includes an inconsistent author")
                self.assertEqual(selected["ordinary_count"], len(ordinary), "Live profile count differs from the target query")
                self.assertEqual(selected["extra_count"], len(extra), "Live supplementary count differs from the target query")
                self.assertFalse(any(event.get("type") == "error" for event in events))
            finally:
                client.disconnect()
            self.assertFalse(private_directory and private_directory.exists(), "Disconnect retained the live decrypted snapshot")


if __name__ == "__main__":
    unittest.main(verbosity=2)
