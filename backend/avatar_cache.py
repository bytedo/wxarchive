"""Export validated local head-image cache entries for explicit identities only."""
from __future__ import annotations
import hashlib
import io
import os
from pathlib import Path
import sqlite3
import tempfile
import warnings
from PIL import Image, UnidentifiedImageError
from batch_sns_export import check_cancel


def save_avatars(database: Path, usernames, directory: Path, cancel=None) -> dict:
    """Never infer identity from nicknames or expose unrelated cache records."""
    result = {}
    if not database or not Path(database).is_file():
        return result
    connection = sqlite3.connect(Path(database).resolve().as_uri() + '?mode=ro&immutable=1', uri=True)
    try:
        for username in sorted({str(value) for value in usernames if value}):
            check_cancel(cancel)
            row = connection.execute('SELECT image_buffer, update_time FROM head_image WHERE username=?', (username,)).fetchone()
            if not row or not isinstance(row[0], bytes) or not 0 < len(row[0]) <= 5_000_000:
                continue
            temporary = None
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter('error', Image.DecompressionBombWarning)
                    with Image.open(io.BytesIO(row[0])) as image:
                        if image.width > 4096 or image.height > 4096:
                            continue
                        image.load()
                        image = image.convert('RGB')
                        image.thumbnail((256, 256))
                        # Content-addressed names preserve images used by an earlier manifest.
                        digest = hashlib.sha256(username.encode('utf-8') + b'\0' + row[0]).hexdigest()[:32]
                        folder = Path(directory) / 'avatars'
                        folder.mkdir(parents=True, exist_ok=True)
                        target = folder / (digest + '.png')
                        if not target.is_file():
                            with tempfile.NamedTemporaryFile(dir=folder, prefix='.', suffix='.part', delete=False) as stream:
                                temporary = Path(stream.name)
                                image.save(stream, format='PNG')
                            check_cancel(cancel)
                            os.replace(temporary, target)
                        result[username] = {'path': 'avatars/' + target.name, 'source': 'local_head_image_cache',
                                            'updated_at': row[1], 'historical': False}
            except (UnidentifiedImageError, Image.DecompressionBombError, Image.DecompressionBombWarning,
                    OSError, ValueError, SyntaxError):
                continue
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
    finally:
        connection.close()
    return result


def archive_identities(report: dict) -> set:
    names = {report.get('profile_username', '')}
    for post in report.get('posts') or []:
        names.add(post.get('username', ''))
        for kind in ('comments', 'likes'):
            for entry in post.get(kind) or []:
                names.add(entry.get('username', ''))
                names.add(entry.get('to_username', ''))
    return names - {''}


def enrich_report(report: dict, database: Path, directory: Path, cancel=None):
    report['avatars'] = save_avatars(database, archive_identities(report), directory, cancel)
    report['avatar_note'] = '头像来自本机最近缓存，可能与动态发布时不同；未缓存或无法读取时使用占位头像。'
