"""并发本地 HTTP + SSE + 二进制流后台服务合成数据回归测试。"""
from __future__ import annotations

from pathlib import Path as _Path
import sys as _sys
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1] / "backend"))

import base64
from contextlib import closing
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from PIL import Image

from desktop_server import start_server
from wx_isaac64 import decrypt_media_bytes


PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
JPEG_SIGNATURE = b"\xff\xd8\xff"
GIF_SIGNATURE = b"GIF89a"


class DesktopServerTests(unittest.TestCase):
    """验证并发 RPC、SSE 实时推送与零 Base64 二进制图片直出链路。"""

    def setUp(self):
        self._temp = tempfile.TemporaryDirectory(prefix="desktop-server-test-")
        self.server = start_server(
            demo=True,
            data_dir=f"{self._temp.name}/data",
            cache_dir=f"{self._temp.name}/cache",
        )
        self.port = self.server.server_address[1]
        self.token = self.server.token
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.stop_event.set()
        self.server.events.close()
        self.server.shutdown()
        self.server.server_close()
        self.server.backend.shutdown()
        self.thread.join(timeout=5)
        self._temp.cleanup()

    def rpc(self, method: str, params: dict | None = None, *, token: str | None = None) -> dict:
        data = json.dumps(params or {}, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        effective_token = self.token if token is None else token
        if effective_token:
            headers["X-Archive-Token"] = effective_token
        req = Request(f"{self.base_url}/api/rpc/{method}", data=data, headers=headers, method="POST")
        with urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def wait_job(self, job_id: str, timeout: float = 10.0) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            res = self.rpc("get_job", {"job_id": job_id})
            self.assertTrue(res["ok"])
            state = res["value"]["state"]
            if state in {"succeeded", "partial", "failed", "cancelled"}:
                return res["value"]
            time.sleep(0.05)
        self.fail(f"任务 {job_id} 超时未完成")

    def test_health_and_auth_guard(self):
        """健康检查免鉴权，RPC 必须携带有效令牌。"""
        with urlopen(f"{self.base_url}/api/health", timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(json.loads(resp.read().decode("utf-8")), {"ok": True})

        with self.assertRaises(HTTPError) as ctx:
            self.rpc("describe", token="invalid-token")
        self.assertEqual(ctx.exception.code, 401)
        ctx.exception.close()

    def test_moments_binary_assets_and_etag_304(self):
        """验证朋友圈连接、相册头像与动态图片的原生二进制直出及 304 缓存。"""
        desc = self.rpc("describe")
        self.assertTrue(desc["ok"])
        self.assertTrue(desc["value"]["demo"])

        discovered = self.rpc("discover")
        self.assertTrue(discovered["ok"])
        account_id = discovered["value"]["items"][0]["id"]

        connected = self.rpc("connect", {"account_id": account_id})
        self.assertTrue(connected["ok"])
        job = self.wait_job(connected["value"]["id"])
        self.assertEqual(job["state"], "succeeded")

        status = self.rpc("status")["value"]
        binding = {"account_id": status["account_id"], "source_generation": status["source_generation"]}

        # 连接后先执行一次朋友圈目录读取任务，建立预览 revision 与相册列表
        read_job = self.rpc("start_job", {**binding, "domain": "moments", "action": "read"})
        self.assertTrue(read_job["ok"])
        self.assertEqual(self.wait_job(read_job["value"]["id"])["state"], "succeeded")

        listing = self.rpc("list", {**binding, "domain": "moments"})
        self.assertTrue(listing["ok"])
        albums = listing["value"]["items"]
        self.assertGreater(len(albums), 0)
        preview_revision = listing["value"]["preview_revision"]
        album = albums[0]

        # 准备相册并获取动态列表
        prep = self.rpc("moments.prepare_album", {**binding, "album_id": album["id"]})
        self.assertTrue(prep["ok"])
        if prep["value"].get("job"):
            self.wait_job(prep["value"]["job"]["id"])

        posts_res = self.rpc("moments.posts", {
            **binding,
            "preview_revision": preview_revision,
            "album_id": album["id"],
            "limit": 10,
        })
        self.assertTrue(posts_res["ok"])
        posts = posts_res["value"]["items"]
        self.assertGreater(len(posts), 0)

        # 找到一张本地图片并通过二进制通道直接拉取 PNG
        media_asset_id = None
        for post in posts:
            for media in post.get("media", []):
                if media.get("asset_id"):
                    media_asset_id = media["asset_id"]
                    break
            if media_asset_id:
                break
        self.assertIsNotNone(media_asset_id)

        query = urlencode({
            **binding,
            "preview_revision": preview_revision,
            "album_id": album["id"],
            "asset_id": media_asset_id,
        })
        req = Request(f"{self.base_url}/api/binary/moments-asset?{query}", headers={"X-Archive-Token": self.token})
        with urlopen(req, timeout=10) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers["Content-Type"], "image/png")
            self.assertIn("immutable", resp.headers["Cache-Control"])
            etag = resp.headers["ETag"]
            self.assertTrue(etag)
            body = resp.read()
            self.assertTrue(body.startswith(PNG_SIGNATURE))

        # 使用 ETag 发起条件请求应命中 304
        req_304 = Request(
            f"{self.base_url}/api/binary/moments-asset?{query}",
            headers={"X-Archive-Token": self.token, "If-None-Match": etag},
        )
        with self.assertRaises(HTTPError) as ctx_304:
            urlopen(req_304, timeout=5)
        self.assertEqual(ctx_304.exception.code, 304)
        ctx_304.exception.close()

    def test_chat_binary_avatar_and_sse_events(self):
        """验证 SSE 实时事件流推送以及聊天头像二进制直出。"""
        received_events: list[dict] = []
        ready_flag = threading.Event()

        def listen_sse():
            req = Request(f"{self.base_url}/api/events", headers={"X-Archive-Token": self.token})
            try:
                with urlopen(req, timeout=10) as resp:
                    for raw_line in resp:
                        line = raw_line.decode("utf-8").strip()
                        if line == "event: ready":
                            ready_flag.set()
                        elif line.startswith("data: "):
                            payload = json.loads(line[6:])
                            if payload.get("event") == "job":
                                received_events.append(payload)
                                if payload["data"].get("state") in {"succeeded", "failed", "cancelled"}:
                                    break
            except Exception:
                pass

        listener = threading.Thread(target=listen_sse, daemon=True)
        listener.start()
        self.assertTrue(ready_flag.wait(timeout=3.0))

        discovered = self.rpc("discover")["value"]
        account_id = discovered["items"][0]["id"]
        connected = self.rpc("connect", {"account_id": account_id})["value"]
        self.wait_job(connected["id"])

        listener.join(timeout=3.0)
        self.assertGreater(len(received_events), 0)

        status = self.rpc("status")["value"]
        binding = {"account_id": status["account_id"], "source_generation": status["source_generation"]}
        prep_job = self.rpc("chat.prepare_cache", {**binding, "load_mode": "on_demand"})["value"]
        self.wait_job(prep_job["id"])

        chat_status = self.rpc("chat.status", binding)["value"]
        cache_revision = chat_status["cache_revision"]
        conversations = self.rpc("chat.conversations", {**binding, "cache_revision": cache_revision, "limit": 10})["value"]["items"]
        self.assertGreater(len(conversations), 0)

        # 服务端自动按需解析头像，无需客户端先请求 chat.profile
        target = conversations[0]
        query = urlencode({
            **binding,
            "cache_revision": cache_revision,
            "conversation_id": target["id"],
            "source_username": target["username"],
        })
        req = Request(f"{self.base_url}/api/binary/chat-avatar?{query}", headers={"X-Archive-Token": self.token})
        with urlopen(req, timeout=10) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers["Content-Type"], "image/png")
            self.assertTrue(resp.read().startswith(PNG_SIGNATURE))

    def test_v2_interactive_features_contract(self):
        """验证本轮新增交互依赖的全部后端接口契约：月份、锚点、筛选排序、聊天日历、定位与导出结果。"""
        discovered = self.rpc("discover")["value"]
        account_id = discovered["items"][0]["id"]
        connected = self.rpc("connect", {"account_id": account_id})["value"]
        self.assertEqual(self.wait_job(connected["id"])["state"], "succeeded")

        status = self.rpc("status")["value"]
        binding = {"account_id": status["account_id"], "source_generation": status["source_generation"]}

        # 1. 朋友圈月份目录与锚点恢复
        read_job = self.rpc("start_job", {**binding, "domain": "moments", "action": "read"})["value"]
        self.assertEqual(self.wait_job(read_job["id"])["state"], "succeeded")
        listing = self.rpc("list", {**binding, "domain": "moments"})["value"]
        preview_revision = listing["preview_revision"]
        album_id = listing["items"][0]["id"]

        prep_album = self.rpc("moments.prepare_album", {**binding, "album_id": album_id})["value"]
        if prep_album.get("job"):
            self.wait_job(prep_album["job"]["id"])

        months = self.rpc("moments.months", {**binding, "preview_revision": preview_revision, "album_id": album_id})
        self.assertTrue(months["ok"])
        self.assertGreater(len(months["value"]["items"]), 0)

        posts = self.rpc("moments.posts", {**binding, "preview_revision": preview_revision, "album_id": album_id, "limit": 5})["value"]
        anchor_id = posts["items"][-1]["post_id"]
        anchored = self.rpc("moments.posts", {
            **binding, "preview_revision": preview_revision, "album_id": album_id, "anchor_id": anchor_id, "limit": 5,
        })
        self.assertTrue(anchored["ok"])
        self.assertEqual(anchored["value"]["items"][0]["post_id"], anchor_id)
        self.assertTrue(anchored["value"]["previous_cursor"])

        # 2. 聊天类型筛选、排序、日历、查找、定位与导出结果契约
        chat_prep = self.rpc("chat.prepare_cache", {**binding, "load_mode": "on_demand"})["value"]
        self.assertEqual(self.wait_job(chat_prep["id"])["state"], "succeeded")
        cache_revision = self.rpc("chat.status", binding)["value"]["cache_revision"]

        groups = self.rpc("chat.conversations", {
            **binding, "cache_revision": cache_revision, "kind": "group", "order": "count", "limit": 20,
        })
        self.assertTrue(groups["ok"])
        self.assertTrue(all(item["is_group"] for item in groups["value"]["items"]))

        all_convs = self.rpc("chat.conversations", {
            **binding, "cache_revision": cache_revision, "kind": "all", "order": "recent", "limit": 20,
        })["value"]["items"]
        conv_id = all_convs[0]["id"]
        conv_prep = self.rpc("chat.prepare_conversation", {
            **binding, "cache_revision": cache_revision, "conversation_id": conv_id,
        })["value"]
        if conv_prep.get("job"):
            self.wait_job(conv_prep["job"]["id"])

        dates = self.rpc("chat.dates", {**binding, "cache_revision": cache_revision, "conversation_id": conv_id})
        self.assertTrue(dates["ok"])
        self.assertGreater(len(dates["value"]["items"]), 0)

        detail = self.rpc("chat.conversation", {
            **binding, "cache_revision": cache_revision, "conversation_id": conv_id, "offset": 0, "limit": 20,
        })
        self.assertTrue(detail["ok"])
        self.assertGreater(detail["value"]["participants_total"], 0)

        searched = self.rpc("chat.search", {
            **binding, "cache_revision": cache_revision, "conversation_id": conv_id, "query": "合成", "limit": 20,
        })
        self.assertTrue(searched["ok"])
        self.assertGreater(len(searched["value"]["items"]), 0)

        located = self.rpc("chat.locate", {
            **binding, "cache_revision": cache_revision, "conversation_id": conv_id,
            "message_id": searched["value"]["items"][0]["message_id"],
        })
        self.assertTrue(located["ok"])
        self.assertEqual(located["value"]["message_id"], searched["value"]["items"][0]["message_id"])

        # 按日期定位至该日首条消息，并验证可在完整时间线上前后双向翻页（不锁死单日）
        target_date = dates["value"]["items"][0]["date"]
        date_loc = self.rpc("chat.locate", {
            **binding, "cache_revision": cache_revision, "conversation_id": conv_id, "date": target_date,
        })
        self.assertTrue(date_loc["ok"])
        self.assertTrue(date_loc["value"]["message_id"])
        anchored_chat = self.rpc("chat.messages", {
            **binding, "cache_revision": cache_revision, "conversation_id": conv_id,
            "anchor_id": date_loc["value"]["message_id"], "direction": "forward", "limit": 2,
        })
        self.assertTrue(anchored_chat["ok"])
        self.assertEqual(anchored_chat["value"]["items"][0]["message_id"], date_loc["value"]["message_id"])
        self.assertIsNone(anchored_chat["value"]["date_from"])
        self.assertIsNone(anchored_chat["value"]["date_to"])
        if anchored_chat["value"]["next_cursor"]:
            newer_page = self.rpc("chat.messages", {
                **binding, "cache_revision": cache_revision, "conversation_id": conv_id,
                "cursor": anchored_chat["value"]["next_cursor"], "direction": "forward", "limit": 5,
            })
            self.assertTrue(newer_page["ok"])
            self.assertGreater(len(newer_page["value"]["items"]), 0)
        if anchored_chat["value"]["previous_cursor"]:
            older_page = self.rpc("chat.messages", {
                **binding, "cache_revision": cache_revision, "conversation_id": conv_id,
                "cursor": anchored_chat["value"]["previous_cursor"], "direction": "backward", "limit": 5,
            })
            self.assertTrue(older_page["ok"])
            self.assertGreater(len(older_page["value"]["items"]), 0)

        export_dir = f"{self._temp.name}/demo-export"
        export_job = self.rpc("chat.export", {
            **binding,
            "cache_revision": cache_revision,
            "scope": "current",
            "selected_ids": [conv_id],
            "formats": ["html"],
            "record_scope": "all",
            "output": export_dir,
        })
        self.assertTrue(export_job["ok"])
        finished = self.wait_job(export_job["value"]["id"])
        self.assertEqual(finished["state"], "succeeded")
        result = finished["result"]
        self.assertTrue(result.get("summary"))
        self.assertTrue(result.get("output_root") or result.get("html_path") or result.get("output"))

    def test_static_hosting_one_time_boot_cookie_and_csrf_protection(self):
        """验证原生 WebView2 宿主托管模式的一次性 boot_code、HttpOnly Cookie、目录穿越与 CSRF 防护。"""
        from pathlib import Path
        from urllib.request import HTTPRedirectHandler, build_opener

        static_root = Path(self._temp.name) / "static_dist"
        static_root.mkdir(parents=True, exist_ok=True)
        (static_root / "index.html").write_text("<!doctype html><title>v2</title>", encoding="utf-8")
        (Path(self._temp.name) / "secret.txt").write_text("top-secret", encoding="utf-8")

        srv = start_server(
            demo=True,
            data_dir=f"{self._temp.name}/static-data",
            cache_dir=f"{self._temp.name}/static-cache",
            static_dir=static_root,
        )
        host, port = srv.server_address[:2]
        base = f"http://{host}:{port}"
        thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            class _NoRedirect(HTTPRedirectHandler):
                def redirect_request(self, req, fp, code, msg, headers, newurl):
                    return None

            opener = build_opener(_NoRedirect)

            # 1. 未认证直接访问静态首页必须拒绝
            with self.assertRaises(HTTPError) as ctx:
                opener.open(f"{base}/", timeout=5)
            self.assertEqual(ctx.exception.code, 403)
            ctx.exception.close()

            # 2. 使用一次性 boot_code 换取 HttpOnly SameSite=Strict 会话 Cookie
            boot_code = srv.boot_code
            self.assertTrue(boot_code)
            with self.assertRaises(HTTPError) as redir:
                opener.open(f"{base}/?boot={boot_code}", timeout=5)
            self.assertEqual(redir.exception.code, 302)
            set_cookie = redir.exception.headers.get("Set-Cookie", "")
            self.assertIn("HttpOnly", set_cookie)
            self.assertIn("SameSite=Strict", set_cookie)
            cookie_pair = set_cookie.split(";", 1)[0]
            redir.exception.close()

            # 3. 二次复用同一 boot_code 必须被拒绝
            with self.assertRaises(HTTPError) as reuse:
                opener.open(f"{base}/?boot={boot_code}", timeout=5)
            self.assertEqual(reuse.exception.code, 403)
            reuse.exception.close()

            # 4. 携带会话 Cookie 可正常读取静态页并调用同源 RPC
            with urlopen(Request(f"{base}/", headers={"Cookie": cookie_pair}), timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                self.assertIn("<title>v2</title>", resp.read().decode("utf-8"))

            rpc_req = Request(
                f"{base}/api/rpc/describe",
                data=b"{}",
                headers={"Content-Type": "application/json", "Cookie": cookie_pair, "Origin": base},
                method="POST",
            )
            with urlopen(rpc_req, timeout=5) as resp:
                self.assertTrue(json.loads(resp.read().decode("utf-8"))["ok"])

            # 5. 跨站 Origin 携 Cookie 发起 RPC 必须被 CSRF 拦截
            csrf_req = Request(
                f"{base}/api/rpc/describe",
                data=b"{}",
                headers={"Content-Type": "application/json", "Cookie": cookie_pair, "Origin": "https://evil.example"},
                method="POST",
            )
            with self.assertRaises(HTTPError) as csrf:
                urlopen(csrf_req, timeout=5)
            self.assertEqual(csrf.exception.code, 401)
            csrf.exception.close()

            # 6. 目录穿越必须被拒绝
            with self.assertRaises(HTTPError) as trav:
                urlopen(Request(f"{base}/../secret.txt", headers={"Cookie": cookie_pair}), timeout=5)
            self.assertIn(trav.exception.code, (403, 404))
            trav.exception.close()
        finally:
            srv.shutdown()
            srv.server_close()
            srv.backend.shutdown()
            thread.join(timeout=5)

    def test_moments_full_image_resolution_and_fallback(self):
        """验证朋友圈 full=1 无损原图三级解析（已导出归档 -> 本地加密缓存 -> 腾讯 CDN 解密）及回落。"""
        discovered = self.rpc("discover")["value"]
        account_id = discovered["items"][0]["id"]
        connected = self.rpc("connect", {"account_id": account_id})["value"]
        self.assertEqual(self.wait_job(connected["id"])["state"], "succeeded")

        status = self.rpc("status")["value"]
        binding = {"account_id": status["account_id"], "source_generation": status["source_generation"]}
        read_job = self.rpc("start_job", {**binding, "domain": "moments", "action": "read"})["value"]
        self.assertEqual(self.wait_job(read_job["id"])["state"], "succeeded")

        listing = self.rpc("list", {**binding, "domain": "moments"})["value"]
        preview_revision = listing["preview_revision"]
        album_id = listing["items"][0]["id"]
        prep = self.rpc("moments.prepare_album", {**binding, "album_id": album_id})["value"]
        if prep.get("job"):
            self.wait_job(prep["job"]["id"])
        posts = self.rpc("moments.posts", {
            **binding, "preview_revision": preview_revision, "album_id": album_id, "limit": 10,
        })["value"]["items"]

        # 构造真实无损 JPEG 与 PNG 样本
        jpeg_buf = io.BytesIO()
        Image.new("RGB", (320, 240), (190, 96, 62)).save(jpeg_buf, format="JPEG", quality=95)
        saved_jpeg = jpeg_buf.getvalue()

        png_buf = io.BytesIO()
        Image.new("RGBA", (220, 160), (48, 128, 176, 255)).save(png_buf, format="PNG")
        cached_png = png_buf.getvalue()

        cdn_buf = io.BytesIO()
        Image.new("RGB", (400, 300), (74, 146, 98)).save(cdn_buf, format="JPEG", quality=92)
        cdn_jpeg = cdn_buf.getvalue()

        # 准备 1) 已保存归档原图 2) 本地加密缓存原图 3) 模拟 CDN 加密原图
        saved_root = (Path(self._temp.name) / "saved_archive").resolve()
        (saved_root / "media").mkdir(parents=True, exist_ok=True)
        saved_file = saved_root / "media" / "orig.jpg"
        saved_file.write_bytes(saved_jpeg)

        acc_root = (Path(self._temp.name) / "wx_account").resolve()
        cache_md5 = hashlib.md5(cached_png).hexdigest()
        cache_seed = "1234567890"
        cache_dir = acc_root / "cache" / cache_md5[:2]
        cache_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / f"{cache_md5}.dat").write_bytes(decrypt_media_bytes(cached_png, cache_seed, is_video=False))

        cdn_seed = "9876543210"
        cdn_cipher = decrypt_media_bytes(cdn_jpeg, cdn_seed, is_video=False)

        rev = self.server.backend._moments_revision
        self.assertIsNotNone(rev)
        saved_aid = "moments-thumb:full-saved-test"
        local_aid = "moments-thumb:full-local-test"
        cdn_aid = "moments-thumb:full-cdn-test"
        with closing(sqlite3.connect(rev.database)) as conn:
            conn.execute(
                "INSERT INTO assets VALUES(?,?,?)",
                (
                    saved_aid,
                    album_id,
                    json.dumps({
                        "kind": "thumb",
                        "media": {"type": "2", "url": ""},
                        "saved": {
                            "root": str(saved_root),
                            "path": "media/orig.jpg",
                            "size": len(saved_jpeg),
                            "sha256": hashlib.sha256(saved_jpeg).hexdigest(),
                        },
                    }),
                ),
            )
            conn.execute(
                "INSERT INTO assets VALUES(?,?,?)",
                (
                    local_aid,
                    album_id,
                    json.dumps({
                        "kind": "thumb",
                        "media": {
                            "type": "2",
                            "url": "",
                            "url_attributes": {"md5": cache_md5, "key": cache_seed},
                        },
                    }),
                ),
            )
            conn.execute(
                "INSERT INTO assets VALUES(?,?,?)",
                (
                    cdn_aid,
                    album_id,
                    json.dumps({
                        "kind": "thumb",
                        "media": {
                            "type": "2",
                            "url": "https://shmmsns.qpic.cn/mmsns/sample/0",
                            "url_attributes": {"key": cdn_seed, "token": "tok"},
                        },
                    }),
                ),
            )
            conn.commit()

        orig_synthetic, orig_account_root = rev.synthetic, rev.account_root
        rev.synthetic = False
        rev.account_root = acc_root
        try:
            # 1. 已保存归档 JPEG 原图无损直出
            q1 = urlencode({
                **binding, "preview_revision": preview_revision,
                "album_id": album_id, "asset_id": saved_aid, "full": 1,
            })
            with urlopen(Request(f"{self.base_url}/api/binary/moments-asset?{q1}", headers={"X-Archive-Token": self.token}), timeout=10) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.headers["Content-Type"], "image/jpeg")
                self.assertEqual(resp.headers["X-Media-Source"], "saved_archive_full")
                body = resp.read()
                self.assertTrue(body.startswith(JPEG_SIGNATURE))
                self.assertEqual(body, saved_jpeg)

            # 2. 本地微信加密缓存 PNG 原图解密直出
            q2 = urlencode({
                **binding, "preview_revision": preview_revision,
                "album_id": album_id, "asset_id": local_aid, "full": 1,
            })
            with urlopen(Request(f"{self.base_url}/api/binary/moments-asset?{q2}", headers={"X-Archive-Token": self.token}), timeout=10) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.headers["Content-Type"], "image/png")
                self.assertEqual(resp.headers["X-Media-Source"], "local_cache_full")
                self.assertEqual(resp.read(), cached_png)

            # 3. 腾讯 CDN 原图下载 + 纯 Python ISAAC-64 无损解密直出
            class _FakeResp:
                def __init__(self, data: bytes, url: str):
                    self._stream = io.BytesIO(data)
                    self._url = url
                    self.headers = {"Content-Length": str(len(data))}

                def geturl(self):
                    return self._url

                def read1(self, n=-1):
                    return self._stream.read(n)

                def read(self, n=-1):
                    return self._stream.read(n)

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

            class _FakeOpener:
                def open(self, req, timeout=15):
                    return _FakeResp(cdn_cipher, req.full_url)

            q3 = urlencode({
                **binding, "preview_revision": preview_revision,
                "album_id": album_id, "asset_id": cdn_aid, "full": 1, "allow_remote": 1,
            })
            with patch("desktop_server.build_opener", return_value=_FakeOpener()):
                with urlopen(Request(f"{self.base_url}/api/binary/moments-asset?{q3}", headers={"X-Archive-Token": self.token}), timeout=10) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.headers["Content-Type"], "image/jpeg")
                    self.assertEqual(resp.headers["X-Media-Source"], "remote_full")
                    self.assertEqual(resp.read(), cdn_jpeg)
        finally:
            rev.synthetic = orig_synthetic
            rev.account_root = orig_account_root

        # 4. 演示数据/视频封面请求 full=1 时自动无缝回落缩略图不报错
        synth_asset_id = next(
            m["asset_id"] for p in posts for m in p.get("media", []) if m.get("asset_id")
        )
        q4 = urlencode({
            **binding, "preview_revision": preview_revision,
            "album_id": album_id, "asset_id": synth_asset_id, "full": 1, "allow_remote": 1,
        })
        with urlopen(Request(f"{self.base_url}/api/binary/moments-asset?{q4}", headers={"X-Archive-Token": self.token}), timeout=10) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers["Content-Type"], "image/png")
            self.assertTrue(resp.read().startswith(PNG_SIGNATURE))

    def test_chat_media_full_image_and_fallback(self):
        """验证聊天 full=1 直出无损原图（含多帧 GIF）、缓存键隔离及不可用时平滑回落缩略图。"""
        gif_buf = io.BytesIO()
        frame1 = Image.new("RGB", (64, 64), (220, 80, 70))
        frame2 = Image.new("RGB", (64, 64), (70, 140, 220))
        frame1.save(gif_buf, format="GIF", save_all=True, append_images=[frame2], duration=120, loop=0)
        raw_gif = gif_buf.getvalue()
        gif_path = Path(self._temp.name) / "animated_orig.gif"
        gif_path.write_bytes(raw_gif)
        gif_sha = hashlib.sha256(raw_gif).hexdigest()

        thumb_buf = io.BytesIO()
        Image.new("RGBA", (64, 64), (90, 90, 90, 255)).save(thumb_buf, format="PNG")
        thumb_png = thumb_buf.getvalue()
        thumb_uri = "data:image/png;base64," + base64.b64encode(thumb_png).decode("ascii")

        base_params = {
            "account_id": "acc-demo",
            "source_generation": 1,
            "cache_revision": "rev-1",
            "conversation_id": "conv-1",
            "message_id": "msg-gif-1",
        }

        def fake_open_available(_params):
            return {
                "status": "available",
                "path": str(gif_path),
                "asset": {"mime_type": "image/gif", "sha256": gif_sha, "byte_length": len(raw_gif), "animated": True},
            }

        def fake_chat_media(_params):
            return {
                "status": "available",
                "asset": {"sha256": hashlib.sha256(thumb_png).hexdigest(), "width": 64, "height": 64, "animated": True},
            }

        with (
            patch.object(self.server.backend, "open_chat_media", side_effect=fake_open_available),
            patch.object(self.server.backend, "chat_media", side_effect=fake_chat_media),
            patch.object(self.server, "_extract_chat_media_uri", return_value=thumb_uri),
        ):
            # 1. full=1 返回原始无损多帧 GIF
            q_full = urlencode({**base_params, "full": 1})
            with urlopen(Request(f"{self.base_url}/api/binary/chat-media?{q_full}", headers={"X-Archive-Token": self.token}), timeout=10) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.headers["Content-Type"], "image/gif")
                self.assertEqual(resp.headers["X-Media-Source"], "local_full")
                self.assertEqual(resp.headers["X-Media-Animated"], "1")
                body = resp.read()
                self.assertTrue(body.startswith(GIF_SIGNATURE))
                self.assertEqual(body, raw_gif)

            # 2. 不带 full 仍命中独立缩略图通道（缓存键严格隔离）
            q_thumb = urlencode(base_params)
            with urlopen(Request(f"{self.base_url}/api/binary/chat-media?{q_thumb}", headers={"X-Archive-Token": self.token}), timeout=10) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.headers["Content-Type"], "image/png")
                self.assertEqual(resp.read(), thumb_png)

        # 3. 当 open_chat_media 不可用时，full=1 自动回落到缩略图 PNG
        fallback_params = {**base_params, "message_id": "msg-fallback-2", "full": 1}
        with (
            patch.object(self.server.backend, "open_chat_media", return_value={"status": "missing"}),
            patch.object(self.server.backend, "chat_media", side_effect=fake_chat_media),
            patch.object(self.server, "_extract_chat_media_uri", return_value=thumb_uri),
        ):
            q_fb = urlencode(fallback_params)
            with urlopen(Request(f"{self.base_url}/api/binary/chat-media?{q_fb}", headers={"X-Archive-Token": self.token}), timeout=10) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.headers["Content-Type"], "image/png")
                self.assertEqual(resp.read(), thumb_png)

    def test_idempotent_read_prep_jobs_avoid_busy(self):
        """验证相同只读准备任务（chat.prepare_conversation / chat.prepare_cache）并发发起时幂等复用不报 busy。"""
        discovered = self.rpc("discover")["value"]
        account_id = discovered["items"][0]["id"]
        connected = self.rpc("connect", {"account_id": account_id})["value"]
        self.assertEqual(self.wait_job(connected["id"])["state"], "succeeded")

        status = self.rpc("status")["value"]
        binding = {"account_id": status["account_id"], "source_generation": status["source_generation"]}

        # 1. chat.prepare_cache 并发调用复用同一 job
        first_cache = self.rpc("chat.prepare_cache", {**binding, "load_mode": "on_demand"})
        self.assertTrue(first_cache["ok"])
        second_cache = self.rpc("chat.prepare_cache", {**binding, "load_mode": "on_demand"})
        self.assertTrue(second_cache["ok"])
        self.assertEqual(first_cache["value"]["id"], second_cache["value"]["id"])
        self.assertEqual(self.wait_job(first_cache["value"]["id"])["state"], "succeeded")

        # 2. chat.prepare_conversation 同一会话并发调用复用同一 job，切换不同会话时取消旧任务后可无缝切换
        cache_revision = self.rpc("chat.status", binding)["value"]["cache_revision"]
        convs = self.rpc("chat.conversations", {
            **binding, "cache_revision": cache_revision, "limit": 5,
        })["value"]["items"]
        self.assertGreaterEqual(len(convs), 2)

        entered = threading.Event()
        release = threading.Event()
        original_run = self.server.backend._run_prepare_chat_conversation

        def slow_prepare(plan, cancel):
            entered.set()
            release.wait(5)
            return original_run(plan, cancel)

        with patch.object(self.server.backend, "_run_prepare_chat_conversation", side_effect=slow_prepare):
            p1 = self.rpc("chat.prepare_conversation", {
                **binding, "cache_revision": cache_revision, "conversation_id": convs[0]["id"],
            })
            self.assertTrue(p1["ok"])
            self.assertIsNotNone(p1["value"]["job"])
            self.assertTrue(entered.wait(5))

            # 同会话二次发起：直接复用原 job，不抛 busy
            p1_dup = self.rpc("chat.prepare_conversation", {
                **binding, "cache_revision": cache_revision, "conversation_id": convs[0]["id"],
            })
            self.assertTrue(p1_dup["ok"])
            self.assertEqual(p1_dup["value"]["job"]["id"], p1["value"]["job"]["id"])

            # 不同会话直接发起：按契约仍返回 busy（由前端抢占取消后无缝切换）
            p2_busy = self.rpc("chat.prepare_conversation", {
                **binding, "cache_revision": cache_revision, "conversation_id": convs[1]["id"],
            })
            self.assertFalse(p2_busy["ok"])
            self.assertEqual(p2_busy["error"]["code"], "busy")

            release.set()
            self.assertEqual(self.wait_job(p1["value"]["job"]["id"])["state"], "succeeded")

        # 3. 已准备完毕的会话再次调用直接 ready=True 且不启动任何 job
        p1_again = self.rpc("chat.prepare_conversation", {
            **binding, "cache_revision": cache_revision, "conversation_id": convs[0]["id"],
        })
        self.assertTrue(p1_again["ok"])
        self.assertTrue(p1_again["value"]["ready"])
        self.assertIsNone(p1_again["value"]["job"])

    def test_chat_media_list_filters_paging_and_locate(self):
        """验证 chat.media_list 图片/视频筛选、倒序分页、排除表情包及点击定位聊天位置。"""
        import hashlib
        import sqlite3
        from contextlib import closing
        from chat_cache import ChatCache

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shard = root / "message_0.sqlite"
            peer = "peer_media_demo"
            table = "Msg_" + hashlib.md5(peer.encode("utf-8")).hexdigest()
            with closing(sqlite3.connect(shard)) as conn:
                conn.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY)")
                conn.executemany("INSERT INTO Name2Id(rowid,user_name) VALUES(?,?)", [(1, "self_u"), (2, peer)])
                conn.execute(
                    f'CREATE TABLE "{table}"(local_id INTEGER PRIMARY KEY,server_id INTEGER,local_type INTEGER,'
                    "sort_seq INTEGER,real_sender_id INTEGER,create_time INTEGER,message_content,WCDB_CT_message_content INTEGER)"
                )
                rows = [
                    (1, 1001, 1, 1, 1, 1794000000, "普通文本消息", 0),
                    (2, 1002, 3, 2, 2, 1794000100, '<msg><img md5="aaa" length="1024"/></msg>', 0),
                    (3, 1003, 47, 3, 1, 1794000200, '<msg><emoji md5="bbb"/></msg>', 0),
                    (4, 1004, 43, 4, 2, 1794000300, '<msg><videomsg playlength="15" md5="ccc"/></msg>', 0),
                    (5, 1005, 3, 5, 1, 1794000400, '<msg><img md5="ddd" length="2048"/></msg>', 0),
                ]
                conn.executemany(f'INSERT INTO "{table}" VALUES(?,?,?,?,?,?,?,?)', rows)
                conn.commit()

            cache = ChatCache.build(
                root / "records.sqlite",
                [shard],
                account_id="acc-media",
                source_generation=1,
                revision="rev-media",
                read_at="2027-01-02T02:00:00+08:00",
                names={"self_u": "我", peer: "小林"},
            )
            conv_id = cache.list_conversations()[0]["id"]

            # 1. 全部媒体（2 图片 + 1 视频，排除 local_type=47 表情），按时间倒序且支持分页
            page1 = cache.media_messages(conv_id, kind="all", offset=0, limit=2)
            self.assertEqual(page1["total"], 3)
            self.assertEqual(page1["image_count"], 2)
            self.assertEqual(page1["video_count"], 1)
            self.assertEqual([i["media_kind"] for i in page1["items"]], ["image", "video"])
            self.assertEqual(page1["items"][1]["duration_ms"], 15000)
            self.assertEqual(page1["next_offset"], 2)

            page2 = cache.media_messages(conv_id, kind="all", offset=2, limit=2)
            self.assertEqual(len(page2["items"]), 1)
            self.assertIsNone(page2["next_offset"])

            # 2. 仅筛选图片 / 仅筛选视频
            only_imgs = cache.media_messages(conv_id, kind="image")
            self.assertEqual(only_imgs["total"], 2)
            self.assertTrue(all(i["media_kind"] == "image" for i in only_imgs["items"]))

            only_vids = cache.media_messages(conv_id, kind="video")
            self.assertEqual(only_vids["total"], 1)
            self.assertEqual(only_vids["items"][0]["media_kind"], "video")

            # 3. 拿到媒体 message_id 直接定位回原聊天消息位置
            target_mid = only_vids["items"][0]["message_id"]
            located = cache.locate(conv_id, message_id=target_mid)
            self.assertEqual(located["message_id"], target_mid)
            self.assertEqual(located["record_index"], only_vids["items"][0]["record_index"])


if __name__ == "__main__":
    unittest.main()
