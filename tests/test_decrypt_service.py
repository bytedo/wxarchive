r"""Offline decrypt-service QA: synthetic SQLCipher fixtures, no Weixin.

Run from the project root with the project virtualenv:
    .venv\Scripts\python.exe -m unittest discover -s tests -v
"""
from __future__ import annotations

from contextlib import closing
import sqlite3
import sys
import json
import itertools
import os
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

APP_DIR = Path(__file__).resolve().parents[1]
TEST_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(APP_DIR))
sys.path.insert(0, str(APP_DIR / "backend"))
sys.path.insert(0, str(TEST_DIR))

import decrypt_service as service_module  # noqa: E402
import sns_snapshot as snapshots  # noqa: E402
import test_engine as fixtures  # noqa: E402


def noop(_event=None):
    return None


class StreamingSnapshotTests(unittest.TestCase):
    def encrypted_source(self, temporary: Path, name: str, *, uncommitted=False, corrupt=False):
        with fixtures.real_wal_fixture(Path(temporary)) as (_source, database, journal):
            path = Path(temporary) / name
            encrypted = bytearray(fixtures.encrypt_database(database))
            if corrupt:
                encrypted[fixtures.PAGE + 70] ^= 1
            path.write_bytes(bytes(encrypted))
            Path(str(path) + '-wal').write_bytes(fixtures.encrypted_wal(journal, uncommitted=uncommitted))
            return path

    def test_streaming_matches_in_memory_snapshot(self):
        with fixtures.temp_workspace() as temporary:
            encrypted = self.encrypted_source(temporary, 'enc source.db')
            in_memory = Path(temporary) / 'memory.sqlite'
            streamed = Path(temporary) / 'stream.sqlite'
            with mock.patch.object(snapshots, 'find_sns_key', return_value=fixtures.SYNTHETIC_KEY):
                snapshots.snapshot(11, encrypted, in_memory, callback=noop)
                snapshots.snapshot_streaming(11, encrypted, streamed, callback=noop,
                                             block_bytes=fixtures.PAGE * 3)
            self.assertEqual(in_memory.read_bytes(), streamed.read_bytes())
            self.assertEqual(fixtures.marker(streamed), 2)

    def test_streaming_splits_large_database_across_blocks(self):
        with fixtures.temp_workspace() as temporary:
            source = Path(temporary) / 'big source.db'
            fixtures.sqlite_with_reserve(source)
            connection = sqlite3.connect(source)
            try:
                connection.execute('INSERT INTO marker VALUES ' +
                                   ','.join(f'({value})' for value in range(2, 10001)))
                connection.commit()
            finally:
                connection.close()
            database = source.read_bytes()
            self.assertGreater(len(database), fixtures.PAGE * 10, 'fixture must span several blocks')
            encrypted = Path(temporary) / 'big enc.db'
            encrypted.write_bytes(fixtures.encrypt_database(database))
            in_memory = Path(temporary) / 'big memory.sqlite'
            streamed = Path(temporary) / 'big stream.sqlite'
            with mock.patch.object(snapshots, 'find_sns_key', return_value=fixtures.SYNTHETIC_KEY):
                snapshots.snapshot(11, encrypted, in_memory, callback=noop)
                report = snapshots.snapshot_streaming(11, encrypted, streamed, callback=noop,
                                                      block_bytes=fixtures.PAGE * 4)
            self.assertEqual(in_memory.read_bytes(), streamed.read_bytes())
            self.assertGreater(report['pages'], 10)
            self.assertTrue(report['streaming'])

    def test_streaming_ignores_uncommitted_wal(self):
        with fixtures.temp_workspace() as temporary:
            encrypted = self.encrypted_source(temporary, 'uncommitted.db', uncommitted=True)
            output = Path(temporary) / 'stream.sqlite'
            with mock.patch.object(snapshots, 'find_sns_key', return_value=fixtures.SYNTHETIC_KEY):
                report = snapshots.snapshot_streaming(11, encrypted, output, callback=noop,
                                                      block_bytes=fixtures.PAGE * 2)
            self.assertEqual(fixtures.marker(output), 1)
            self.assertEqual(report['wal_frames'], 0)

    def test_streaming_plain_database_applies_committed_wal(self):
        with fixtures.temp_workspace() as temporary, \
                fixtures.real_wal_fixture(Path(temporary)) as (source, _database, _journal):
            output = Path(temporary) / 'plain stream.sqlite'
            report = snapshots.snapshot_streaming(0, source, output, callback=noop)
            self.assertEqual(fixtures.marker(output), 2)
            self.assertTrue(report['streaming'])

    def test_streaming_cancel_preserves_previous_output(self):
        with fixtures.temp_workspace() as temporary:
            output = Path(temporary) / 'old snapshot.db'
            output.write_bytes(b'previous complete snapshot')
            stop = threading.Event()
            stop.set()
            with self.assertRaises(snapshots.SnapshotCancelled):
                snapshots.snapshot_streaming(0, Path(temporary) / 'unused.db', output, cancel=stop)
            self.assertEqual(output.read_bytes(), b'previous complete snapshot')
            self.assertEqual(list(Path(temporary).glob('.sns-*')), [])

    def test_streaming_corrupt_page_preserves_previous_output(self):
        with fixtures.temp_workspace() as temporary:
            encrypted = self.encrypted_source(temporary, 'corrupt.db', corrupt=True)
            output = Path(temporary) / 'old snapshot.db'
            output.write_bytes(b'previous complete snapshot')
            with mock.patch.object(snapshots, 'find_sns_key', return_value=fixtures.SYNTHETIC_KEY):
                with self.assertRaises(ValueError):
                    snapshots.snapshot_streaming(11, encrypted, output, callback=noop)
            self.assertEqual(output.read_bytes(), b'previous complete snapshot')
            self.assertEqual(list(Path(temporary).glob('.sns-*')), [])

    def test_streaming_progress_counts_authenticated_bytes_and_committed_wal_pages(self):
        with fixtures.temp_workspace() as temporary:
            encrypted = self.encrypted_source(temporary, 'progress encrypted.db')
            output = Path(temporary) / 'complete.sqlite'
            events = []
            with mock.patch.object(snapshots, 'find_sns_key', return_value=fixtures.SYNTHETIC_KEY):
                report = snapshots.snapshot_streaming(11, encrypted, output, callback=events.append)
            progress = [event for event in events if event['type'] == 'progress']
            decrypt = [event for event in progress if event['phase'] == 'decrypt']
            self.assertEqual(decrypt[0]['completed'], 0)
            self.assertTrue(all(event['unit'] == 'bytes' and event['total'] == encrypted.stat().st_size for event in decrypt))
            self.assertEqual(decrypt[-1]['completed'], encrypted.stat().st_size)
            self.assertEqual([event['completed'] for event in decrypt], sorted(event['completed'] for event in decrypt))
            wal = [event for event in progress if event['phase'] == 'wal']
            self.assertTrue(any(event['total'] is None for event in wal))
            counted = [event for event in wal if event['total'] is not None]
            self.assertEqual(counted[0]['completed'], 0)
            self.assertEqual(counted[-1]['completed'], report['wal_frames'])
            self.assertTrue(all(event['unit'] == 'pages' and event['total'] == report['wal_frames'] for event in counted))
            verification = [event for event in progress if event['phase'] == 'verify']
            self.assertTrue(verification)
            self.assertTrue(all(event['unit'] == 'pages' and event['total'] is None for event in verification))
            self.assertEqual(fixtures.marker(output), 2)

    def test_cancel_inside_large_authenticated_read_stops_before_next_batch_and_keeps_old_output(self):
        with fixtures.temp_workspace() as temporary:
            source = Path(temporary) / 'large original.sqlite'
            fixtures.sqlite_with_reserve(source)
            with closing(sqlite3.connect(source)) as connection:
                connection.execute('CREATE TABLE payload(value BLOB)')
                connection.execute('INSERT INTO payload VALUES(zeroblob(?))', (3 * 1024 * 1024,))
                connection.commit()
            encrypted = Path(temporary) / 'large encrypted.db'
            encrypted.write_bytes(fixtures.encrypt_database(source.read_bytes()))
            before = encrypted.read_bytes()
            output = Path(temporary) / 'old snapshot.db'
            output.write_bytes(b'previous complete snapshot')
            stop = threading.Event()
            events, authenticated = [], []
            original = snapshots.decrypt_page
            def decrypt(page, number, key, mk):
                value = original(page, number, key, mk)
                authenticated.append(number)
                return value
            def progress(event):
                events.append(event)
                if event['type'] == 'progress' and event.get('phase') == 'decrypt' and event['completed'] > 0:
                    self.assertLess(event['completed'], event['total'])
                    stop.set()
            clock = itertools.count(100, .25)
            with mock.patch.object(snapshots, 'find_sns_key', return_value=fixtures.SYNTHETIC_KEY), \
                    mock.patch.object(snapshots, 'decrypt_page', side_effect=decrypt), \
                    mock.patch.object(snapshots.time, 'monotonic', side_effect=lambda: next(clock)):
                with self.assertRaises(snapshots.SnapshotCancelled):
                    snapshots.snapshot_streaming(11, encrypted, output, cancel=stop, callback=progress)
            advanced = [event for event in events if event.get('phase') == 'decrypt' and event.get('completed', 0) > 0]
            self.assertEqual([event['completed'] for event in advanced], [1024 * 1024])
            self.assertEqual(authenticated, list(range(1, 1024 * 1024 // fixtures.PAGE + 1)))
            self.assertEqual(output.read_bytes(), b'previous complete snapshot')
            self.assertEqual(encrypted.read_bytes(), before)
            self.assertFalse(list(Path(temporary).glob('.sns-*')))

    def test_cancel_during_committed_wal_application_preserves_old_output(self):
        with fixtures.temp_workspace() as temporary, \
                fixtures.real_wal_fixture(Path(temporary)) as (source, _database, _journal):
            with closing(sqlite3.connect(source)) as connection:
                connection.execute('PRAGMA wal_autocheckpoint=0')
                for value in (3, 4, 5):
                    connection.execute('UPDATE marker SET value=?', (value,))
                    connection.commit()
            source_before = source.read_bytes()
            journal = Path(str(source) + '-wal')
            journal_before = journal.read_bytes()
            output = Path(temporary) / 'old snapshot.db'
            output.write_bytes(b'previous complete snapshot')
            stop, events = threading.Event(), []
            def progress(event):
                events.append(event)
                if event.get('phase') == 'wal' and event.get('completed', 0) == 1:
                    self.assertGreater(event['total'], 1)
                    stop.set()
            clock = itertools.count(100, .25)
            with mock.patch.object(snapshots.time, 'monotonic', side_effect=lambda: next(clock)):
                with self.assertRaises(snapshots.SnapshotCancelled):
                    snapshots.snapshot_streaming(0, source, output, cancel=stop, callback=progress)
            self.assertTrue(any(event.get('phase') == 'wal' and event.get('completed') == 1 for event in events))
            self.assertEqual(output.read_bytes(), b'previous complete snapshot')
            self.assertEqual(source.read_bytes(), source_before)
            self.assertEqual(journal.read_bytes(), journal_before)
            self.assertFalse(list(Path(temporary).glob('.sns-*')))

    def test_quick_check_vm_cancellation_is_translated_and_preserves_old_output(self):
        with fixtures.temp_workspace() as temporary:
            source = Path(temporary) / 'checking source.sqlite'
            fixtures.sqlite_with_reserve(source)
            with closing(sqlite3.connect(source)) as connection:
                connection.executemany('INSERT INTO marker VALUES(?)', ((number,) for number in range(2, 10002)))
                connection.commit()
            output = Path(temporary) / 'old snapshot.db'
            output.write_bytes(b'previous complete snapshot')
            stop = threading.Event()
            callbacks, statements = [], []
            real_connect = snapshots.sqlite3.connect
            class InterruptibleConnection:
                def __init__(self, connection):
                    self.connection = connection
                def set_progress_handler(self, handler, instructions):
                    def interrupt():
                        callbacks.append(True)
                        stop.set()
                        return handler()
                    self.connection.set_progress_handler(interrupt, instructions)
                def execute(self, sql):
                    statements.append(sql)
                    return self.connection.execute(sql)
                def close(self):
                    self.connection.close()
            def connect(*args, **kwargs):
                return InterruptibleConnection(real_connect(*args, **kwargs))
            with mock.patch.object(snapshots.sqlite3, 'connect', side_effect=connect):
                with self.assertRaises(snapshots.SnapshotCancelled):
                    snapshots.snapshot_streaming(0, source, output, cancel=stop, callback=noop)
            self.assertTrue(callbacks, 'real SQLite VM must invoke the cancellation handler')
            self.assertEqual(statements, ['PRAGMA quick_check'])
            self.assertEqual(output.read_bytes(), b'previous complete snapshot')
            self.assertFalse(list(Path(temporary).glob('.sns-*')))


class DecryptServiceTests(unittest.TestCase):
    def encrypted_db(self, temporary: Path, name: str, rows=1) -> Path:
        source = Path(temporary) / f'{name} source.db'
        fixtures.sqlite_with_reserve(source)
        connection = sqlite3.connect(source)
        try:
            if rows > 1:
                connection.execute('INSERT INTO marker VALUES ' +
                                   ','.join(f'({value})' for value in range(2, rows + 2)))
                connection.commit()
        finally:
            connection.close()
        encrypted = Path(temporary) / name
        encrypted.write_bytes(fixtures.encrypt_database(source.read_bytes()))
        return encrypted

    def test_cache_key_tracks_wal_changes(self):
        with fixtures.temp_workspace() as temporary:
            db = self.encrypted_db(temporary, 'keyed.db')
            wal = Path(str(db) + '-wal')
            service = service_module.DecryptService(11, workdir=Path(temporary) / 'svc')
            try:
                bare = service._cache_key(db)
                wal.write_bytes(b'\x00' * 64)
                os.utime(wal, ns=(1_000_000_000, 1_000_000_000))
                with_wal = service._cache_key(db)
                os.utime(wal, ns=(2_000_000_000, 2_000_000_000))
                with_grown_wal = service._cache_key(db)
                wal.unlink()
                after_wal_removal = service._cache_key(db)
            finally:
                service.close()
            self.assertNotEqual(bare, with_wal, '-wal 出现必须改变缓存键')
            self.assertNotEqual(with_wal, with_grown_wal, '-wal 变化必须改变缓存键')
            self.assertNotEqual(with_wal, after_wal_removal)

    def test_stale_session_cleanup_and_live_protection(self):
        with fixtures.temp_workspace() as temporary:
            root = Path(temporary) / 'decrypt-cache'
            stale = root / 'session-111-aaaa'
            (stale / 'decrypt-cache').mkdir(parents=True)
            (stale / 'owner.pid').write_text(json.dumps({'pid': 999999}), encoding='utf-8')
            (stale / 'decrypt-cache' / 'snapshot.sqlite').write_bytes(b'data')
            live = root / 'session-111-bbbb'
            live.mkdir(parents=True)
            (live / 'owner.pid').write_text(json.dumps({'pid': os.getpid()}), encoding='utf-8')
            fresh_lockless = root / 'session-111-cccc'
            fresh_lockless.mkdir(parents=True)
            old_lockless = root / 'session-111-dddd'
            old_lockless.mkdir(parents=True)
            old = time.time() - 180
            os.utime(old_lockless, (old, old))
            with mock.patch.object(service_module, '_default_cache_root', return_value=root), \
                    mock.patch.object(service_module, '_process_alive',
                                      side_effect=lambda pid: pid == os.getpid()):
                events = []
                service = service_module.DecryptService(11, callback=events.append)
                try:
                    self.assertFalse(stale.exists(), '死进程遗留目录应被清理')
                    self.assertFalse(old_lockless.exists(), '超期无锁目录应被清理')
                    self.assertTrue(fresh_lockless.exists(), '新生无锁目录可能是并发会话，不动')
                    self.assertTrue(live.exists(), '存活进程目录不动')
                    self.assertTrue(service._root.is_dir())
                    self.assertEqual(
                        json.loads((service._root / 'owner.pid').read_text(encoding='utf-8'))['pid'],
                        os.getpid())
                finally:
                    service.close()
                self.assertFalse(service._root.exists(), 'close() 应删除自有会话目录')
                self.assertTrue(live.exists())

    def test_sweep_failure_is_logged_and_retried_next_startup(self):
        with fixtures.temp_workspace() as temporary:
            root = Path(temporary) / 'decrypt-cache'
            locked = root / 'session-222-eeee'
            locked.mkdir(parents=True)
            (locked / 'owner.pid').write_text(json.dumps({'pid': 999999}), encoding='utf-8')
            real_rmtree = service_module.shutil.rmtree

            def failing_rmtree(path, *args, **kwargs):
                if Path(path) == locked:
                    raise OSError('目录被占用')
                return real_rmtree(path, *args, **kwargs)

            with mock.patch.object(service_module, '_default_cache_root', return_value=root), \
                    mock.patch.object(service_module, '_process_alive', return_value=False), \
                    mock.patch.object(service_module.shutil, 'rmtree', side_effect=failing_rmtree):
                events = []
                service = service_module.DecryptService(11, callback=events.append)
                service.close()
            self.assertTrue(locked.exists(), '删除失败时必须保留现场')
            logs = ' '.join(str(event.get('message', '')) for event in events)
            self.assertIn('下次启动重试', logs, '删除失败必须记日志，禁止静默吞掉')
            with mock.patch.object(service_module, '_default_cache_root', return_value=root), \
                    mock.patch.object(service_module, '_process_alive', return_value=False):
                events = []
                service = service_module.DecryptService(11, callback=events.append)
                service.close()
            self.assertFalse(locked.exists(), '下次启动应重试清理')

    def test_process_alive_never_signals(self):
        self.assertTrue(service_module._process_alive(os.getpid()))
        self.assertFalse(service_module._process_alive(0))
        self.assertFalse(service_module._process_alive(-5))
        if sys.platform == 'win32':
            self.assertFalse(service_module._process_alive(4294967294),
                             'Windows 上不存在的 PID 应判定为死亡且不发送信号')

    def test_service_reuses_snapshot_and_key_scan(self):
        with fixtures.temp_workspace() as temporary:
            db_one = self.encrypted_db(temporary, 'one.db')
            db_two = self.encrypted_db(temporary, 'two.db', rows=5)
            scans = []

            def fake_find(_pid, first_page, cancel=None, callback=None):
                scans.append(first_page[:16])
                return fixtures.SYNTHETIC_KEY

            with mock.patch.object(snapshots, 'find_sns_key', side_effect=fake_find):
                service = service_module.DecryptService(11, workdir=temporary, callback=noop)
                try:
                    first = service.open(db_one)
                    again = service.open(db_one)
                    second = service.open(db_two)
                    first_rows = fixtures.marker(first)
                    second_rows = fixtures.marker(second)
                finally:
                    service.close()
            self.assertEqual(first, again)
            self.assertEqual(len(scans), 1, 'per-salt key cache must avoid a second memory scan')
            self.assertEqual(first_rows, 1)
            self.assertEqual(second_rows, 1)
            self.assertFalse(service.cache_dir.exists(), 'close() must remove decrypted snapshots')

    def test_service_evicts_stale_cached_key_and_rescans(self):
        with fixtures.temp_workspace() as temporary:
            db = self.encrypted_db(temporary, 'stale.db')
            scans = []

            def fake_find(_pid, first_page, cancel=None, callback=None):
                scans.append(first_page[:16])
                return fixtures.SYNTHETIC_KEY

            with mock.patch.object(snapshots, 'find_sns_key', side_effect=fake_find):
                service = service_module.DecryptService(11, workdir=temporary, callback=noop)
                try:
                    service._keys[fixtures.SYNTHETIC_SALT.hex()] = bytes(range(31, -1, -1))
                    output = service.open(db)
                    output_rows = fixtures.marker(output)
                finally:
                    service.close()
            self.assertEqual(len(scans), 1, 'a stale cached key must trigger exactly one rescan')
            self.assertEqual(output_rows, 1)

    def test_open_many_continues_past_corrupt_database(self):
        with fixtures.temp_workspace() as temporary:
            good_one = self.encrypted_db(temporary, 'good1.db')
            corrupt_source = Path(temporary) / 'corrupt source.db'
            fixtures.sqlite_with_reserve(corrupt_source)
            corrupt_bytes = bytearray(fixtures.encrypt_database(corrupt_source.read_bytes()))
            corrupt_bytes[fixtures.PAGE + 70] ^= 1
            corrupt = Path(temporary) / 'corrupt.db'
            corrupt.write_bytes(bytes(corrupt_bytes))
            good_two = self.encrypted_db(temporary, 'good2.db', rows=3)

            service = service_module.DecryptService(11, workdir=temporary, callback=noop)
            try:
                with mock.patch.object(snapshots, 'find_sns_key', return_value=fixtures.SYNTHETIC_KEY):
                    results = service.open_many([good_one, corrupt, good_two])
                first_rows = fixtures.marker(Path(results[0]['output']))
                last_rows = fixtures.marker(Path(results[2]['output']))
            finally:
                service.close()
            self.assertNotIn('error', results[0])
            self.assertIn('error', results[1])
            self.assertNotIn('error', results[2])
            self.assertEqual(first_rows, 1)
            self.assertEqual(last_rows, 1)

    def test_service_emits_engine_style_events(self):
        with fixtures.temp_workspace() as temporary:
            db = self.encrypted_db(temporary, 'events.db')
            events = []
            with mock.patch.object(snapshots, 'find_sns_key', return_value=fixtures.SYNTHETIC_KEY):
                service = service_module.DecryptService(11, workdir=temporary, callback=events.append)
                try:
                    service.open_many([db])
                finally:
                    service.close()
            kinds = [event['type'] for event in events]
            self.assertIn('progress', kinds)
            self.assertIn('log', kinds)
            self.assertIn('phase', kinds)


class DomainPlanTests(unittest.TestCase):
    def test_plan_domains_reports_found_and_missing(self):
        with fixtures.temp_workspace() as temporary:
            account = Path(temporary) / 'acc'
            storage = account / 'db_storage'
            (storage / 'message').mkdir(parents=True)
            (storage / 'message' / 'message_0.db').write_bytes(b'\0' * fixtures.PAGE)
            (storage / 'message' / 'message_fts.db').write_bytes(b'\0' * fixtures.PAGE)
            (storage / 'message' / 'message_resource.db').write_bytes(b'\0' * fixtures.PAGE)
            (storage / 'session').mkdir()
            (storage / 'session' / 'session.db').write_bytes(b'\0' * fixtures.PAGE)
            chat = service_module.plan_domains(account, ['chat'])[0]
            found = [item for item in chat['databases'] if item['exists']]
            missing = [item for item in chat['databases'] if not item['exists']]
            self.assertEqual(len(found), 2)
            self.assertNotIn('message_fts.db', str(found))
            self.assertNotIn('message_resource.db', str(found))
            self.assertEqual({item['domain'] for item in chat['databases']}, {'chat'})
            self.assertTrue(all(item['pattern'].startswith(('contact/', 'message/media_')) for item in missing))

    def test_plan_domains_defaults_to_every_domain(self):
        plan = service_module.plan_domains(Path('.'), None)
        self.assertEqual([item['domain'] for item in plan],
                         ['moments', 'chat', 'media', 'contacts', 'favorites',
                          'emoticons'])

    def test_plan_domains_rejects_unknown_domain(self):
        with self.assertRaises(ValueError):
            service_module.plan_domains(Path('.'), ['not-a-domain'])


if __name__ == '__main__':
    unittest.main()
