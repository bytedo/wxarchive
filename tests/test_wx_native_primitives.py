"""专项单元测试：验证纯 Python ISAAC-64、Windows CNG AES 与标准库 Zstd 适配层。"""
from __future__ import annotations

import concurrent.futures
import os
from pathlib import Path
import subprocess
import sys
import threading
import unittest

APP_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP_DIR))
sys.path.insert(0, str(APP_DIR / "backend"))

import asset_minify
import wx_crypto
import wx_isaac64
import wx_zstd


class WxIsaac64Tests(unittest.TestCase):
    """校验纯 Python WxIsaac64 密钥流、边界长度、异常拦截与官方 WASM 一致性。"""

    def test_golden_vector_self_check(self):
        self.assertTrue(wx_isaac64.self_check())

    def test_invalid_seeds_rejected(self):
        for bad in ("", "0", "-1", "abc", None, False, True, 0, -5, 1 << 64):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    wx_isaac64.parse_seed(bad)

    def test_decrypt_video_prefix_only_128k(self):
        seed = "1234567890123456789"
        total_len = wx_isaac64.VIDEO_CIPHER_PREFIX_BYTES + 4096
        plain = os.urandom(total_len)
        stream = wx_isaac64.generate_keystream(seed, wx_isaac64.VIDEO_CIPHER_PREFIX_BYTES)
        encrypted = wx_isaac64.xor_bytes(plain[:wx_isaac64.VIDEO_CIPHER_PREFIX_BYTES], stream) + plain[wx_isaac64.VIDEO_CIPHER_PREFIX_BYTES:]
        decoded = wx_isaac64.decrypt_media_bytes(encrypted, seed, is_video=True)
        self.assertEqual(decoded, plain)

    def test_decrypt_image_full_payload_across_block_boundaries(self):
        seed = "18446744073709551615"
        for length in (1, 7, 8, 9, 255, 2047, 2048, 2049, 4097, 65539):
            with self.subTest(length=length):
                plain = os.urandom(length)
                stream = wx_isaac64.generate_keystream(seed, length)
                encrypted = wx_isaac64.xor_bytes(plain, stream)
                self.assertEqual(wx_isaac64.decrypt_media_bytes(encrypted, seed, is_video=False), plain)

    def test_cancel_event_interrupts_keystream(self):
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(InterruptedError):
            wx_isaac64.generate_keystream("424242", 4096, cancel=cancel)

    def test_matches_official_node_wasm_when_present(self):
        node = APP_DIR / "resources" / "node.exe"
        wasm = APP_DIR / "resources" / "wechat_wasm"
        helper = APP_DIR / "isaac_stream.mjs"
        if not (node.is_file() and helper.is_file() and (wasm / "wasm_video_decode.wasm").is_file()):
            self.skipTest("工作区未携带旧版 Node/WASM 参考文件")
        for seed in ("1", "424242", "9876543210987654321", "18446744073709551615"):
            for count in (1, 16, 2048, 2055, 65536):
                proc = subprocess.run(
                    [str(node), str(helper), seed, str(count), str(wasm)],
                    capture_output=True,
                    timeout=20,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                self.assertEqual(proc.returncode, 0)
                self.assertEqual(wx_isaac64.generate_keystream(seed, count), proc.stdout)


class WxCryptoTests(unittest.TestCase):
    """校验 Windows CNG AES-ECB/CBC 与 PKCS#7 填充行为与标准加密库逐字节等价。"""

    def test_self_check(self):
        self.assertTrue(wx_crypto.self_check())

    def test_pkcs7_roundtrip_and_invalid_padding(self):
        for size in (0, 1, 15, 16, 17, 31, 32, 100):
            raw = os.urandom(size)
            padded = wx_crypto.pkcs7_pad(raw)
            self.assertEqual(len(padded) % 16, 0)
            self.assertEqual(wx_crypto.pkcs7_unpad(padded), raw)
        for bad in (b"", b"short", b"0" * 16, b"A" * 15 + b"\x11", b"A" * 14 + b"\x01\x02"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    wx_crypto.pkcs7_unpad(bad)

    def test_aes_ecb_and_cbc_roundtrip_and_optional_cross_check(self):
        # 1. 无外部依赖下验证 128/192/256 位 ECB/CBC 往返与 IV 不被污染
        for key_len in (16, 24, 32):
            key = os.urandom(key_len)
            iv = os.urandom(16)
            for payload_len in (16, 32, 4096, 65536):
                plain = os.urandom(payload_len)
                ct_ecb = wx_crypto.aes_ecb_encrypt(key, plain)
                self.assertNotEqual(ct_ecb, plain)
                self.assertEqual(wx_crypto.aes_ecb_decrypt(key, ct_ecb), plain)
                iv_copy = bytes(iv)
                ct_cbc = wx_crypto.aes_cbc_encrypt(key, iv, plain)
                self.assertNotEqual(ct_cbc, plain)
                self.assertEqual(wx_crypto.aes_cbc_decrypt(key, iv, ct_cbc), plain)
                self.assertEqual(iv, iv_copy)
        # 2. 若本地环境安装了可选 cryptography，则额外执行逐字节交叉一致性比对
        try:
            from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        except ImportError:
            return
        for key_len in (16, 24, 32):
            key = os.urandom(key_len)
            iv = os.urandom(16)
            plain = os.urandom(4096)
            ref_ecb = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
            expected_ecb = ref_ecb.update(plain) + ref_ecb.finalize()
            self.assertEqual(wx_crypto.aes_ecb_encrypt(key, plain), expected_ecb)
            ref_cbc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
            expected_cbc = ref_cbc.update(plain) + ref_cbc.finalize()
            self.assertEqual(wx_crypto.aes_cbc_encrypt(key, iv, plain), expected_cbc)

    def test_concurrent_cng_calls_thread_safe(self):
        def worker(idx: int) -> bool:
            key = bytes([(idx + i) & 0xFF for i in range(32)])
            iv = bytes([(idx * 3 + i) & 0xFF for i in range(16)])
            msg = f"thread-{idx}-".encode() * 7
            enc = wx_crypto.aes_cbc_encrypt_pkcs7(key, iv, msg)
            return wx_crypto.aes_cbc_decrypt_pkcs7(key, iv, enc) == msg

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(worker, range(64)))
        self.assertTrue(all(results))

    def test_invalid_arguments_raise_value_error(self):
        with self.assertRaises(ValueError):
            wx_crypto.aes_ecb_decrypt(b"short", b"0" * 16)
        with self.assertRaises(ValueError):
            wx_crypto.aes_ecb_decrypt(b"0" * 16, b"not-block-aligned")
        with self.assertRaises(ValueError):
            wx_crypto.aes_cbc_decrypt(b"0" * 16, b"short-iv", b"0" * 16)


class WxZstdTests(unittest.TestCase):
    """校验标准库 compression.zstd 适配层对普通帧、流式无长度头帧、截断帧与限额的兼容。"""

    def test_roundtrip_and_max_output_size(self):
        plain = ("微信归档测试文本-" * 500).encode("utf-8")
        compressed = wx_zstd.compress_zstd(plain)
        self.assertEqual(wx_zstd.decompress_zstd(compressed), plain)
        self.assertEqual(wx_zstd.decompress_zstd(compressed, max_output_size=len(plain)), plain)
        with self.assertRaises(wx_zstd.ZstdError):
            wx_zstd.decompress_zstd(compressed, max_output_size=len(plain) - 1)

    def test_streaming_frame_without_content_size_and_truncated_rejection(self):
        from compression import zstd as stdlib_zstd

        plain = b"streamed-without-content-size-" * 120
        compressor = stdlib_zstd.ZstdCompressor()
        compressed = compressor.compress(plain) + compressor.flush()
        self.assertEqual(wx_zstd.decompress_zstd(compressed), plain)
        with self.assertRaises(wx_zstd.ZstdError):
            wx_zstd.decompress_zstd(compressed[:-4])


class AssetMinifyTests(unittest.TestCase):
    """校验词法级 CSS / JS 压缩器不破坏 calc()、正则字面量、URL 字符串与模板字符串。"""

    def test_css_minify_preserves_calc_and_media_and_strings(self):
        raw = """
        /* 顶部注释 */
        @media (max-width: 680px) and (min-width: 320px) {
          .card { width: calc(100% - 24px); content: "/* keep */ a  b"; }
          .parent :focus-visible { outline: 2px solid #2B6CB0; }
        }
        """
        out = asset_minify.minify_css(raw)
        self.assertNotIn("顶部注释", out)
        self.assertIn("calc(100% - 24px)", out)
        self.assertIn("@media (max-width:680px) and (min-width:320px)", out)
        self.assertIn('"/* keep */ a  b"', out)
        self.assertIn(".parent :focus-visible{", out)

    def test_js_minify_preserves_urls_regex_and_template_literals(self):
        raw = r"""
        // 顶部说明
        const url = "https://example.com//a/*b*/";
        const re = /^https?:\/\/[^/\s]+/i; /* 行尾注释 */
        const msg = `hello ${a + /* inner */ b} // not comment`;
        const ratio = total / count;
        """
        out = asset_minify.minify_js(raw)
        self.assertNotIn("顶部说明", out)
        self.assertNotIn("行尾注释", out)
        self.assertIn('"https://example.com//a/*b*/"', out)
        self.assertIn(r"/^https?:\/\/[^/\s]+/i", out)
        self.assertIn("`hello ${a + b} // not comment`", out)
        self.assertIn("total / count", out)

    def test_large_chat_html_caps_noscript_while_keeping_full_chunks(self):
        import json
        import re
        import tempfile
        import chat_archive
        from tests import test_chat_archive as tca

        total = chat_archive.NOSCRIPT_MESSAGE_LIMIT + 120
        records = [
            (idx + 1, 1, idx + 1, "peer_a" if idx % 2 else "me", 1700000000 + idx * 60, f"合成长会话消息 #{idx}", 0)
            for idx in range(total)
        ]
        with tempfile.TemporaryDirectory(prefix="chat-noscript-cap-") as tmp:
            res = tca.export(tmp, [tca.source(records=records)], formats=("html",))
            page = Path(res["html_path"]).read_text(encoding="utf-8")
            noscript = re.search(r"<noscript>(.*?)</noscript>", page, re.S).group(1)
            self.assertEqual(noscript.count("<article "), chat_archive.NOSCRIPT_MESSAGE_LIMIT)
            self.assertIn(f"当前会话共 {total} 条消息", noscript)
            self.assertIn(f"合成长会话消息 #{total - 1}", noscript)
            self.assertNotIn("合成长会话消息 #0</div>", noscript)
            meta = json.loads(re.search(r'<script type="application/json" id="archive-metadata">(.*?)</script>', page).group(1))
            self.assertEqual(meta["message_count"], total)
            chunks = [json.loads(m) for m in re.findall(r'<script type="application/json" class="message-chunk">(.*?)</script>', page)]
            self.assertEqual(sum(len(c) for c in chunks), total)


if __name__ == "__main__":
    unittest.main(verbosity=2)
