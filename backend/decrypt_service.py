"""Batch decryption service for local WeChat account databases.

Full-archive milestone M0: plan the databases a data domain needs, decrypt
them through sns_snapshot's streaming path, and cache both keys (RAM only)
and decrypted snapshots (temporary by default, persistent for the desktop). Events
follow the engine queue contract, so the desktop UI can adopt this service
without a new channel.
"""
from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import shutil
import sys
import time
import uuid
from pathlib import Path

import sns_snapshot
from sns_snapshot import SnapshotCancelled, check_cancel

# Domain → database patterns relative to the account's db_storage directory.
# Patterns are fnmatch expressions evaluated case-insensitively on Windows.
DOMAIN_LIBRARIES = {
    'moments': ('sns/sns.db', 'head_image/head_image.db'),
    'chat': ('session/session.db', 'contact/contact.db',
             'message/message_[0-9]*.db', 'message/media_[0-9]*.db'),
    'media': ('hardlink/hardlink.db',),
    'contacts': ('contact/contact.db', 'head_image/head_image.db'),
    'favorites': ('favorite/favorite.db',),
    'emoticons': ('emoticon/emoticon.db',),
}


def _default_cache_root() -> Path:
    """Program-owned root for decrypted copies; never %TEMP% and never in Git.

    Source checkouts use %LOCALAPPDATA%\\wechatMoments\\decrypt-cache; a frozen
    portable build keeps copies beside the executable under work\\decrypt-cache.
    """
    if getattr(sys, 'frozen', False):
        return Path(sys.executable).resolve().parent / 'work' / 'decrypt-cache'
    local = os.environ.get('LOCALAPPDATA')
    base = Path(local) if local else Path.home() / 'AppData' / 'Local'
    return base / 'wechatMoments' / 'decrypt-cache'


def _process_alive(pid: int) -> bool:
    """Liveness probe that never signals the target.

    On Windows os.kill(pid, 0) would TerminateProcess the target, so probe
    with OpenProcess/GetExitCodeProcess there. Unknown states count as alive
    so a session is never cleaned while its owner might still run.
    """
    if pid <= 0:
        return False
    if sys.platform == 'win32':
        process_query_limited = 0x1000
        still_active = 259
        error_invalid_parameter = 87
        kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
        handle = kernel32.OpenProcess(process_query_limited, False, pid)
        if not handle:
            # ERROR_INVALID_PARAMETER means no such process; anything else is
            # "cannot tell", which counts as alive.
            return ctypes.get_last_error() != error_invalid_parameter
        try:
            code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == still_active
            return True
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True
    return True


def plan_domains(account_dir, domains=None):
    """Return per-domain database plans for one account directory.

    Every entry carries the absolute path, existence flag and size so callers
    can preview the work before touching Weixin. Missing databases are listed,
    never silently dropped.
    """
    storage = Path(account_dir) / 'db_storage'
    names = list(DOMAIN_LIBRARIES) if domains is None else [name.strip() for name in domains]
    unknown = [name for name in names if name not in DOMAIN_LIBRARIES]
    if unknown:
        raise ValueError(f'未知数据域：{", ".join(unknown)}；可用：{", ".join(DOMAIN_LIBRARIES)}')
    plan = []
    for name in names:
        entries = []
        seen = set()
        for pattern in DOMAIN_LIBRARIES[name]:
            matches = sorted(storage.glob(pattern)) if any(ch in pattern for ch in '*?[') \
                else [storage / pattern]
            if not matches:
                entries.append({'domain': name, 'pattern': pattern, 'path': str(storage / pattern),
                                'exists': False, 'size': 0})
                continue
            for path in matches:
                resolved = str(path).casefold()
                if resolved in seen:
                    continue
                seen.add(resolved)
                try:
                    size = path.stat().st_size
                except OSError:
                    size = 0
                entries.append({'domain': name, 'pattern': pattern, 'path': str(path),
                                'exists': path.is_file(), 'size': size})
        plan.append({'domain': name, 'databases': entries})
    return plan


