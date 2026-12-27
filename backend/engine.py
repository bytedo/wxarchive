"""Local Moments export engine used by the portable Windows GUI.

Only the selected author's content is published. Database keys remain in memory;
the decrypted SNS snapshot lives in a private temporary directory until disconnect.
"""
from __future__ import annotations

import copy
import ctypes as ct
from ctypes import wintypes as wt
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import traceback
import uuid
import xml.etree.ElementTree as ET

from wx_zstd import ZstdError

from batch_sns_export import ExportCancelled, export, parse_post
from build_moments_archive import render_html, render_markdown
from sns_snapshot import SnapshotCancelled, snapshot
from avatar_cache import save_avatars, enrich_report

EXPECTED_SHA256 = '606264601eff3c70d85d38e13389ae369c1ef94efaf570c2f8d6e81b0d2309d6'
UTC8 = dt.timezone(dt.timedelta(hours=8))


class PROCESSENTRY32(ct.Structure):
    _fields_ = [('dwSize', wt.DWORD), ('cntUsage', wt.DWORD), ('pid', wt.DWORD),
                ('heap', ct.c_size_t), ('module', wt.DWORD), ('threads', wt.DWORD),
                ('parent', wt.DWORD), ('priority', wt.LONG), ('flags', wt.DWORD),
                ('exe', wt.WCHAR * 260)]


class MODULEENTRY32(ct.Structure):
    _fields_ = [('dwSize', wt.DWORD), ('module_id', wt.DWORD), ('pid', wt.DWORD),
                ('global_usage', wt.DWORD), ('process_usage', wt.DWORD),
                ('base', ct.c_void_p), ('size', wt.DWORD), ('handle', wt.HMODULE),
                ('module', wt.WCHAR * 256), ('path', wt.WCHAR * 260)]


class WeixinProcessSelectionRequired(RuntimeError):
    def __init__(self, candidates):
        super().__init__('检测到多个可用微信实例，请在列表中选择要连接的微信进程')
        self.candidates = copy.deepcopy(candidates)


def _toolhelp():
    api = ct.WinDLL('kernel32', use_last_error=True)
    api.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
    api.CreateToolhelp32Snapshot.restype = wt.HANDLE
    api.CloseHandle.argtypes = [wt.HANDLE]
    for prefix, struct in [('Process32', PROCESSENTRY32), ('Module32', MODULEENTRY32)]:
        for suffix in ['FirstW', 'NextW']:
            method = getattr(api, prefix + suffix)
            method.argtypes = [wt.HANDLE, ct.POINTER(struct)]
            method.restype = wt.BOOL
    return api


def _list_weixin_processes():
    api = _toolhelp()
    handle = api.CreateToolhelp32Snapshot(0x02, 0)
    if handle == ct.c_void_p(-1).value:
        if ct.get_last_error() == 5:
            raise PermissionError('无法枚举微信进程，请以与微信相同的用户和权限运行')
        raise OSError('无法枚举微信进程，请稍后重试')
    processes = []
    try:
        item = PROCESSENTRY32()
        item.dwSize = ct.sizeof(item)
        valid = api.Process32FirstW(handle, ct.byref(item))
        while valid:
            if item.exe.lower() == 'weixin.exe':
                processes.append((int(item.pid), int(item.parent)))
            valid = api.Process32NextW(handle, ct.byref(item))
    finally:
        api.CloseHandle(handle)
    return processes


def _process_window_pids():
    """Read visible top-level window owners; never activates any application."""
    api = ct.WinDLL('user32', use_last_error=True)
    callback_type = ct.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    api.EnumWindows.argtypes = [callback_type, wt.LPARAM]
    api.EnumWindows.restype = wt.BOOL
    api.IsWindowVisible.argtypes = [wt.HWND]
    api.IsWindowVisible.restype = wt.BOOL
    api.GetWindowThreadProcessId.argtypes = [wt.HWND, ct.POINTER(wt.DWORD)]
    api.GetWindowThreadProcessId.restype = wt.DWORD
    owners = set()

    @callback_type
    def collect(window, _parameter):
        if api.IsWindowVisible(window):
            owner = wt.DWORD()
            if api.GetWindowThreadProcessId(window, ct.byref(owner)) and owner.value:
                owners.add(int(owner.value))
        return True

    if not api.EnumWindows(collect, 0):
        raise OSError('无法枚举微信窗口')
    return owners


