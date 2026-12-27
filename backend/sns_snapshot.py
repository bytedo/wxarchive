"""Read one authorised Weixin SNS database into an offline SQLite snapshot.

Reads process memory only; never modifies/injects into the process. The key is
matched to this database's salt and authenticated before use. Keys stay in RAM.
SQLCipher 4 page layout was cross-checked against acidvaccines/wechat-decrypt.
"""
from __future__ import annotations

import argparse
import ctypes as ct
from ctypes import wintypes as wt
import hashlib
import hmac
import re
import os
import sqlite3
import struct
import time
import tempfile
from pathlib import Path

from wx_crypto import aes_cbc_decrypt

PAGE = 4096
RESERVE = 80
HEADER = b"SQLite format 3\0"
STREAM_BLOCK_BYTES = 64 * 1024 * 1024


class SnapshotCancelled(Exception):
    pass


def check_cancel(cancel):
    if cancel is not None and cancel.is_set():
        raise SnapshotCancelled('已取消读取微信缓存')


def announce(message, callback=None):
    if callback is None:
        print(message, flush=True)
    else:
        callback({'type': 'log', 'message': message})


def _progress(callback, phase, completed=0, total=None, unit='bytes'):
    if callback is not None:
        callback({'type': 'progress', 'phase': phase, 'completed': completed,
                  'total': total, 'unit': unit})


class MBI(ct.Structure):
    _fields_ = [("base", ct.c_void_p), ("allocation", ct.c_void_p),
                ("allocation_protect", wt.DWORD), ("alignment1", wt.DWORD),
                ("size", ct.c_size_t), ("state", wt.DWORD),
                ("protect", wt.DWORD), ("kind", wt.DWORD),
                ("alignment2", wt.DWORD)]


def windows_api():
    api = ct.WinDLL("kernel32", use_last_error=True)
    api.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    api.OpenProcess.restype = wt.HANDLE
    api.VirtualQueryEx.argtypes = [wt.HANDLE, ct.c_void_p, ct.POINTER(MBI), ct.c_size_t]
    api.VirtualQueryEx.restype = ct.c_size_t
    api.ReadProcessMemory.argtypes = [wt.HANDLE, ct.c_void_p, ct.c_void_p,
                                     ct.c_size_t, ct.POINTER(ct.c_size_t)]
    api.ReadProcessMemory.restype = wt.BOOL
    api.CloseHandle.argtypes = [wt.HANDLE]
    api.CloseHandle.restype = wt.BOOL
    return api


def mac_key(key: bytes, salt: bytes) -> bytes:
    return hashlib.pbkdf2_hmac("sha512", key, bytes(x ^ 0x3a for x in salt), 2, 32)


def authentic(page: bytes, number: int, mk: bytes) -> bool:
    start = 16 if number == 1 else 0
    data = page[start:PAGE - 64] + struct.pack("<I", number)
    return hmac.compare_digest(hmac.new(mk, data, hashlib.sha512).digest(), page[-64:])