class DecryptService:
    """Stream-decrypt databases with per-salt key reuse and snapshot caching."""

    def __init__(self, pid, workdir=None, callback=None, persistent_cache=None):
        self.pid = int(pid)
        self.callback = callback
        self.persistent_cache = persistent_cache
        self.last_open_report = {}
        self._owner_pid = os.getpid()
        self._owns_root = workdir is None
        if workdir is not None:
            self._root = Path(workdir)
        else:
            root = _default_cache_root()
            self._sweep_stale_sessions(root)
            self._root = root / f'session-{self._owner_pid}-{uuid.uuid4().hex[:8]}'
        self.cache_dir = self._root / 'decrypt-cache'
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        if self._owns_root:
            (self._root / 'owner.pid').write_text(
                json.dumps({'pid': self._owner_pid}), encoding='utf-8')
        self._keys = {}  # salt hex → key; never written to disk
        self._cache = {}  # cache key → snapshot path

    def _sweep_stale_sessions(self, root: Path) -> None:
        """Remove session dirs whose owning process is gone.

        Lockless directories older than a short grace period belong to
        sessions that died before writing their lock. Deletion failures are
        logged and left for the next startup — never silently swallowed.
        """
        for candidate in root.glob('session-*'):
            if not candidate.is_dir():
                continue
            try:
                pid = int(json.loads((candidate / 'owner.pid')
                                     .read_text(encoding='utf-8'))['pid'])
            except (OSError, ValueError, KeyError, TypeError):
                try:
                    expired = time.time() - candidate.stat().st_mtime > 60
                except OSError:
                    expired = False
                if not expired:
                    continue
                pid = None
            if pid is not None and _process_alive(pid):
                continue
            try:
                shutil.rmtree(candidate)
                self._emit(type='log', message=f'已清理遗留解密会话目录：{candidate.name}')
            except OSError as error:
                self._emit(type='log', message=f'清理解密会话目录失败（下次启动重试）：'
                                               f'{candidate.name} · {error}')

    def _emit(self, event=None, **fields):
        payload = dict(event or {}, **fields)
        if self.callback is None:
            kind = payload.get('type')
            if kind == 'log':
                print(payload.get('message', ''), flush=True)
            elif kind == 'progress':
                print(f"[{payload.get('current')}/{payload.get('total')}] {payload.get('message', '')}", flush=True)
            elif kind == 'phase':
                print(payload.get('message', ''), flush=True)
            return
        try:
            self.callback(payload)
        except Exception:
            # UI callbacks never affect the decrypt transaction.
            pass

    def _key_provider(self, first_page, cancel=None):
        salt = first_page[:16].hex()
        key = self._keys.get(salt)
        if key is None:
            key = sns_snapshot.find_sns_key(self.pid, first_page, cancel=cancel, callback=self._emit)
            self._keys[salt] = key
        return key

    def _cache_key(self, db_path):
        """Snapshot identity includes the sibling -wal, so a session that
        received new messages re-decrypts instead of serving stale pages."""
        info = db_path.stat()
        wal = db_path.with_name(db_path.name + '-wal')
        if wal.is_file():
            wal_info = wal.stat()
            wal_part = f"{wal_info.st_size}|{wal_info.st_mtime_ns}"
        else:
            wal_part = 'no-wal'
        identity = (f"{db_path.resolve().as_posix().casefold()}|{info.st_size}|"
                    f"{info.st_mtime_ns}|{wal_part}")
        return hashlib.sha1(identity.encode('utf-8')).hexdigest()[:24]

    def _open_with_report(self, db_path, cancel=None):
        db_path = Path(db_path)
        cache_key = self._cache_key(db_path)
        cached = self._cache.get(cache_key)
        if self.persistent_cache is None and cached is not None and cached.is_file():
            self._emit(type='log', message=f'复用已有快照：{db_path.name}')
            return cached, {'reused': True}
        if self.persistent_cache is not None:
            created = {}

            def create(output):
                created.update(self._decrypt_database(db_path, output, cancel))

            def cache_progress(detail):
                phase = {"create": "snapshot", "reuse": "snapshot"}.get(detail.get("phase"), "verify")
                self._emit(type='progress', **{**detail, "phase": phase,
                           "detail": ('正在校验并保存数据库缓存' if phase == 'verify'
                                      else '正在准备已保存的数据库缓存')})

            output, reused = self.persistent_cache.get_or_create(db_path, create, cancel=cancel,
                                                                progress=cache_progress)
            self._cache[cache_key] = output
            if reused:
                self._emit(type='log', message=f'复用已保存的数据库缓存：{db_path.name}')
            return output, ({'reused': True, 'persistent': True} if reused else
                            {**created, 'reused': False, 'persistent': True})
        output = self.cache_dir / f'{db_path.stem}-{cache_key}.sqlite'
        report = self._decrypt_database(db_path, output, cancel)
        self._cache[cache_key] = output
        return output, report

    def _decrypt_database(self, db_path, output, cancel):
        started = time.monotonic()
        self._emit(type='phase', phase='decrypt', db=str(db_path), message=f'开始解密 {db_path.name}')
        for attempt in (1, 2):
            try:
                report = sns_snapshot.snapshot_streaming(
                    self.pid, db_path, output, cancel=cancel,
                    callback=self._emit, key_provider=lambda page: self._key_provider(page, cancel))
                break
            except ValueError as error:
                if attempt == 2 or 'failed authentication' not in str(error):
                    raise
                # A cached key no longer matches this database; rescan once.
                with db_path.open('rb') as stream:
                    salt = stream.read(16).hex()
                self._keys.pop(salt, None)
        else:  # pragma: no cover - defensive
            raise RuntimeError('解密未完成')
        report['seconds'] = round(time.monotonic() - started, 2)
        self._emit(type='log', message=f"已解密 {db_path.name}：{report['pages']} 页，"
                                       f"WAL {report['wal_frames']} 帧，用时 {report['seconds']} 秒")
        return report

    def open(self, db_path, cancel=None) -> Path:
        """Return the decrypted read-only snapshot path for one database."""
        output, report = self._open_with_report(db_path, cancel)
        self.last_open_report = dict(report)
        return output

    def open_many(self, db_paths, cancel=None):
        """Decrypt several databases, continuing past per-database failures."""
        results = []
        paths = list(db_paths)
        total = len(paths)
        for index, db_path in enumerate(paths, 1):
            check_cancel(cancel)
            self._emit(type='progress', stage='decrypt', current=index, total=total,
                       db=str(db_path), message=f'解密进度 {index}/{total}：{Path(db_path).name}')
            entry = {'db': str(db_path)}
            try:
                output, report = self._open_with_report(db_path, cancel)
                entry.update(output=str(output), **report)
            except SnapshotCancelled:
                raise
            except Exception as error:  # one bad database must not stop the batch
                entry['error'] = f'{type(error).__name__}: {error}'
                self._emit(type='log', message=f"解密失败 {Path(db_path).name}：{entry['error']}")
            results.append(entry)
        return results

    def close(self):
        """Remove temporary snapshots and forget keys; persistent snapshots stay."""
        try:
            shutil.rmtree(self.cache_dir)
        except FileNotFoundError:
            pass
        except OSError as error:
            self._emit(type='log', message=f'清理解密缓存失败（下次启动重试）：{error}')
        if self._owns_root:
            try:
                shutil.rmtree(self._root)
            except FileNotFoundError:
                pass
            except OSError as error:
                self._emit(type='log', message=f'清理解密会话目录失败（下次启动重试）：{error}')
        self._cache.clear()
        self._keys.clear()