def _file_version(path):
    if os.name != 'nt':
        return ''
    try:
        api = ct.WinDLL('version', use_last_error=True)
        api.GetFileVersionInfoSizeW.argtypes = [wt.LPCWSTR, ct.POINTER(wt.DWORD)]
        api.GetFileVersionInfoSizeW.restype = wt.DWORD
        ignored = wt.DWORD()
        size = api.GetFileVersionInfoSizeW(str(path), ct.byref(ignored))
        if not size:
            return ''
        data = ct.create_string_buffer(size)
        api.GetFileVersionInfoW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ct.c_void_p]
        if not api.GetFileVersionInfoW(str(path), 0, size, data):
            return ''
        pointer, length = ct.c_void_p(), wt.UINT()
        api.VerQueryValueW.argtypes = [ct.c_void_p, wt.LPCWSTR, ct.POINTER(ct.c_void_p), ct.POINTER(wt.UINT)]
        if not api.VerQueryValueW(data, '\\', ct.byref(pointer), ct.byref(length)) or length.value < 24:
            return ''
        values = ct.cast(pointer, ct.POINTER(wt.DWORD))
        ms, ls = int(values[2]), int(values[3])
        return f'{ms >> 16}.{ms & 65535}.{ls >> 16}.{ls & 65535}'
    except (OSError, ValueError):
        return ''


def _dll_path(pid):
    api = _toolhelp()
    handle = api.CreateToolhelp32Snapshot(0x08 | 0x10, pid)
    if handle == ct.c_void_p(-1).value:
        if ct.get_last_error() == 5:
            raise PermissionError('无法读取微信模块，请以与微信相同的用户和权限运行')
        raise OSError('无法读取微信模块，请稍后重试')
    try:
        item = MODULEENTRY32()
        item.dwSize = ct.sizeof(item)
        valid = api.Module32FirstW(handle, ct.byref(item))
        while valid:
            if item.module.lower() == 'weixin.dll':
                return Path(item.path)
            valid = api.Module32NextW(handle, ct.byref(item))
    finally:
        api.CloseHandle(handle)
    raise RuntimeError('尚未找到已登录的新版微信，请打开微信后重试')


def _database_path(account):
    account = Path(os.path.expandvars(os.path.expanduser(str(account)))).resolve()
    if account.name.lower() == 'sns.db':
        account = account.parent.parent.parent
    database = account / 'db_storage' / 'sns' / 'sns.db'
    if not database.is_file():
        raise FileNotFoundError('所选文件夹中没有 db_storage/sns/sns.db，请选择微信账号数据文件夹')
    return account, database


def _cache_stamp(database):
    result = []
    for path in (database, Path(str(database) + '-wal')):
        try:
            info = path.stat()
            result.append((info.st_size, info.st_mtime_ns))
        except FileNotFoundError:
            result.append(None)
    return tuple(result)