def find_sns_key(pid: int, first_page: bytes, cancel=None, callback=None) -> bytes:
    _progress(callback, 'key', unit='items')
    api = windows_api()
    handle = api.OpenProcess(0x0400 | 0x0010, False, pid)
    if not handle:
        raise OSError(ct.get_last_error(), "Cannot read the main Weixin process")
    salt = first_page[:16]
    regions = []
    addr = 0
    try:
        while addr < 0x7fffffffffff:
            check_cancel(cancel)
            info = MBI()
            if not api.VirtualQueryEx(handle, ct.c_void_p(addr), ct.byref(info), ct.sizeof(info)):
                break
            base = info.base or 0
            if (info.state == 0x1000 and not info.protect & (0x100 | 0x01)
                    and info.protect & 0xff in {0x02, 0x04, 0x08, 0x20, 0x40, 0x80}):
                regions.append((base, info.size, info.kind))
            nxt = base + info.size
            if nxt <= addr:
                break
            addr = nxt
        # WCDB caches live on the private heap; executable images go last.
        regions.sort(key=lambda r: (r[2] != 0x20000, r[0]))
        announce('正在本机验证朋友圈数据库读取信息，密钥不写入文件', callback)
        pattern = re.compile(rb"x'([0-9a-fA-F]{64,192})'")
        tested = set()
        read_total = 0
        t0 = time.monotonic()
        for base, size, _kind in regions:
            check_cancel(cancel)
            overlap = b""
            for offset in range(0, size, 4 * 1024 * 1024):
                check_cancel(cancel)
                amount = min(4 * 1024 * 1024, size - offset)
                buf = ct.create_string_buffer(amount)
                count = ct.c_size_t()
                api.ReadProcessMemory(handle, ct.c_void_p(base + offset), buf, amount, ct.byref(count))
                if not count.value:
                    overlap = b""
                    continue
                data = overlap + buf.raw[:count.value]
                read_total += count.value
                for match in pattern.finditer(data):
                    raw = match.group(1)
                    # Salt-bearing records from other databases are ignored.
                    if len(raw) >= 96 and raw[-32:].lower() != salt.hex().encode():
                        continue
                    key = bytes.fromhex(raw[:64].decode("ascii"))
                    if key in tested:
                        continue
                    tested.add(key)
                    if authentic(first_page, 1, mac_key(key, salt)):
                        announce(f'朋友圈数据库验证完成，用时 {time.monotonic() - t0:.1f} 秒', callback)
                        return key
                overlap = data[-256:]
        raise RuntimeError("No authenticated SNS key found in the selected Weixin process")
    finally:
        api.CloseHandle(handle)


def stable_copy(db: Path, cancel=None) -> tuple[bytes, bytes]:
    wal = Path(str(db) + "-wal")
    def stamp(p):
        try:
            s = p.stat()
            return s.st_size, s.st_mtime_ns
        except FileNotFoundError:
            return None
    for _ in range(4):
        check_cancel(cancel)
        before = stamp(db), stamp(wal)
        database = db.read_bytes()
        journal = wal.read_bytes() if before[1] else b""
        if before == (stamp(db), stamp(wal)):
            return database, journal
    raise RuntimeError("SNS database kept changing during snapshot; retry")


def decrypt_page(page: bytes, number: int, key: bytes, mk: bytes) -> bytes:
    if len(page) != PAGE:
        raise ValueError("Incomplete encrypted page")
    if page == b"\0" * PAGE:
        return page
    if not authentic(page, number, mk):
        raise ValueError(f"SNS page {number} failed authentication")
    start = 16 if number == 1 else 0
    plain = aes_cbc_decrypt(key, page[PAGE - RESERVE:PAGE - 64], page[start:PAGE - RESERVE])
    return (HEADER if number == 1 else b"") + plain + b"\0" * RESERVE


def wal_checksum(data, endian, previous=(0, 0)):
    if len(data) % 8:
        raise ValueError('Invalid SNS WAL checksum input')
    first, second = previous
    for offset in range(0, len(data), 8):
        left, right = struct.unpack_from(endian + 'II', data, offset)
        first = (first + left + second) & 0xffffffff
        second = (second + right + first) & 0xffffffff
    return first, second


def committed_wal_frames(journal, page_size, cancel=None):
    """Match SQLite's salted, rolling checksum before trusting commit markers."""
    if not journal:
        return []
    if len(journal) < 32:
        return []  # An incomplete header has no committed transaction.
    frames, commit = [], 0
    for _ordinal, number, db_size, page in _wal_stream(journal[:32], _buffer_frames(journal, page_size),
                                                       page_size, cancel):
        frames.append((number, db_size, page))
        if db_size:
            commit = len(frames)
    return frames[:commit]