def _default_account():
    import engine
    accounts = engine.MomentsEngine.discover_accounts()
    if not accounts:
        raise RuntimeError('未找到本机微信账号目录，请用 --account 指定')
    scored = []
    for account in accounts:
        storage = Path(account['path']) / 'db_storage'
        newest = max((path.stat().st_mtime for path in storage.rglob('*.db-wal')
                      if path.is_file()), default=0.0)
        scored.append((newest, account))
    scored.sort(key=lambda item: item[0], reverse=True)
    return Path(scored[0][1]['path'])


def _default_pid():
    import engine
    try:
        return engine.MomentsEngine.detect_weixin()['pid']
    except engine.WeixinProcessSelectionRequired as error:
        chosen = error.args[0][0]
        print(f'多个微信实例可读，默认选择 PID {chosen["pid"]}，可用 --pid 指定')
        return chosen['pid']


def main(argv=None):
    parser = argparse.ArgumentParser(description='批量解密微信账号数据库（调研/诊断用途）')
    parser.add_argument('--account', type=Path, help='账号目录（含 db_storage）；缺省取最近活动的账号')
    parser.add_argument('--pid', type=int, help='微信主进程 PID；缺省自动检测')
    parser.add_argument('--domains', default='chat', help='逗号分隔的数据域，缺省 chat；--list 查看全部')
    parser.add_argument('--list', action='store_true', help='只打印数据库计划，不解密')
    parser.add_argument('--out', type=Path, default=Path('work') / 'decrypt-snapshots',
                        help='解密副本与报告的输出目录')
    parser.add_argument('--keep', action='store_true', help='保留服务缓存目录（默认用后即删）')
    args = parser.parse_args(argv)

    account = args.account or _default_account()
    plan = plan_domains(account, [name.strip() for name in args.domains.split(',')])
    for domain in plan:
        found = [item for item in domain['databases'] if item['exists']]
        missing = [item for item in domain['databases'] if not item['exists']]
        total_mb = sum(item['size'] for item in found) / (1024 * 1024)
        print(f"数据域 {domain['domain']}：{len(found)} 个库（{total_mb:.1f} MB）"
              f"{f'，缺失 {len(missing)} 个' if missing else ''}")
        for item in domain['databases']:
            state = f"{item['size'] / (1024 * 1024):.1f} MB" if item['exists'] else '缺失'
            print(f"  [{state:>10}] {item['path']}")
    if args.list:
        return 0

    pid = args.pid if args.pid is not None else _default_pid()
    targets = [Path(item['path']) for item in plan[0]['databases'] if item['exists']]
    for domain in plan[1:]:
        targets.extend(Path(item['path']) for item in domain['databases'] if item['exists'])
    # Same database may serve several domains; the snapshot cache makes repeats free.
    unique_targets = list({str(path).casefold(): path for path in targets}.values())

    service = DecryptService(pid)
    try:
        results = service.open_many(unique_targets)
        args.out.mkdir(parents=True, exist_ok=True)
        for entry in results:
            if 'output' not in entry:
                continue
            destination = args.out / Path(entry['db']).relative_to(Path(account)).with_suffix('.sqlite')
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(entry['output'], destination)
            entry['exported_to'] = str(destination)
        report_path = args.out / 'decrypt-report.json'
        report_path.write_text(json.dumps(
            {'account': str(account), 'pid': pid, 'results': results}, ensure_ascii=False, indent=1),
            encoding='utf-8')
    finally:
        if not args.keep:
            service.close()
    failed = [entry for entry in results if 'error' in entry]
    print(f"完成：{len(results) - len(failed)} 成功 / {len(failed)} 失败；报告 {report_path}")
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