def _atomic_text(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=path.parent,
                                         prefix='.' + path.name, suffix='.part', delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


class MomentsEngine:
    def __init__(self, workdir=None, bundle_dir=None, callback=None):
        self.workdir = Path(workdir or tempfile.gettempdir()).resolve()
        from _paths import runtime_root
        self.bundle_dir = runtime_root(bundle_dir)
        self.callback = callback
        self.connection_info = None
        self.account = None
        self.database = None
        self.snapshot_path = None
        self.avatar_snapshot_path = None
        self._profiles = []
        self._temporary = None
        self._session = None
        self._hook_failed = False
        self._compat_notice_sent = False
        self._operation_lock = threading.Lock()
        self._active_cancel = None
        self._disconnect_requested = False
        self._watch_lock = threading.Lock()
        self._watch_generation = 0
        self._last_change = 0.0
        self._last_phase = 'idle'
        self.diagnostic_path = self.workdir / 'diagnostics.jsonl'

    def _emit(self, event=None, **fields):
        payload = dict(event or {}, **fields)
        if payload.get('type') == 'phase':
            self._last_phase = payload.get('phase') or self._last_phase
        if self.callback is not None:
            try:
                self.callback(payload)
            except Exception:
                # UI callbacks never affect the snapshot/manifest transaction.
                pass

    def _phase(self, phase, message, **fields):
        self._emit(type='phase', phase=phase, message=message, **fields)

    def _error(self, error, recoverable=False):
        reference = self._record_error(error)
        if getattr(error, 'winerror', None) == 112 or getattr(error, 'errno', None) == 28:
            message = '保存磁盘空间不足，请释放空间或选择其他保存位置后重试。'
        elif getattr(error, 'winerror', None) == 206 or getattr(error, 'errno', None) == 36:
            message = '保存路径过长，请选择路径较短的文件夹后重试。'
        elif isinstance(error, PermissionError):
            message = '读取或写入被 Windows 拒绝，请以与微信相同的用户和权限运行，并检查导出目录权限。'
        elif isinstance(error, MemoryError):
            message = '当前可用内存不足，此前完整备份已保留；请关闭部分应用后重试。'
        elif isinstance(error, sqlite3.DatabaseError):
            message = '朋友圈数据库读取失败，请重新连接微信后重试。'
        elif isinstance(error, (TimeoutError, ConnectionError)):
            message = '当前步骤超时或连接中断，此前完整备份已保留，可稍后重试。'
        elif isinstance(error, FileNotFoundError):
            message = str(error) if not getattr(error, 'filename', None) else '程序资源或所选微信数据文件不存在。'
        elif isinstance(error, (RuntimeError, ValueError)):
            # Engine messages are fixed text; never publish download URLs or keys.
            message = str(error)
        else:
            stages = {'snapshot': '读取缓存', 'profiles': '整理相册', 'parsing': '解析记录',
                      'download': '保存媒体', 'publishing': '生成离线备份', 'connecting': '连接微信',
                      'watch': '监听缓存'}
            stage = stages.get(self._last_phase, '处理数据')
            message = f'{stage}未完成（{type(error).__name__}），已记录诊断信息，此前完整备份已保留。'
        if reference:
            message += f' 诊断编号：{reference}'
        try:
            error._moments_reported = True
        except (AttributeError, TypeError):
            pass
        self._emit(type='error', message=message, error_type=type(error).__name__, recoverable=recoverable,
                   phase=self._last_phase, reference=reference)

    def _record_error(self, error):
        """Persist useful fault locations without messages, URLs, keys or content."""
        reference = uuid.uuid4().hex[:8]
        connection = getattr(self, 'connection_info', None) or {}
        record = {'time': dt.datetime.now(UTC8).isoformat(timespec='seconds'),
                  'reference': reference, 'phase': self._last_phase,
                  'version': connection.get('version', ''),
                  'hook_supported': connection.get('hook_supported', False),
                  'error_type': type(error).__name__,
                  'errno': getattr(error, 'errno', None), 'winerror': getattr(error, 'winerror', None),
                  'frames': [{'module': Path(frame.filename).name, 'function': frame.name, 'line': frame.lineno}
                             for frame in traceback.extract_tb(error.__traceback__)]}
        try:
            self.diagnostic_path.parent.mkdir(parents=True, exist_ok=True)
            if self.diagnostic_path.is_file() and self.diagnostic_path.stat().st_size > 1_000_000:
                os.replace(self.diagnostic_path, self.diagnostic_path.with_suffix('.previous.jsonl'))
            with self.diagnostic_path.open('a', encoding='utf-8') as stream:
                stream.write(json.dumps(record, ensure_ascii=False) + '\n')
            return reference
        except OSError:
            return None

    @staticmethod
    def detect_weixin(pid=None):
        if os.name != 'nt':
            return None
        module_cache = {}

        def validate(candidate):
            dll = _dll_path(int(candidate))
            # Several genuine instances may use the same core DLL.
            key = str(dll).casefold()
            if key not in module_cache:
                digest = hashlib.sha256(dll.read_bytes()).hexdigest()
                module_cache[key] = (digest, _file_version(dll))
            digest, version = module_cache[key]
            return {'pid': int(candidate), 'dll_path': str(dll), 'version': version,
                    'sha256': digest, 'hook_supported': digest == EXPECTED_SHA256}

        if pid is not None:
            # A user's explicit choice is never silently replaced by another PID.
            return validate(pid)
        processes = _list_weixin_processes()
        if not processes:
            return None
        ids = {item[0] for item in processes}
        roots = sorted({item[0] for item in processes if item[1] not in ids})
        candidates, failures = [], []
        for candidate in roots:
            try:
                candidates.append(validate(candidate))
            except (OSError, RuntimeError) as error:
                # A stale or inaccessible orphan is not evidence of multi-login.
                failures.append(error)
        if not candidates:
            if any(isinstance(error, PermissionError) for error in failures):
                raise PermissionError('无法读取微信模块，请以与微信相同的用户和权限运行')
            raise RuntimeError('尚未找到可读取的微信主进程，请等待微信登录完成后重试')
        if len(candidates) == 1:
            candidates[0]['ignored_candidates'] = len(failures)
            return candidates[0]
        try:
            windows = _process_window_pids()
        except OSError:
            windows = set()
        visible = []
        for candidate in candidates:
            candidate['window_visible'] = candidate['pid'] in windows
            if candidate['window_visible']:
                visible.append(candidate)
        if len(visible) == 1:
            visible[0]['ignored_candidates'] = len(failures)
            return visible[0]
        raise WeixinProcessSelectionRequired(candidates)

    @staticmethod
    def discover_accounts():
        candidates = []
        def add(path, source):
            if not path:
                return
            text = os.path.expandvars(os.path.expanduser(str(path))).strip(' "\x00\r\n')
            if text and text.lower() not in {'mydocument:', 'mydocuments:'}:
                candidates.append((Path(text), source))
        home = Path.home()
        documents = [home / 'Documents']
        if os.name == 'nt':
            try:
                import winreg
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                    r'Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders') as key:
                    documents.append(Path(os.path.expandvars(winreg.QueryValueEx(key, 'Personal')[0])))
                for branch in [r'Software\Tencent\Weixin', r'Software\Tencent\WeChat']:
                    try:
                        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, branch) as key:
                            index = 0
                            while True:
                                try:
                                    name, value, _kind = winreg.EnumValue(key, index)
                                except OSError:
                                    break
                                index += 1
                                if isinstance(value, str) and any(word in name.lower() for word in ['path', 'dir']):
                                    add(value, '微信设置')
                    except OSError:
                        pass
            except (ImportError, OSError, TypeError):
                pass
        for document in documents:
            add(document / 'xwechat_files', '文档目录')
            add(document / 'WeChat Files', '文档目录')
        for variable, default in [('APPDATA', home / 'AppData' / 'Roaming'),
                                  ('LOCALAPPDATA', home / 'AppData' / 'Local')]:
            base = Path(os.environ.get(variable, str(default))) / 'Tencent'
            for product in ['xwechat', 'Weixin', 'WeChat']:
                config = base / product / 'config'
                if not config.is_dir():
                    continue
                for ini in list(config.glob('*.ini'))[:100]:
                    try:
                        raw = ini.read_bytes()[:65536]
                        encoding = 'utf-16' if raw.startswith((b'\xff\xfe', b'\xfe\xff')) else 'utf-8'
                        try:
                            content = raw.decode(encoding)
                        except UnicodeError:
                            content = raw.decode('mbcs' if os.name == 'nt' else 'utf-8', 'ignore')
                        content = content.replace('\x00', '')
                        for match in re.finditer(r'[A-Za-z]:[\\/][^\r\n"<>|]*', content):
                            add(match.group().strip(), '微信配置文件')
                    except OSError:
                        pass
        found = {}
        for root, source in candidates:
            for base in [root, root / 'xwechat_files']:
                try:
                    possible = [base]
                    if base.is_dir():
                        possible.extend(path for path in base.iterdir() if path.is_dir())
                    for path in possible:
                        if (path / 'db_storage' / 'sns' / 'sns.db').is_file():
                            resolved = path.resolve()
                            key = str(resolved).casefold()
                            found.setdefault(key, {'path': str(resolved), 'label': resolved.name, 'source': source})
                except OSError:
                    continue
        return sorted(found.values(), key=lambda value: value['label'].casefold())

    def _cancel_check(self, cancel):
        if cancel is not None and cancel.is_set():
            raise ExportCancelled('已取消当前操作')

    def _refresh_snapshot(self, cancel=None):
        self._cancel_check(cancel)
        self._phase('snapshot', '正在读取并校验朋友圈缓存')
        candidate = Path(self._temporary.name) / 'sns.next.sqlite'
        try:
            snapshot(self.connection_info['pid'], self.database, candidate, cancel=cancel, callback=self._emit)
            self._cancel_check(cancel)
            os.replace(candidate, self.snapshot_path)
        finally:
            candidate.unlink(missing_ok=True)

    def connect(self, account, pid=None, cancel=None, on_event=None):
        # Older GUI prototypes passed their cancellation Event as argument two.
        if pid is not None and hasattr(pid, 'is_set') and cancel is None:
            cancel, pid = pid, None
        if not self._operation_lock.acquire(blocking=False):
            raise RuntimeError('已有操作正在进行，请先停止')
        if on_event is not None:
            self.callback = on_event
        self._active_cancel = cancel or threading.Event()
        self._disconnect_requested = False
        try:
            self._cleanup()
            self._phase('connecting', '正在连接本机微信')
            self._cancel_check(self._active_cancel)
            if isinstance(account, dict):
                account = account.get('path') or account.get('account_directory')
            self.account, self.database = _database_path(account)
            info = self.detect_weixin(pid=pid)
            if info is None:
                raise RuntimeError('未检测到微信，请先打开并登录 Windows 微信')
            self.connection_info = info
            if info.get('ignored_candidates'):
                self._emit(type='log', message=f"已忽略无效或无法读取的旧进程，使用当前微信 PID {info['pid']}。")
            self.workdir.mkdir(parents=True, exist_ok=True)
            self._temporary = tempfile.TemporaryDirectory(prefix='moments-session-', dir=self.workdir)
            self.snapshot_path = Path(self._temporary.name) / 'sns.sqlite'
            self._refresh_snapshot(self._active_cancel)
            self._profiles = self._read_profiles(self._active_cancel)
            self._load_avatars(self._active_cancel)
            self._phase('connected', '已读取本机缓存作者，选择需要备份的相册', profile_count=len(self._profiles),
                        version=info.get('version', ''), hook_supported=info.get('hook_supported', False))
            return self.list_profiles()
        except (ExportCancelled, SnapshotCancelled):
            self._cleanup()
            self._emit(type='complete', cancelled=True, output='', report=None, watch=False, message='已取消连接')
            return []
        except Exception as error:
            self._cleanup()
            self._error(error)
            raise
        finally:
            self._active_cancel = None
            self._operation_lock.release()

    def _read_profiles(self, cancel=None):
        self._phase('profiles', '正在整理作者昵称、数量及日期范围')
        profiles = {}
        conn = sqlite3.connect(self.snapshot_path.as_uri() + '?mode=ro&immutable=1', uri=True)
        try:
            cursor = conn.execute('SELECT tid, user_name, CAST(content AS BLOB) FROM SnsTimeLine')
            for tid, username, content in cursor:
                self._cancel_check(cancel)
                if not username:
                    continue
                profile = profiles.setdefault(str(username), {
                    'username': str(username), 'nickname': '', 'count': 0, 'ordinary_count': 0,
                    'extra_count': 0, 'total_count': 0, 'media_count': 0, 'image_count': 0,
                    'video_count': 0, 'oldest': '', 'newest': '', 'invalid_count': 0, 'repaired_count': 0,
                })
                try:
                    post = parse_post(tid, content)
                    if post['username'] != username:
                        raise ValueError('Author metadata does not match database identity')
                    nickname = post['author']
                    if nickname:
                        profile['nickname'] = nickname
                    kind = post['kind']
                    profile['total_count'] += 1
                    profile['extra_count' if kind == 7 else 'ordinary_count'] += 1
                    media = post['_media']
                    profile['media_count'] += len(media)
                    profile['video_count'] += sum(item['type'] == '6' for item in media)
                    profile['image_count'] += sum(item['type'] != '6' for item in media)
                    profile['repaired_count'] += bool(post.get('parse_repaired'))
                    stamp = post['timestamp']
                    if stamp and kind != 7:
                        date = post['datetime']
                        profile['oldest'] = min(profile['oldest'], date) if profile['oldest'] else date
                        profile['newest'] = max(profile['newest'], date)
                except (ValueError, TypeError, ET.ParseError, UnicodeError, OverflowError, OSError, ZstdError):
                    profile['invalid_count'] += 1
                profile['count'] = profile['ordinary_count']
        finally:
            conn.close()
        for profile in profiles.values():
            profile['nickname'] = profile['nickname'] or profile['username']
        return sorted(profiles.values(), key=lambda item: (-item['ordinary_count'], item['nickname'].casefold()))

    def _load_avatars(self, cancel=None):
        database = self.account / 'db_storage' / 'head_image' / 'head_image.db'
        if not database.is_file():
            return
        target = Path(self._temporary.name) / 'avatars.sqlite'
        try:
            self._emit(type='log', message='正在读取本机头像缓存')
            snapshot(self.connection_info['pid'], database, target, cancel=cancel,
                     callback=lambda event: self._emit({**event, 'message': event.get('message', '').replace('朋友圈', '头像')}))
            avatars = save_avatars(target, (profile['username'] for profile in self._profiles),
                                   Path(self._temporary.name), cancel)
            self.avatar_snapshot_path = target
            for profile in self._profiles:
                avatar = avatars.get(profile['username'])
                if avatar:
                    profile['avatar_path'] = str(Path(self._temporary.name) / avatar['path'])
            self._emit(type='log', message=f'已匹配 {len(avatars)} 位作者的本机头像')
        except (ExportCancelled, SnapshotCancelled):
            raise
        except (OSError, RuntimeError, ValueError, sqlite3.Error):
            target.unlink(missing_ok=True)
            self._emit(type='log', message='本机头像缓存暂不可读取，将使用占位头像')

    def list_profiles(self):
        return copy.deepcopy(self._profiles)

    def _mark_changed(self):
        with self._watch_lock:
            self._watch_generation += 1
            self._last_change = time.monotonic()

    def _start_hook(self, username):
        """统一使用免注入的只读数据库变化监听路径（v2 已彻底移除 frida 原生 Hook）。"""
        del username
        if not self._compat_notice_sent:
            version = self.connection_info.get('version') or '未知版本'
            self._emit(type='log', message=f'使用兼容路径（微信 {version}）')
            self._compat_notice_sent = True

    def _stop_hook(self):
        session, self._session = self._session, None
        if session is not None:
            try:
                session.detach()
            except Exception:
                self._emit(type='log', message='微信进程已离线，原生监听已结束。')
        self._hook_script = None

    def _check_output(self, username, output):
        output = Path(output).expanduser().resolve()
        if self.account and (output == self.account or output.is_relative_to(self.account)):
            raise ValueError('请选择微信数据目录以外的备份文件夹')
        manifest = output / 'manifest.json'
        if manifest.is_file():
            try:
                previous = json.loads(manifest.read_text(encoding='utf-8'))
                owner = previous.get('profile_username')
                authors = {post.get('username') for post in previous.get('posts', []) if post.get('username')}
                if (owner and owner != username) or authors - {username}:
                    raise ValueError('该文件夹属于另一个作者，请为每个相册使用独立文件夹')
            except (json.JSONDecodeError, UnicodeError):
                raise ValueError('该文件夹中已有无法识别的 manifest.json，请选择新文件夹') from None
        output.mkdir(parents=True, exist_ok=True)
        return output

    def _publish(self, report, output, cancel):
        self._cancel_check(cancel)
        self._phase('publishing', '正在生成可离线浏览的备份')
        extra = report.pop('_extra_report', None)
        files = []
        if extra is not None:
            directory = output / '其他记录'
            files.extend([(directory / 'index.html', render_html(extra, directory)),
                          (directory / '朋友圈.md', render_markdown(extra, directory)),
                          (directory / 'manifest.json', json.dumps(extra, ensure_ascii=False, indent=2))])
        files.extend([(output / 'index.html', lambda: render_html(report, output)),
                      (output / '朋友圈.md', lambda: render_markdown(report, output)),
                      (output / 'manifest.json', json.dumps(report, ensure_ascii=False, indent=2))])
        self._cancel_check(cancel)
        # Cancellation is honoured before this short commit, never halfway through it.
        previous = {path: path.read_bytes() if path.is_file() else None for path, _text in files}
        committed = []
        try:
            for path, text in files:
                if callable(text):
                    text = text()  # Supplementary page now exists for local-link validation.
                _atomic_text(path, text)
                committed.append(path)
        except Exception:
            for path in reversed(committed):
                old = previous[path]
                if old is None:
                    path.unlink(missing_ok=True)
                else:
                    _atomic_text(path, old.decode('utf-8'))
            raise

    def _export_once(self, username, output, cancel):
        self._refresh_snapshot(cancel)
        self._cancel_check(cancel)
        resources = self.bundle_dir / 'resources'
        wasm = resources / 'wechat_wasm'
        report = export(self.snapshot_path, username, output, wasm, workers=8,
                        cancel=cancel, callback=self._emit, write_manifest=False, bundled_only=True)
        enrich_report(report, self.avatar_snapshot_path, output, cancel)
        if report.get('_extra_report') is not None:
            enrich_report(report['_extra_report'], self.avatar_snapshot_path, output / '其他记录', cancel)
        report['source'] = 'Windows 微信 ' + (self.connection_info.get('version') or '未知版本') + '；本机SNS缓存与腾讯CDN批量下载'
        self._publish(report, output, cancel)
        return report

    def run_export(self, username, out, watch=False, stop_event=None):
        if not self._operation_lock.acquire(blocking=False):
            raise RuntimeError('已有操作正在进行，请先停止')
        cancel = stop_event or threading.Event()
        self._active_cancel = cancel
        self._disconnect_requested = False
        report = None
        output = Path(out)
        try:
            if self.snapshot_path is None or self.connection_info is None:
                raise RuntimeError('请先连接本机微信')
            if username not in {profile['username'] for profile in self._profiles}:
                raise ValueError('请选择连接后列出的作者')
            output = self._check_output(username, out)
            if watch:
                self._start_hook(username)
            stamp = _cache_stamp(self.database)
            with self._watch_lock:
                generation = self._watch_generation
            report = self._export_once(username, output, cancel)
            self._emit(type='complete', output=str(output), report=report, cancelled=False,
                       watch=bool(watch), message='本机已缓存内容导出完成')
            if not watch:
                return report
            acknowledged, retry_at, retry_delay, failed = generation, 0.0, 1, False
            self._phase('watch', '正在监听缓存变化；在微信中加载更早动态可自动补入备份')
            while not cancel.wait(0.5):
                now = time.monotonic()
                if self._hook_failed and self._session is not None:
                    self._stop_hook()
                try:
                    current = _cache_stamp(self.database)
                    if current != stamp:
                        stamp = current
                        self._mark_changed()
                except OSError:
                    failed = True
                    self._mark_changed()
                with self._watch_lock:
                    generation, changed_at = self._watch_generation, self._last_change
                if generation <= acknowledged or now < retry_at or (not failed and now - changed_at < 2):
                    continue
                try:
                    report = self._export_once(username, output, cancel)
                    acknowledged, failed, retry_delay = generation, False, 1
                    self._emit(type='complete', output=str(output), report=report, cancelled=False,
                               watch=True, message='新加载的缓存内容已补入备份')
                    self._phase('watch', '继续监听更早动态')
                except (ExportCancelled, SnapshotCancelled):
                    raise
                except Exception as error:
                    failed = True
                    self._error(error, recoverable=True)
                    retry_at = time.monotonic() + retry_delay
                    retry_delay = min(5, retry_delay * 2)
            self._emit(type='complete', output=str(output), report=report, cancelled=True,
                       watch=True, message='已停止监听，上次完整备份已保留')
            return report or {'cancelled': True}
        except (ExportCancelled, SnapshotCancelled):
            self._emit(type='complete', output=str(output), report=report, cancelled=True,
                       watch=bool(watch), message='已取消当前批次，此前完整备份已保留')
            return {'cancelled': True, 'output': str(output), 'previous_report': report}
        except Exception as error:
            self._error(error)
            raise
        finally:
            self._stop_hook()
            self._active_cancel = None
            if self._disconnect_requested:
                self._cleanup()
            self._operation_lock.release()

    def _cleanup(self):
        self._stop_hook()
        if self._temporary is not None:
            self._temporary.cleanup()
            self._temporary = None
        self.snapshot_path = None
        self.avatar_snapshot_path = None
        self._profiles = []
        self.connection_info = None
        self._compat_notice_sent = False
        self.account = self.database = None

    def disconnect(self):
        self._disconnect_requested = True
        if self._active_cancel is not None:
            self._active_cancel.set()
        if self._operation_lock.acquire(blocking=False):
            try:
                self._cleanup()
            finally:
                self._operation_lock.release()


def discover():
    return {'weixin': MomentsEngine.detect_weixin(), 'accounts': MomentsEngine.discover_accounts()}