def _wal_state(header, page_size):
    magic, version, stored_size, _seq, salt1, salt2, check1, check2 = struct.unpack('>8I', header[:32])
    if (magic not in {0x377f0682, 0x377f0683} or stored_size != page_size
            or version != 3007000):
        raise ValueError('Unexpected SNS WAL format')
    endian = '<' if magic == 0x377f0682 else '>'
    state = wal_checksum(header[:24], endian)
    if state != (check1, check2):
        raise ValueError('SNS WAL header checksum failed')
    return endian, (salt1, salt2), state


def _wal_stream(header, read_frame, page_size, cancel=None):
    """Yield (ordinal, number, db_size, page) for frames on the valid checksum chain."""
    endian, salts, state = _wal_state(header, page_size)
    ordinal = 0
    while True:
        check_cancel(cancel)
        raw = read_frame()
        if raw is None:
            return
        head, page = raw
        if len(head) != 24 or len(page) != page_size:
            return
        number, db_size, fs1, fs2, expected1, expected2 = struct.unpack('>6I', head)
        if (fs1, fs2) != salts or number < 1:
            return
        calculated = wal_checksum(head[:8] + page, endian, state)
        if calculated != (expected1, expected2):
            return  # SQLite also ignores an uncommitted/incomplete WAL tail.
        state = calculated
        yield ordinal, number, db_size, page
        ordinal += 1


def _buffer_frames(journal, page_size):
    offset = 32
    def read_frame():
        nonlocal offset
        if offset + 24 + page_size > len(journal):
            return None
        head = journal[offset:offset + 24]
        page = journal[offset + 24:offset + 24 + page_size]
        offset += 24 + page_size
        return head, page
    return read_frame


def _file_frames(handle, page_size):
    def read_frame():
        head = handle.read(24)
        if len(head) < 24:
            return None
        page = handle.read(page_size)
        if len(page) != page_size:
            return None
        return head, page
    return read_frame


def _stat_stamp(path):
    try:
        info = path.stat()
        return info.st_size, info.st_mtime_ns
    except FileNotFoundError:
        return None


def verified_publish(output, plain, report, cancel=None):
    """Verify before replacing a prior complete snapshot, including plain WALs."""
    output.parent.mkdir(parents=True, exist_ok=True)
    candidate = None
    try:
        with tempfile.NamedTemporaryFile('wb', dir=output.parent, prefix='.sns-', suffix='.sqlite', delete=False) as stream:
            candidate = Path(stream.name)
            stream.write(plain)
        return verify_and_publish(candidate, output, report, cancel)
    finally:
        if candidate is not None:
            candidate.unlink(missing_ok=True)


def verify_and_publish(candidate, output, report, cancel=None, callback=None):
    """quick_check an existing candidate file, then atomically replace output."""
    try:
        check_cancel(cancel)
        conn = sqlite3.connect(candidate.resolve().as_uri() + '?mode=ro&immutable=1', uri=True)
        try:
            _progress(callback, 'verify', unit='pages')
            last_update = time.monotonic()

            def checking():
                nonlocal last_update
                if cancel is not None and cancel.is_set():
                    return 1
                now = time.monotonic()
                if now - last_update >= 0.2:
                    last_update = now
                    _progress(callback, 'verify', unit='pages')
                return 0

            conn.set_progress_handler(checking, 1000)
            check = conn.execute('PRAGMA quick_check').fetchall()
            tables = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        except sqlite3.OperationalError:
            check_cancel(cancel)
            raise
        finally:
            conn.close()
        if check != [('ok',)]:
            raise ValueError('Decrypted SNS snapshot failed SQLite quick_check')
        check_cancel(cancel)
        os.replace(candidate, output)
        report.update(sqlite_check='ok', tables=[item[0] for item in tables])
        return report
    finally:
        candidate.unlink(missing_ok=True)


