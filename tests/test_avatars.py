"""Identity isolation, image validation and portable avatar rendering."""
from pathlib import Path as _Path
import sys as _sys
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1] / "backend"))

import io
from pathlib import Path
import sqlite3
import tempfile
import unittest
from PIL import Image
from avatar_cache import save_avatars, enrich_report
from build_moments_archive import render_html


class AvatarTests(unittest.TestCase):
    def test_only_requested_identities_and_valid_images_are_exported(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);db=root/'head.sqlite'
            stream=io.BytesIO();Image.new('RGB',(132,132),'blue').save(stream,'JPEG')
            c=sqlite3.connect(db);c.execute('CREATE TABLE head_image(username TEXT PRIMARY KEY,image_buffer BLOB,update_time INTEGER)')
            c.executemany('INSERT INTO head_image VALUES(?,?,?)', [('author',stream.getvalue(),1),('unrelated',stream.getvalue(),2),('bad',b'not an image',3)])
            c.commit();c.close()
            paths=save_avatars(db,['author','bad','missing'],root/'archive')
            self.assertEqual(set(paths),{'author'})
            self.assertEqual(len(list((root/'archive/avatars').glob('*.png'))),1)
            Image.open(root/'archive'/paths['author']['path']).verify()
            report={'profile_username':'author','posts':[{'username':'author','author':'A','text':'local record'}]}
            enrich_report(report,db,root/'archive')
            page=render_html(report,root/'archive')
            self.assertEqual(page.count('class="avatar-image"'),2)
            self.assertNotIn('unrelated',page)
            self.assertNotIn('src="http',page)

    def test_updated_images_do_not_replace_files_used_by_prior_manifests(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);db=root/'head.sqlite';c=sqlite3.connect(db)
            c.execute('CREATE TABLE head_image(username TEXT PRIMARY KEY,image_buffer BLOB,update_time INTEGER)')
            def image(color):
                stream=io.BytesIO();Image.new('RGB',(64,64),color).save(stream,'PNG');return stream.getvalue()
            c.execute('INSERT INTO head_image VALUES(?,?,?)',('author',image('red'),1));c.commit()
            old=save_avatars(db,['author'],root/'archive')['author']['path']
            previous=(root/'archive'/old).read_bytes()
            c.execute('UPDATE head_image SET image_buffer=?,update_time=2',(image('blue'),));c.commit();c.close()
            new=save_avatars(db,['author'],root/'archive')['author']['path']
            self.assertNotEqual(old,new)
            self.assertEqual((root/'archive'/old).read_bytes(),previous)

    def test_remote_or_outside_avatar_paths_use_placeholder(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            manifest={'profile_username':'author','avatars':{'author':{'path':'https://example.com/avatar.jpg'}},'posts':[{'username':'author','author':'A'}]}
            page=render_html(manifest,root)
            self.assertNotIn('class="avatar-image"',page)
            self.assertNotIn('example.com',page)
