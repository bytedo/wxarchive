"""基于仓库 CHANGELOG.md 与 GitHub Release 的更新引擎离线单元测试（零外部网络请求）。"""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import zipfile

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import desktop_server
from updater import (
    UpdateError,
    UpdateManager,
    compare_versions,
    parse_changelog_latest,
    validate_github_url,
)


def _make_zip_bytes(entries: dict[str, bytes]) -> tuple[bytes, str]:
    with tempfile.TemporaryDirectory() as tmp:
        zpath = Path(tmp) / "pkg.zip"
        with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as zf:
            for name, content in entries.items():
                zf.writestr(name, content)
        raw = zpath.read_bytes()
    return raw, hashlib.sha256(raw).hexdigest()


def _wait_state(manager: UpdateManager, wanted: set[str], timeout: float = 5.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        st = manager.status()
        if st["state"] in wanted:
            return st
        time.sleep(0.03)
    raise AssertionError(f"等待更新状态 {wanted} 超时，当前状态：{manager.status()}")


class UpdaterTests(unittest.TestCase):
    def test_semver_comparison(self):
        self.assertEqual(compare_versions("2.1.0", "2.0.0"), 1)
        self.assertEqual(compare_versions("2.1.0", "v2.1.0"), 0)
        self.assertEqual(compare_versions("2.1.0", "2.1.0-beta.1"), 1)
        self.assertEqual(compare_versions("2.1.0-beta.2", "2.1.0-beta.1"), 1)
        self.assertEqual(compare_versions("2.0.9", "2.1.0"), -1)

    def test_parse_changelog_latest_extracts_version_meta_and_clean_notes(self):
        md = (
            "# 更新日志\n\n"
            "## 2.1.1 (2027-01-03)\n"
            "<!-- update: min_backend=2.1.0; protocol=1 -->\n\n"
            "### 体验优化\n"
            "- **聊天气泡**：优化暗黑模式对比度。\n\n"
            "## 2.1.0 (2027-01-02)\n"
            "- 旧版说明。\n"
        )
        parsed = parse_changelog_latest(md)
        self.assertEqual(parsed["version"], "2.1.1")
        self.assertEqual(parsed["tag"], "v2.1.1")
        self.assertEqual(parsed["published_at"], "2027-01-03")
        self.assertEqual(parsed["min_backend_version"], "2.1.0")
        self.assertEqual(parsed["protocol_version"], 1)
        self.assertIn("优化暗黑模式对比度", parsed["notes"])
        self.assertNotIn("min_backend", parsed["notes"])
        self.assertNotIn("旧版说明", parsed["notes"])

    def test_github_url_whitelist_guard(self):
        self.assertTrue(
            validate_github_url("https://raw.githubusercontent.com/bytedo/wxarchive/main/CHANGELOG.md")
        )
        self.assertTrue(
            validate_github_url("https://github.com/bytedo/wxarchive/releases/download/v2.1.0/SHA256SUMS.json")
        )
        for bad in (
            "http://github.com/bytedo/wxarchive/releases/latest",
            "https://evil-github.com/wxarchive.zip",
            "https://example.com/CHANGELOG.md",
            "file:///C:/Windows/win.ini",
        ):
            with self.assertRaises(UpdateError):
                validate_github_url(bad)

    def test_hot_ui_update_from_changelog_apply_persist_and_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            bundled = root / "dist"
            bundled.mkdir(parents=True)
            (bundled / "index.html").write_text("<html>bundled-2.1.0</html>", encoding="utf-8")

            ui_zip_bytes, ui_sha = _make_zip_bytes({
                "index.html": b"<html>hot-2.1.1</html>",
                "assets/app.js": b"console.log('2.1.1');",
            })
            changelog_md = (
                "# 更新日志\n\n"
                "## 2.1.1 (2027-01-03)\n"
                "<!-- update: min_backend=2.1.0; protocol=1 -->\n\n"
                "### 界面更新\n"
                "- **热更测试**：修复气泡对齐并支持无重启秒级更新。\n"
            )
            checksums = {
                "version": "2.1.1",
                "files": {"wxarchive_ui_v2.1.1.zip": ui_sha},
                "sizes": {"wxarchive_ui_v2.1.1.zip": len(ui_zip_bytes)},
            }

            def fake_fetch(url: str, _max: int) -> bytes:
                if url.endswith("/CHANGELOG.md"):
                    return changelog_md.encode("utf-8")
                if url.endswith("/SHA256SUMS.json"):
                    return json.dumps(checksums).encode("utf-8")
                raise AssertionError(f"未预期请求：{url}")

            def fake_download(_url: str, dest: Path, *, expected_sha256: str, on_progress=None, **_kw):
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(ui_zip_bytes)
                if on_progress:
                    on_progress(len(ui_zip_bytes), len(ui_zip_bytes))
                actual = hashlib.sha256(ui_zip_bytes).hexdigest()
                if expected_sha256 and actual != expected_sha256:
                    raise UpdateError("checksum_mismatch", "校验失败")
                return len(ui_zip_bytes), actual

            switched_dirs: list[Path] = []
            mgr = UpdateManager(
                data_dir=data_dir,
                bundled_static_dir=bundled,
                core_version="2.1.0",
                protocol_version=1,
                on_static_dir_changed=switched_dirs.append,
                fetcher=fake_fetch,
                downloader=fake_download,
            )

            checked = mgr.check(force=True)
            self.assertEqual(checked["state"], "available")
            self.assertTrue(checked["has_update"])
            self.assertEqual(checked["update_mode"], "hot_ui")
            self.assertIn("修复气泡对齐", checked["latest"]["notes"])

            mgr.apply()
            done = _wait_state(mgr, {"ready_reload", "error"})
            self.assertEqual(done["state"], "ready_reload", done)
            self.assertTrue(done["hot_ui_active"])
            self.assertEqual(done["effective_version"], "2.1.1")
            self.assertEqual(len(switched_dirs), 1)
            self.assertEqual((mgr.active_static_dir() / "index.html").read_text(encoding="utf-8"), "<html>hot-2.1.1</html>")

            # 重启后自动加载热更界面
            mgr_restarted = UpdateManager(
                data_dir=data_dir,
                bundled_static_dir=bundled,
                core_version="2.1.0",
                protocol_version=1,
            )
            self.assertTrue(mgr_restarted.status()["hot_ui_active"])
            self.assertEqual(mgr_restarted.effective_version(), "2.1.1")

            # 核心版本升级后旧热更自动失效
            mgr_upgraded = UpdateManager(
                data_dir=data_dir,
                bundled_static_dir=bundled,
                core_version="2.2.0",
                protocol_version=1,
            )
            self.assertFalse(mgr_upgraded.status()["hot_ui_active"])
            self.assertEqual(mgr_upgraded.effective_version(), "2.2.0")

            # 一键恢复内置界面
            rolled = mgr.rollback_hot_ui()
            self.assertFalse(rolled["hot_ui_active"])
            self.assertEqual(rolled["effective_version"], "2.1.0")
            self.assertEqual(mgr.active_static_dir(), bundled.resolve())

    def test_hot_ui_rejects_zipslip(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bundled = root / "dist"
            bundled.mkdir()
            (bundled / "index.html").write_text("<html>ok</html>", encoding="utf-8")

            bad_zip, bad_sha = _make_zip_bytes({
                "../escape.txt": b"pwn",
                "index.html": b"<html>bad</html>",
            })
            changelog_md = "## 2.1.2 (2027-01-04)\n<!-- update: min_backend=2.1.0; protocol=1 -->\n- test\n"
            checksums = {"files": {"wxarchive_ui_v2.1.2.zip": bad_sha}, "sizes": {"wxarchive_ui_v2.1.2.zip": len(bad_zip)}}

            def fake_fetch(url: str, _max: int) -> bytes:
                return changelog_md.encode("utf-8") if url.endswith("CHANGELOG.md") else json.dumps(checksums).encode("utf-8")

            mgr = UpdateManager(
                data_dir=root / "data",
                bundled_static_dir=bundled,
                core_version="2.1.0",
                fetcher=fake_fetch,
                downloader=lambda _u, dest, **_kw: (dest.parent.mkdir(parents=True, exist_ok=True) or dest.write_bytes(bad_zip) or len(bad_zip), bad_sha),
            )
            mgr.check(force=True)
            mgr.apply()
            failed = _wait_state(mgr, {"error", "ready_reload"})
            self.assertEqual(failed["state"], "error")
            self.assertEqual(failed["error"]["code"], "unsafe_archive")
            self.assertFalse((root / "escape.txt").exists())

    def test_full_package_fallback_to_release_tag_api(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bundled = root / "dist"
            bundled.mkdir()
            (bundled / "index.html").write_text("<html>ok</html>", encoding="utf-8")

            full_zip, full_sha = _make_zip_bytes({
                "微信归档/微信归档.exe": b"MZ-new",
                "微信归档/dist/index.html": b"<html>2.2.0</html>",
            })
            changelog_md = "## 2.2.0 (2027-01-10)\n\n### 核心更新\n- 新增后端解析能力。\n"

            def fake_fetch(url: str, _max: int) -> bytes:
                if url.endswith("/CHANGELOG.md"):
                    return changelog_md.encode("utf-8")
                if url.endswith("/SHA256SUMS.json"):
                    raise HTTPError(url, 404, "Not Found", hdrs=None, fp=io.BytesIO(b""))
                return json.dumps({
                    "tag_name": "v2.2.0",
                    "assets": [
                        {
                            "name": "wxarchive_v2.2.0_Windows_x64.zip",
                            "browser_download_url": "https://github.com/bytedo/wxarchive/releases/download/v2.2.0/wxarchive_v2.2.0_Windows_x64.zip",
                            "size": len(full_zip),
                        }
                    ],
                }).encode("utf-8")

            mgr = UpdateManager(
                data_dir=root / "data",
                bundled_static_dir=bundled,
                core_version="2.1.0",
                fetcher=fake_fetch,
                downloader=lambda _u, dest, **_kw: (dest.parent.mkdir(parents=True, exist_ok=True) or dest.write_bytes(full_zip) or len(full_zip), full_sha),
            )
            checked = mgr.check(force=True)
            self.assertEqual(checked["state"], "available")
            self.assertEqual(checked["update_mode"], "full_package")

            mgr.apply()
            staged = _wait_state(mgr, {"ready_restart", "error"})
            self.assertEqual(staged["state"], "ready_restart", staged)
            self.assertEqual(staged["staged_version"], "2.2.0")

            manual = mgr.launch_full_install()
            self.assertFalse(manual["scheduled"])
            self.assertTrue(Path(manual["manual_dir"]).is_dir())

    def test_http_rpc_hot_ui_switches_served_index_immediately(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bundled = root / "dist"
            bundled.mkdir()
            (bundled / "index.html").write_text("<html>old-ui</html>", encoding="utf-8")

            ui_zip, ui_sha = _make_zip_bytes({"index.html": b"<html>new-hot-ui</html>"})
            changelog_md = (
                f"## 9.9.9 (2027-02-01)\n"
                f"<!-- update: min_backend=1.0.0; protocol={desktop_server.PROTOCOL_VERSION} -->\n\n"
                f"- 界面秒级热更新测试。\n"
            )
            checksums = {"files": {"wxarchive_ui_v9.9.9.zip": ui_sha}, "sizes": {"wxarchive_ui_v9.9.9.zip": len(ui_zip)}}

            server = desktop_server.start_server(
                demo=True,
                data_dir=str(root / "data"),
                cache_dir=str(root / "cache"),
                static_dir=bundled,
                token="test-update-token",
            )
            server.updater._fetcher = lambda url, _m: (
                changelog_md.encode("utf-8") if url.endswith("CHANGELOG.md") else json.dumps(checksums).encode("utf-8")
            )
            server.updater._downloader = lambda _u, dest, **_kw: (
                dest.parent.mkdir(parents=True, exist_ok=True) or dest.write_bytes(ui_zip) or len(ui_zip),
                ui_sha,
            )
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{server.server_address[1]}"
            headers = {"X-Archive-Token": "test-update-token", "Content-Type": "application/json"}
            cookie_hdr = {"Cookie": f"{desktop_server.SESSION_COOKIE_NAME}=test-update-token"}

            try:
                with urlopen(Request(f"{base}/", headers=cookie_hdr), timeout=5) as resp:
                    self.assertEqual(resp.read().decode("utf-8"), "<html>old-ui</html>")

                with urlopen(Request(f"{base}/api/rpc/update.check", data=b'{"force":true}', headers=headers), timeout=5) as resp:
                    res = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(res["ok"])
                    self.assertEqual(res["value"]["update_mode"], "hot_ui")

                with urlopen(Request(f"{base}/api/rpc/update.apply", data=b"{}", headers=headers), timeout=5) as resp:
                    self.assertTrue(json.loads(resp.read().decode("utf-8"))["ok"])

                _wait_state(server.updater, {"ready_reload", "error"})
                with urlopen(Request(f"{base}/", headers=cookie_hdr), timeout=5) as resp:
                    self.assertEqual(resp.read().decode("utf-8"), "<html>new-hot-ui</html>")
            finally:
                server.shutdown()
                server.server_close()
                server.backend.shutdown()
                thread.join(timeout=3)

    @unittest.skipUnless(sys.platform == "win32", "Windows 完整包替换脚本测试仅在 Windows 运行")
    def test_host_managed_powershell_upgrade_replaces_files_and_cleans_up(self):
        """模拟 GUI 宿主以 CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP 真实拉起 PowerShell 5.1 完成原子替换。"""
        import os
        import subprocess

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 刻意包含空格、括号与中文目录，还原真实下载解压路径
            app_dir = root / "wxarchive_v2.1.0_Windows_x64 (1)" / "微信归档"
            (app_dir / "dist").mkdir(parents=True)
            (app_dir / "backend").mkdir(parents=True)
            (app_dir / "微信归档.exe").write_bytes(b"OLD-HOST-2.1.0")
            (app_dir / "WebView2Loader.dll").write_bytes(b"OLD-WV2")
            (app_dir / "dist" / "index.html").write_text("<html>old-2.1.0</html>", encoding="utf-8")
            (app_dir / "backend" / "MomentsBackendServer.exe").write_bytes(b"OLD-BACKEND-2.1.0")

            data_dir = root / "微信归档" / "desktop-v2" / "backend"
            hot_marker = data_dir / "hot-updates" / "active.json"
            hot_marker.parent.mkdir(parents=True)
            hot_marker.write_text('{"ui_version":"2.1.1"}', encoding="utf-8")

            full_zip, full_sha = _make_zip_bytes({
                "微信归档/微信归档.exe": b"NEW-HOST-2.2.1",
                "微信归档/WebView2Loader.dll": b"NEW-WV2",
                "微信归档/dist/index.html": b"<html>new-2.2.1</html>",
                "微信归档/backend/MomentsBackendServer.exe": b"NEW-BACKEND-2.2.1",
            })
            changelog_md = "## 2.2.1 (2027-01-02)\n<!-- update: min_backend=2.2.1; protocol=1 -->\n- 升级测试\n"
            checksums = {
                "files": {"wxarchive_v2.2.1_Windows_x64.zip": full_sha},
                "sizes": {"wxarchive_v2.2.1_Windows_x64.zip": len(full_zip)},
            }

            mgr = UpdateManager(
                data_dir=data_dir,
                bundled_static_dir=app_dir / "dist",
                app_dir=app_dir,
                core_version="2.1.0",
                fetcher=lambda url, _m: (
                    changelog_md.encode("utf-8") if url.endswith("CHANGELOG.md") else json.dumps(checksums).encode("utf-8")
                ),
                downloader=lambda _u, dest, **_kw: (
                    dest.parent.mkdir(parents=True, exist_ok=True) or dest.write_bytes(full_zip) or len(full_zip),
                    full_sha,
                ),
            )
            mgr.check(force=True)
            mgr.apply()
            staged = _wait_state(mgr, {"ready_restart", "error"})
            self.assertEqual(staged["state"], "ready_restart", staged)

            res = mgr.launch_full_install(parent_pid=0, host_managed=True)
            self.assertTrue(res["scheduled"])
            self.assertTrue(res["host_managed"])
            script_path = Path(res["script_path"])
            config_path = script_path.with_suffix(".json")
            self.assertTrue(script_path.is_file())
            self.assertTrue(config_path.is_file())

            # 改写配置中的 wait_pid=0 且将假 exe 启动替换为日志记录，避免拉起无效假二进制弹窗
            cfg = json.loads(config_path.read_text(encoding="utf-8"))
            cfg["wait_pid"] = 0
            cfg["host_exe"] = str(app_dir / "微信归档.exe")
            config_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

            script_text = script_path.read_text(encoding="utf-8-sig").replace(
                "Start-Process -FilePath $hostExe -WorkingDirectory $dstDir -WindowStyle Normal",
                "Write-UpgradeLog ('Verified relaunch target: ' + $hostExe)",
            )
            script_path.write_text(script_text, encoding="utf-8-sig")

            ps_exe = os.path.join(
                os.environ.get("SystemRoot", r"C:\Windows"),
                "System32",
                "WindowsPowerShell",
                "v1.0",
                "powershell.exe",
            )
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) | getattr(
                subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200
            )
            proc = subprocess.run(
                [
                    ps_exe,
                    "-NoProfile",
                    "-NonInteractive",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-WindowStyle",
                    "Hidden",
                    "-File",
                    str(script_path),
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=flags,
                timeout=30,
                check=False,
            )
            self.assertEqual(proc.returncode, 0)
            self.assertEqual((app_dir / "微信归档.exe").read_bytes(), b"NEW-HOST-2.2.1")
            self.assertEqual((app_dir / "dist" / "index.html").read_text(encoding="utf-8"), "<html>new-2.2.1</html>")
            self.assertEqual((app_dir / "backend" / "MomentsBackendServer.exe").read_bytes(), b"NEW-BACKEND-2.2.1")
            self.assertFalse(hot_marker.exists())
            self.assertFalse(script_path.exists())
            self.assertFalse(config_path.exists())
            log_text = (data_dir / "upgrade.log").read_text(encoding="utf-8")
            self.assertIn("Replaced files successfully for v2.2.1", log_text)
            self.assertIn("Verified relaunch target:", log_text)

    def test_no_conflicting_create_no_window_and_detached_process_flags(self):
        """防止再次将 CREATE_NO_WINDOW 与 DETACHED_PROCESS 组合导致 PowerShell 5.1 静默不执行脚本。"""
        root = Path(__file__).resolve().parent.parent
        for rel in ("app/native-host/main.cpp", "backend/updater.py"):
            content = (root / rel).read_text(encoding="utf-8")
            self.assertNotIn("CREATE_NO_WINDOW | DETACHED_PROCESS", content, rel)
            self.assertNotIn('CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS"', content, rel)


if __name__ == "__main__":
    unittest.main()