def snapshot_streaming(pid, db, output, cancel=None, callback=None, key_provider=None,
                       block_bytes=STREAM_BLOCK_BYTES):
    """Decrypt a database into `output` with bounded memory and WAL merge.

    Same guarantees as snapshot(): read-only against Weixin, per-page HMAC
    authentication, committed WAL frames only, output replaced atomically after
    a successful quick_check. `key_provider(first_page)` may supply keys cached
    by the caller; stale keys raising an authentication failure are the
    caller's responsibility to evict and retry.
    """
    if block_bytes < PAGE or block_bytes % PAGE:
        raise ValueError('Streaming block size must be a page multiple')
    wal_path = Path(str(db) + '-wal')
    for attempt in range(4):
        check_cancel(cancel)
        before = (_stat_stamp(db), _stat_stamp(wal_path))
        if before[0] is None:
            raise FileNotFoundError(str(db))
        with open(db, 'rb') as handle:
            first_page = handle.read(PAGE)
        if len(first_page) < PAGE:
            raise ValueError('Unexpected database size for a streaming snapshot')
        plain_mode = first_page.startswith(HEADER)
        key = mk = None
        if plain_mode:
            page_size = int.from_bytes(first_page[16:18], 'big')
            page_size = 65536 if page_size == 1 else page_size
            if page_size < 512 or page_size > 65536 or page_size & (page_size - 1):
                raise ValueError('Unexpected database page size')
        else:
            if before[0][0] < PAGE or before[0][0] % PAGE:
                raise ValueError('Unexpected SNS database page size')
            page_size = PAGE
            provider = key_provider or (lambda page: find_sns_key(pid, page, cancel, callback))
            key = provider(first_page)
            mk = mac_key(key, first_page[:16])
            if not authentic(first_page, 1, mk):
                raise ValueError('SNS page 1 failed authentication')
        candidate = None
        try:
            output.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile('wb', dir=output.parent, prefix='.sns-',
                                             suffix='.sqlite', delete=False) as stream:
                candidate = Path(stream.name)
            with open(db, 'rb') as source, open(candidate, 'r+b') as target:
                total = before[0][0]
                offset = 0
                last_update = time.monotonic()
                _progress(callback, 'decrypt', 0, total)
                while offset < total:
                    check_cancel(cancel)
                    amount = min(block_bytes, total - offset)
                    block = source.read(amount)
                    if len(block) != amount or len(block) % page_size:
                        raise ValueError('Unexpected SNS database page size')
                    # Keep the efficient sequential read, but authenticate and
                    # write in bounded batches so large shards can be stopped
                    # and report their actual byte progress during decryption.
                    for batch_start in range(0, len(block), 1024 * 1024):
                        check_cancel(cancel)
                        batch = block[batch_start:batch_start + 1024 * 1024]
                        if plain_mode:
                            target.write(batch)
                        else:
                            target.write(b''.join(
                                decrypt_page(batch[index:index + PAGE],
                                             offset // PAGE + index // PAGE + 1, key, mk)
                                for index in range(0, len(batch), PAGE)))
                        offset += len(batch)
                        now = time.monotonic()
                        if offset == total or now - last_update >= 0.2:
                            last_update = now
                            _progress(callback, 'decrypt', offset, total)
                wal_frames = _stream_wal_frames(wal_path, plain_mode, key, mk, target, page_size, cancel, callback)
                if _stat_stamp(db) != before[0] or _stat_stamp(wal_path) != before[1]:
                    if attempt == 3:
                        raise RuntimeError('Database kept changing during the streaming snapshot; retry')
                    continue  # Source changed underneath us; reread it whole.
            final_pages = candidate.stat().st_size // page_size
            report = verify_and_publish(candidate, output,
                                        {'pages': final_pages, 'wal_frames': wal_frames,
                                         'streaming': True}, cancel, callback)
            announce(f'数据库快照已读取：{report["pages"]} 页，校验通过', callback)
            return report
        except SnapshotCancelled:
            raise
        except (ValueError, OSError):
            if attempt == 3:
                raise
            if _stat_stamp(db) != before[0] or _stat_stamp(wal_path) != before[1]:
                continue  # The source changed underneath us; reread it whole.
            raise
        finally:
            if candidate is not None:
                candidate.unlink(missing_ok=True)
    raise RuntimeError('Database kept changing during the streaming snapshot; retry')


def _stream_wal_frames(wal_path, plain_mode, key, mk, target, page_size, cancel=None, callback=None):
    """Apply committed WAL frames to the target file; return the frame count."""
    if not wal_path.is_file() or wal_path.stat().st_size < 32:
        return 0
    with open(wal_path, 'rb') as handle:
        header = handle.read(32)
        if len(header) < 32:
            return 0
        committed = 0
        final_db_size = None
        _progress(callback, 'wal', unit='pages')
        last_update = time.monotonic()
        for ordinal, _number, db_size, _page in _wal_stream(header, _file_frames(handle, page_size),
                                                            page_size, cancel):
            if db_size:
                committed = ordinal + 1
                final_db_size = db_size
            now = time.monotonic()
            if now - last_update >= 0.2:
                last_update = now
                _progress(callback, 'wal', unit='pages')
        if not committed:
            return 0
        handle.seek(32)
        applied = 0
        _progress(callback, 'wal', 0, committed, 'pages')
        for _ordinal, number, _db_size, page in _wal_stream(header, _file_frames(handle, page_size),
                                                            page_size, cancel):
            if applied >= committed:
                break
            check_cancel(cancel)
            target.seek(0, 2)
            end = number * page_size
            if end > target.tell():
                target.write(b"\0" * (end - target.tell()))
            target.seek((number - 1) * page_size)
            target.write(page if plain_mode else decrypt_page(page, number, key, mk))
            applied += 1
            now = time.monotonic()
            if applied == committed or now - last_update >= 0.2:
                last_update = now
                _progress(callback, 'wal', applied, committed, 'pages')
        if final_db_size:
            target.truncate(final_db_size * page_size)
        return committed


def snapshot(pid: int, db: Path, output: Path, cancel=None, callback=None) -> dict:
    check_cancel(cancel)
    database, journal = stable_copy(db, cancel)
    if database.startswith(HEADER):
        page_size = int.from_bytes(database[16:18], 'big')
        page_size = 65536 if page_size == 1 else page_size
        if page_size < 512 or page_size > 65536 or page_size & (page_size - 1):
            raise ValueError('Unexpected SNS database page size')
        plain = bytearray(database)
        frames = committed_wal_frames(journal, page_size, cancel)
        for number, _db_size, page in frames:
            check_cancel(cancel)
            end = number * page_size
            if end > len(plain):
                plain.extend(b'\0' * (end - len(plain)))
            plain[end - page_size:end] = page
        if frames:
            plain = plain[:frames[-1][1] * page_size]
        return verified_publish(output, plain, {'plain_source': True, 'wal_frames': len(frames),
                                                'pages': len(plain) // page_size}, cancel)
    if len(database) < PAGE or len(database) % PAGE:
        raise ValueError("Unexpected SNS database page size")
    key = find_sns_key(pid, database[:PAGE], cancel, callback)
    mk = mac_key(key, database[:16])
    plain = bytearray(len(database))
    for index in range(len(database) // PAGE):
        check_cancel(cancel)
        plain[index * PAGE:(index + 1) * PAGE] = decrypt_page(
            database[index * PAGE:(index + 1) * PAGE], index + 1, key, mk)

    frames = committed_wal_frames(journal, PAGE, cancel)
    for number, _db_size, page in frames:
        check_cancel(cancel)
        end = number * PAGE
        if end > len(plain):
            plain.extend(b"\0" * (end - len(plain)))
        plain[end - PAGE:end] = decrypt_page(page, number, key, mk)
    if frames:
        plain = plain[:frames[-1][1] * PAGE]
    key = b""  # Never persisted to disk or emitted in output.
    report = verified_publish(output, plain, {'pages': len(plain) // PAGE,
                                             'wal_frames': len(frames)}, cancel)
    announce(f"朋友圈缓存已读取：{report['pages']} 页，校验通过", callback)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pid", required=True, type=int)
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    snapshot(args.pid, args.db, args.out)


if __name__ == "__main__":
    main()
