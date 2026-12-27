"""Export a selected, authorised Weixin SNS profile in bulk, without UI clicks.

Reads an offline SNS SQLite snapshot. CDN downloads are restricted to Tencent
media domains. Media keys are used in memory and are omitted from deliverables.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import gzip
import hashlib
import html
from http.client import IncompleteRead
import json
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import tempfile
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET

UTC8 = dt.timezone(dt.timedelta(hours=8))
TENCENT_CDN = ("qpic.cn", "wechat.com", "tc.qq.com", "video.qq.com", "wxqcloud.qq.com")
WASM_BASE = "https://aladin.wxqcloud.qq.com/aladin/ffmepeg/video-decode/1.2.46/"
from _paths import runtime_root
SCRIPT_DIR = runtime_root()
DECODER_SLOTS = threading.BoundedSemaphore(2)
XML_CONTROL = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]')
XML_NUMERIC_REF = re.compile(r'&#(?:(x)([0-9a-fA-F]+)|(\d+));')
XML_LITERAL_BLOCK = re.compile(r'<!\[CDATA\[.*?\]\]>|<!--.*?-->|<\?.*?\?>', re.S)


class ExportCancelled(Exception):
    pass


def check_cancel(cancel):
    if cancel is not None and cancel.is_set():
        raise ExportCancelled('已取消当前导出；此前完整备份已保留')


def emit(callback, kind, **payload):
    if callback is not None:
        callback({'type': kind, **payload})


def atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    name = None
    try:
        with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=path.parent,
                                         prefix='.' + path.name, suffix='.part', delete=False) as stream:
            name = Path(stream.name)
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        if name is not None:
            name.unlink(missing_ok=True)


def decode_content(content):
    if isinstance(content, (memoryview, bytearray)):
        content = bytes(content)
    if isinstance(content, bytes):
        if content.startswith(b"\x28\xb5\x2f\xfd"):
            from wx_zstd import decompress_zstd
            content = decompress_zstd(content, max_output_size=2_000_000)
        content = content.decode("utf-8", "strict")
    return content


def _xml_character(number):
    return (number in {9, 10, 13} or 0x20 <= number <= 0xd7ff
            or 0xe000 <= number <= 0xfffd or 0x10000 <= number <= 0x10ffff)


def _parse_xml(text):
    if not isinstance(text, str) or len(text) > 2_000_000 or re.search(r'<!DOCTYPE|<!ENTITY', text, re.I):
        raise ValueError('Unsupported SNS XML')
    try:
        return ET.fromstring(text), []
    except ET.ParseError:
        pass
    warnings = []
    if text.lstrip().startswith(('&lt;', '&#60;', '&#x3c;', '&#x3C;')):
        text = html.unescape(text)
        warnings.append('已还原外层 HTML 编码')
    text, removed = XML_CONTROL.subn('', text)
    if removed:
        warnings.append(f'已移除 XML 不允许的控制字符（{removed}处）')
    counts = {'reference': 0, 'ampersand': 0}
    def repair_segment(segment):
        def reference(match):
            value = int(match[2], 16) if match[1] else int(match[3])
            if _xml_character(value):
                return match[0]
            counts['reference'] += 1
            return ''
        segment = XML_NUMERIC_REF.sub(reference, segment)
        segment, count = re.subn(r'&(?!amp;|lt;|gt;|apos;|quot;|#\d+;|#x[0-9a-fA-F]+;)', '&amp;', segment)
        counts['ampersand'] += count
        return segment
    # Literal references inside CDATA/comments are text, not XML escapes.
    pieces, start = [], 0
    for match in XML_LITERAL_BLOCK.finditer(text):
        pieces.extend([repair_segment(text[start:match.start()]), match[0]])
        start = match.end()
    pieces.append(repair_segment(text[start:]))
    if counts['reference']:
        warnings.append(f"已移除无效 XML 字符引用（{counts['reference']}处）")
    if counts['ampersand']:
        warnings.append(f"已转义未编码的 & 符号（{counts['ampersand']}处）")
    return ET.fromstring(''.join(pieces)), warnings


def _number(value, default, warnings, label):
    try:
        return int(value)
    except (ValueError, TypeError, OverflowError):
        warnings.append(label + '无效，已使用默认值')
        return default


def _date(value, warnings, label):
    timestamp = _number(value, 0, warnings, label)
    if timestamp == 0:
        return timestamp, ''
    try:
        return timestamp, dt.datetime.fromtimestamp(timestamp, UTC8).strftime('%Y-%m-%d %H:%M:%S')
    except (ValueError, OverflowError, OSError):
        warnings.append(label + '超出有效范围，日期未记录')
        return 0, ''


def parse_post(tid, content):
    text = decode_content(content)
    root, warnings = _parse_xml(text)
    repaired = bool(warnings)
    tl = root if root.tag == "TimelineObject" else root.find(".//TimelineObject")
    if tl is None:
        raise ValueError("Missing TimelineObject")
    timestamp, date = _date(tl.findtext('createTime', '0'), warnings, '动态时间')
    body = tl.findtext("contentDesc", "")
    author = root.findtext(".//LocalExtraInfo/nickname", "")
    post = {
        "id": str(tl.findtext("id") or tid), "tid": str(tid),
        "author": author, "username": tl.findtext("username", ""),
        "datetime": date,
        "timestamp": timestamp, "text": body,
        "kind": _number(tl.findtext('ContentObject/type', '0'), 0, warnings, '动态类型'),
        "is_private": tl.findtext("private", "0") == "1",
        "link_title": tl.findtext("ContentObject/title", ""),
        "shared_link": tl.findtext("ContentObject/contentUrl", ""),
        "comments": [], "likes": [], "media": [], "_media": [],
    }
    for list_name, destination in [("comment_user_list", "comments"), ("like_user_list", "likes")]:
        for item in root.findall(".//" + list_name + "/user_comment"):
            if item.findtext("b_deleted", "0") != "0":
                continue
            interaction_time, interaction_date = _date(item.findtext('create_time', '0'), warnings, '评论时间')
            post[destination].append({
                "username": item.findtext("username", ""),
                "nickname": item.findtext("nickname", ""),
                "content": item.findtext("content", ""),
                "to_nickname": item.findtext("ref_nickname", ""),
                "to_username": item.findtext("ref_username", ""),
                "create_time": interaction_time,
                "create_time_str": interaction_date,
            })
    video_seed = None
    for element in tl.iter("enc"):
        if element.get("key"):
            video_seed = element.get("key")
            break
    for index, media in enumerate(tl.findall("ContentObject/mediaList/media")):
        md = {"id": media.findtext("id", ""), "type": media.findtext("type", ""), "index": index}
        for kind in ("url", "thumb"):
            element = media.find(kind)
            md[kind] = (element.text or "").strip() if element is not None else ""
            md[kind + "_attributes"] = dict(element.attrib) if element is not None else {}
        md["video_seed"] = video_seed
        post["_media"].append(md)
    if warnings:
        post['parse_warnings'] = list(dict.fromkeys(warnings))
        post['parse_repaired'] = repaired
    return post


def load_posts(database, username, diagnostics=None, cancel=None, callback=None):
    check_cancel(cancel)
    diagnostics = diagnostics if diagnostics is not None else {}
    diagnostics.update(records_total=0, records_loaded=0, records_skipped=0, records_repaired=0,
                       records_with_warnings=0, author_mismatch=0, errors=[], errors_omitted=0)
    conn = sqlite3.connect(f"file:{database.resolve().as_posix()}?mode=ro&immutable=1", uri=True)
    try:
        rows = conn.execute('SELECT tid, CAST(content AS BLOB) FROM SnsTimeLine WHERE user_name=?', (username,))
        result = []
        for tid, content in rows:
            check_cancel(cancel)
            diagnostics['records_total'] += 1
            try:
                post = parse_post(tid, content)
            except Exception as error:
                diagnostics['records_skipped'] += 1
                if len(diagnostics['errors']) < 100:
                    diagnostics['errors'].append({'tid': str(tid), 'error_type': type(error).__name__})
                else:
                    diagnostics['errors_omitted'] += 1
                continue
            # Both database identity and the embedded XML author must match.
            if post['username'] != username:
                diagnostics['author_mismatch'] += 1
                diagnostics['records_skipped'] += 1
                continue
            diagnostics['records_loaded'] += 1
            diagnostics['records_repaired'] += bool(post.get('parse_repaired'))
            diagnostics['records_with_warnings'] += bool(post.get('parse_warnings'))
            result.append(post)
        breaks = conn.execute("SELECT break_flag, COUNT(*) FROM SnsUserTimeLineBreakFlagV2 WHERE user_name=? GROUP BY break_flag", (username,)).fetchall()
    finally:
        conn.close()
    result.sort(key=lambda p: p["timestamp"], reverse=True)
    if diagnostics['records_with_warnings'] or diagnostics['records_skipped']:
        emit(callback, 'log', message=(f"已读取 {diagnostics['records_loaded']}/{diagnostics['records_total']} 条记录；"
             f"修复 {diagnostics['records_repaired']} 条，跳过 {diagnostics['records_skipped']} 条；详见归档解析说明。"))
    return [p for p in result if p["kind"] != 7], [p for p in result if p["kind"] == 7], breaks


def allowed_cdn(url):
    host = (urlsplit(url).hostname or "").lower()
    return any(host == suffix or host.endswith("." + suffix) for suffix in TENCENT_CDN)


def cdn_url(url, attrs):
    if not allowed_cdn(url):
        raise ValueError("This is a share link rather than a Tencent media file")
    parts = urlsplit(url)
    query = list(parse_qsl(parts.query, keep_blank_values=True))
    if not parts.query and attrs.get("token"):
        query += [("token", attrs["token"]), ("idx", attrs.get("enc_idx") or "1")]
    return urlunsplit(("https", parts.netloc, parts.path, urlencode(query), ""))


def file_type(data):
    if data.startswith(b"\xff\xd8\xff"): return "jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"): return "png"
    if data.startswith((b"GIF87a", b"GIF89a")): return "gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP": return "webp"
    if len(data) >= 12 and data[4:8] == b"ftyp":
        return "heic" if data[8:12] in {b"heic", b"heix", b"mif1"} else "avif" if data[8:12] == b"avif" else "mp4"
    if data.startswith(b"BM"): return "bmp"
    return None


def prepare_decoder(wasm_directory=None, bundled_only=False):
    """内置纯 Python ISAAC-64 解码器零外部文件依赖，保留签名兼容旧调用方。"""
    del wasm_directory, bundled_only
    return None


def decrypt(data, seed, is_video, wasm_directory=None, node_executable=None, helper_path=None, cancel=None):
    """使用内置纯 Python ISAAC-64 解密朋友圈媒体密文（保留旧参数签名向后兼容）。"""
    del wasm_directory, node_executable, helper_path
    check_cancel(cancel)
    if file_type(data):
        return data
    from wx_isaac64 import decrypt_media_bytes
    try:
        return decrypt_media_bytes(data, seed, is_video=bool(is_video), cancel=cancel)
    except InterruptedError:
        check_cancel(cancel)
        raise ExportCancelled('已取消当前导出；此前完整备份已保留') from None


def _file_info(path, cancel=None):
    digest, checksum, size = hashlib.sha256(), hashlib.md5(), 0
    with path.open('rb') as stream:
        kind = file_type(stream.read(32))
        if not kind:
            raise ValueError('Media signature did not validate')
        stream.seek(0)
        while True:
            check_cancel(cancel)
            block = stream.read(1024 * 1024)
            if not block:
                break
            size += len(block)
            digest.update(block)
            checksum.update(block)
    return {'extension': kind, 'size': size, 'sha256': digest.hexdigest(), 'md5': checksum.hexdigest()}


def _download_file(url, attrs, path, cancel):
    request = Request(cdn_url(url, attrs), headers={
        'User-Agent': 'MicroMessenger Client', 'Referer': 'https://weixin.qq.com/', 'Accept': '*/*'})
    for attempt in range(3):
        check_cancel(cancel)
        try:
            with urlopen(request, timeout=20) as response, path.open('wb') as stream:
                if not allowed_cdn(response.url):
                    raise ValueError('Unexpected media redirect')
                deadline, size = time.monotonic() + 25, 0
                try:
                    response.fp.raw._sock.settimeout(5)
                except AttributeError:
                    pass
                reader = getattr(response, 'read1', response.read)
                while True:
                    check_cancel(cancel)
                    if time.monotonic() >= deadline:
                        raise TimeoutError('媒体下载超时')
                    chunk = reader(256 * 1024)
                    if not chunk:
                        break
                    stream.write(chunk)
                    size += len(chunk)
                if size < 50:
                    raise ValueError('CDN returned an empty/expired media response')
                length = response.headers.get('Content-Length') if hasattr(response, 'headers') else None
                if length and str(length).isdigit() and int(length) != size:
                    raise IncompleteRead(b'', int(length) - size)
                return
        except (HTTPError, URLError, TimeoutError, ConnectionError, IncompleteRead) as error:
            retryable = not isinstance(error, HTTPError) or error.code in {408, 429, 500, 502, 503, 504}
            if isinstance(error, HTTPError):
                error.close()
            if attempt == 2 or not retryable:
                raise
            check_cancel(cancel)
            delay = 0.3 * (attempt + 1)
            if cancel is not None:
                if cancel.wait(delay):
                    check_cancel(cancel)
            else:
                time.sleep(delay)


def _decode_file(path, seed, is_video, wasm_directory, node_executable, helper_path, cancel):
    with path.open('rb') as stream:
        if file_type(stream.read(32)):
            return
    # Downloaded videos stay on disk; their cipher covers only the first 128 KiB.
    # Limit full-image decoders to two at once, independent of download concurrency.
    while not DECODER_SLOTS.acquire(timeout=0.2):
        check_cancel(cancel)
    try:
        check_cancel(cancel)
        with path.open('r+b') as stream:
            data = stream.read(131072) if is_video else stream.read()
            decoded = decrypt(data, seed, is_video, wasm_directory, node_executable, helper_path, cancel)
            check_cancel(cancel)
            stream.seek(0)
            stream.write(decoded)
    finally:
        DECODER_SLOTS.release()


def save_media(post, md, archive, wasm_directory, node_executable=None, helper_path=None, cancel=None):
    check_cancel(cancel)
    result = {'path': '', 'type': 'image', 'status': 'failed', 'note': ''}
    temporary = None
    try:
        url, attrs = md['url'], md['url_attributes']
        thumbnail = not allowed_cdn(url)
        if thumbnail:
            url, attrs = md['thumb'], md['thumb_attributes']
        is_video = md['type'] == '6' or any(value in url.lower() for value in ('snsvideodownload', '.mp4', '/video'))
        result['type'] = 'video' if is_video else 'image'
        id_key = re.sub(r'[^0-9]', '', post['id'])
        stem = re.sub(r'[^0-9]', '', post['datetime']) + '_' + id_key + '_' + str(md['index'] + 1)
        if id_key != post['id']:
            # Distinct ids can share stripped digits; the suffix keeps cached files unambiguous.
            stem += '_' + hashlib.sha256(post['id'].encode('utf-8')).hexdigest()[:8]
        if thumbnail:
            stem += '_card'
        directory = archive / 'media'
        directory.mkdir(parents=True, exist_ok=True)
        for existing in directory.glob(stem + '.*'):
            check_cancel(cancel)
            if existing.name.endswith('.part') or not existing.is_file():
                continue
            try:
                info = _file_info(existing, cancel)
            except (OSError, ValueError):
                continue  # One inaccessible/stale cached file never aborts other media.
            result.update(path=existing.relative_to(archive).as_posix(), status='saved',
                          size=info['size'], sha256=info['sha256'],
                          type='video' if info['extension'] == 'mp4' else 'image')
            if thumbnail:
                result['note'] = '分享卡片封面；原分享链接保留在正文旁'
            return result
        handle, name = tempfile.mkstemp(prefix='.' + stem + '-', suffix='.part', dir=directory)
        os.close(handle)
        temporary = Path(name)
        _download_file(url, attrs, temporary, cancel)
        seed = md.get('video_seed') if is_video and md.get('video_seed') else attrs.get('key')
        _decode_file(temporary, seed, is_video, wasm_directory, node_executable, helper_path, cancel)
        info = _file_info(temporary, cancel)
        destination = directory / (stem + '.' + info['extension'])
        check_cancel(cancel)
        os.replace(temporary, destination)
        result.update(path=destination.relative_to(archive).as_posix(), status='saved',
                      type='video' if info['extension'] == 'mp4' else 'image',
                      size=info['size'], sha256=info['sha256'])
        expected = attrs.get('md5', '').lower()
        if re.fullmatch(r'[a-f0-9]{32}', expected):
            result['source_md5_match'] = info['md5'] == expected
        if thumbnail:
            result['note'] = '分享卡片封面；原分享链接保留在正文旁'
    except HTTPError as error:
        result['note'] = f'CDN下载失败：HTTP {error.code}'
    except ExportCancelled:
        raise
    except Exception as error:
        result['note'] = '媒体处理失败：' + type(error).__name__
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
    return result


def download_group(posts, output, wasm_directory, workers, node_executable=None, helper_path=None,
                   cancel=None, callback=None, group='ordinary'):
    check_cancel(cancel)
    output.mkdir(parents=True, exist_ok=True)
    (output / "media").mkdir(exist_ok=True)
    total = sum(len(post['_media']) for post in posts)
    emit(callback, 'phase', phase='download', message='正在批量保存媒体', group=group,
         records=len(posts), total=total)
    completed = 0
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(workers, 8)))
    pending = {}
    iterator = ((post, media) for post in posts for media in post['_media'])
    def submit_next():
        check_cancel(cancel)
        try:
            post, media = next(iterator)
        except StopIteration:
            return False
        future = pool.submit(save_media, post, media, output, wasm_directory,
                             node_executable, helper_path, cancel)
        pending[future] = (post, media['index'])
        return True
    try:
        for _ in range(max(1, min(workers, 8))):
            if not submit_next():
                break
        while pending:
            check_cancel(cancel)
            done, _ = concurrent.futures.wait(pending, timeout=0.2,
                                             return_when=concurrent.futures.FIRST_COMPLETED)
            for future in done:
                check_cancel(cancel)
                post, index = pending.pop(future)
                try:
                    result = future.result()
                except ExportCancelled:
                    raise
                except Exception as error:
                    result = {'path': '', 'type': 'video' if post['_media'][index].get('type') == '6' else 'image',
                              'status': 'failed', 'note': '媒体处理失败：' + type(error).__name__}
                result['_index'] = index
                post['media'].append(result)
                completed += 1
                emit(callback, 'progress', phase='download', group=group, completed=completed,
                     total=total, status=result.get('status'))
                submit_next()
    finally:
        for future in pending:
            future.cancel()
        pool.shutdown(wait=True, cancel_futures=True)
    for post in posts:
        post["media"].sort(key=lambda m: m.pop("_index"))
        del post["_media"]
    return [m for p in posts for m in p["media"]]


def export(database, username, output, wasm_directory, workers=8, node_executable=None,
           helper_path=None, cancel=None, callback=None, write_manifest=True, bundled_only=False):
    check_cancel(cancel)
    diagnostics = {}
    posts, covers, breaks = load_posts(database, username, diagnostics, cancel, callback)
    prepare_decoder(wasm_directory, bundled_only=bundled_only)
    media = download_group(posts, output, wasm_directory, workers, node_executable, helper_path,
                           cancel, callback)
    saved = sum(m["status"] == "saved" for m in media)
    report = {
        "title": (posts[0]["author"] if posts else username) + " 的朋友圈备份",
        "captured_at": dt.datetime.now(UTC8).isoformat(timespec="seconds"),
        "source": "Windows 微信；本机 SNS 数据库快照与腾讯CDN批量下载",
        "profile_username": username,
        "completeness_note": "本备份包含本机已缓存的该相册普通动态，尚未验证更早的服务器历史是否全部加载。媒体为微信CDN当前提供的版本，可能经过压缩。其他类型的缓存记录在补充页面保留。",
        "statistics": {"posts": len(posts), "media_total": len(media), "media_saved": saved,
                       "media_failed": len(media) - saved, "images": sum(m["status"] == "saved" and m["type"] == "image" for m in media),
                       "videos": sum(m["status"] == "saved" and m["type"] == "video" for m in media),
                       "records_skipped": diagnostics['records_skipped'],
                       "records_repaired": diagnostics['records_repaired'],
                       "records_with_warnings": diagnostics['records_with_warnings']},
        "history_cache_flags": breaks, "posts": posts,
        'record_diagnostics': diagnostics,
        'parse_warnings': [],
    }
    if diagnostics['records_repaired']:
        report['parse_warnings'].append(f"已安全修复 {diagnostics['records_repaired']} 条缓存记录的 XML 编码，内容已保留。")
    if diagnostics['records_with_warnings'] > diagnostics['records_repaired']:
        report['parse_warnings'].append(f"有 {diagnostics['records_with_warnings']} 条记录包含编码或元数据提示，请查看对应动态的解析说明。")
    if diagnostics['records_skipped']:
        report['parse_warnings'].append(f"有 {diagnostics['records_skipped']} 条缓存记录无法解析或作者标识不一致，已跳过；详情见归档清单的 record_diagnostics。")
    if report['parse_warnings']:
        report['completeness_note'] += '\n解析说明：' + ' '.join(report['parse_warnings'])
    if covers:
        extra_directory = output / "其他记录"
        extra_media = download_group(covers, extra_directory, wasm_directory, workers,
                                     node_executable, helper_path, cancel, callback, 'extra')
        extra_saved = [m for m in extra_media if m["status"] == "saved"]
        extra_report = {
            "title": "补充缓存记录",
            "captured_at": report["captured_at"],
            "source": report["source"],
            "completeness_note": "这些是该账号本机缓存中的微信类型7记录，疑似封面或背景更换，未计入相册的普通动态。为避免遗漏，其媒体作为补充保存。",
            "statistics": {"records": len(covers), "media_total": len(extra_media), "media_saved": len(extra_saved),
                           "media_failed": len(extra_media) - len(extra_saved),
                           "images": sum(m["type"] == "image" for m in extra_saved),
                           "videos": sum(m["type"] == "video" for m in extra_saved)},
            "posts": covers,
        }
        check_cancel(cancel)
        if write_manifest:
            atomic_json(extra_directory / 'manifest.json', extra_report)
        else:
            report['_extra_report'] = extra_report
        report["extra_archive_path"] = "其他记录/index.html"
        report["extra_statistics"] = extra_report["statistics"]
    check_cancel(cancel)
    if write_manifest:
        atomic_json(output / 'manifest.json', report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--username", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--wasm-dir", type=Path, default=SCRIPT_DIR / "wechat_wasm")
    parser.add_argument("--workers", type=int, default=8)
    args = parser.parse_args()
    export(args.db, args.username, args.output, args.wasm_dir, max(1, min(args.workers, 16)))


if __name__ == "__main__":
    main()
