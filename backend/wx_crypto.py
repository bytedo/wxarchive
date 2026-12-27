"""轻量级原生 AES-ECB / AES-CBC 与 PKCS#7 填充模块。

在 Windows 平台直接调用操作系统内置的 CNG 硬件加速库 ``bcrypt.dll``（零第三方体积，
完全替代约 9.7 MB 的 ``cryptography/_rust.pyd`` 与 ``cffi`` 依赖）；在非 Windows 平台
自动回退至 ``cryptography`` 以保持跨平台开发和测试兼容。

安全与行为契约：
- 仅支持标准 128/192/256 位 AES 密钥（16/24/32 字节）；
- 输入密文/明文必须为 16 字节块长的整数倍（加解填充由调用方显式控制）；
- 绝不在内存中持久化敏感密钥，每次加解密结束后立即销毁 CNG 临时密钥句柄；
- 对非法参数、非法填充一律抛出 ``ValueError``，与 ``cryptography`` 行为保持一致。
"""
from __future__ import annotations

import ctypes as ct
from ctypes import wintypes as wt
import os
import threading

_VALID_KEY_SIZES = (16, 24, 32)
_AES_BLOCK_SIZE = 16


def pkcs7_pad(data: bytes, block_size: int = _AES_BLOCK_SIZE) -> bytes:
    """对明文字节执行标准 PKCS#7 填充。

    参数：
        data: 待填充的明文字节。
        block_size: 分组长度（字节），默认为 16（128 位）。

    返回：
        填充后的字节串，长度必为 ``block_size`` 的正整数倍。
    """
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise TypeError("data must be bytes-like")
    raw = bytes(data)
    pad_len = block_size - (len(raw) % block_size)
    return raw + bytes([pad_len]) * pad_len


def pkcs7_unpad(data: bytes, block_size: int = _AES_BLOCK_SIZE) -> bytes:
    """校验并移除标准 PKCS#7 填充。

    参数：
        data: 解密后的带填充明文字节。
        block_size: 分组长度（字节），默认为 16（128 位）。

    返回：
        去除合法填充后的明文字节。

    异常：
        ValueError: 当长度非块长整数倍、数据为空或填充字节不合法时抛出。
    """
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise TypeError("data must be bytes-like")
    raw = bytes(data)
    if not raw or len(raw) % block_size != 0:
        raise ValueError("Invalid padding bytes.")
    pad_len = raw[-1]
    if pad_len < 1 or pad_len > block_size:
        raise ValueError("Invalid padding bytes.")
    expected = bytes([pad_len]) * pad_len
    # 逐字节比对所有填充字节，防止截断密文被误认为有效
    diff = 0
    for left, right in zip(raw[-pad_len:], expected):
        diff |= left ^ right
    if diff != 0:
        raise ValueError("Invalid padding bytes.")
    return raw[:-pad_len]


def _validate_aes_args(key: bytes, data: bytes, iv: bytes | None = None) -> tuple[bytes, bytes, bytes | None]:
    """统一校验 AES 密钥、分组数据与 IV 参数。"""
    if not isinstance(key, (bytes, bytearray, memoryview)):
        raise TypeError("key must be bytes-like")
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise TypeError("data must be bytes-like")
    key_b = bytes(key)
    data_b = bytes(data)
    if len(key_b) not in _VALID_KEY_SIZES:
        raise ValueError(f"Invalid AES key length: {len(key_b)}")
    if len(data_b) % _AES_BLOCK_SIZE != 0:
        raise ValueError("AES input length must be a multiple of 16 bytes")
    iv_b = None
    if iv is not None:
        if not isinstance(iv, (bytes, bytearray, memoryview)):
            raise TypeError("iv must be bytes-like")
        iv_b = bytes(iv)
        if len(iv_b) != _AES_BLOCK_SIZE:
            raise ValueError(f"Invalid AES IV length: {len(iv_b)}")
    return key_b, data_b, iv_b


class _WindowsCngAes:
    """Windows CNG (bcrypt.dll) 原生 AES 引擎封装（线程安全，按模式缓存算法提供者句柄）。"""

    _BCRYPT_OBJECT_LENGTH = "ObjectLength"
    _BCRYPT_CHAINING_MODE = "ChainingMode"
    _MODE_NAMES = {
        "ECB": "ChainingModeECB",
        "CBC": "ChainingModeCBC",
    }

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._dll = None
        self._alg_handles: dict[str, tuple[ct.c_void_p, int]] = {}
        # 模块加载阶段预初始化 bcrypt.dll 与 ECB/CBC 算法句柄，既零首次调用延迟，
        # 也避免测试在运行期 mock ctypes.WinDLL 拦截进程 API 时影响纯本地 AES 计算
        self._get_alg("ECB")
        self._get_alg("CBC")

    def _load_dll(self):
        if self._dll is not None:
            return self._dll
        dll = ct.WinDLL("bcrypt.dll")
        dll.BCryptOpenAlgorithmProvider.argtypes = [
            ct.POINTER(ct.c_void_p), wt.LPCWSTR, wt.LPCWSTR, wt.ULONG,
        ]
        dll.BCryptOpenAlgorithmProvider.restype = ct.c_long

        dll.BCryptSetProperty.argtypes = [
            ct.c_void_p, wt.LPCWSTR, ct.c_void_p, wt.ULONG, wt.ULONG,
        ]
        dll.BCryptSetProperty.restype = ct.c_long

        dll.BCryptGetProperty.argtypes = [
            ct.c_void_p, wt.LPCWSTR, ct.c_void_p, wt.ULONG, ct.POINTER(wt.ULONG), wt.ULONG,
        ]
        dll.BCryptGetProperty.restype = ct.c_long

        dll.BCryptGenerateSymmetricKey.argtypes = [
            ct.c_void_p, ct.POINTER(ct.c_void_p), ct.c_void_p, wt.ULONG,
            ct.c_char_p, wt.ULONG, wt.ULONG,
        ]
        dll.BCryptGenerateSymmetricKey.restype = ct.c_long

        dll.BCryptEncrypt.argtypes = [
            ct.c_void_p, ct.c_char_p, wt.ULONG, ct.c_void_p,
            ct.c_char_p, wt.ULONG, ct.c_char_p, wt.ULONG,
            ct.POINTER(wt.ULONG), wt.ULONG,
        ]
        dll.BCryptEncrypt.restype = ct.c_long

        dll.BCryptDecrypt.argtypes = [
            ct.c_void_p, ct.c_char_p, wt.ULONG, ct.c_void_p,
            ct.c_char_p, wt.ULONG, ct.c_char_p, wt.ULONG,
            ct.POINTER(wt.ULONG), wt.ULONG,
        ]
        dll.BCryptDecrypt.restype = ct.c_long

        dll.BCryptDestroyKey.argtypes = [ct.c_void_p]
        dll.BCryptDestroyKey.restype = ct.c_long

        dll.BCryptCloseAlgorithmProvider.argtypes = [ct.c_void_p, wt.ULONG]
        dll.BCryptCloseAlgorithmProvider.restype = ct.c_long

        self._dll = dll
        return dll

    def _get_alg(self, mode: str) -> tuple[ct.c_void_p, int]:
        cached = self._alg_handles.get(mode)
        if cached is not None:
            return cached
        with self._lock:
            cached = self._alg_handles.get(mode)
            if cached is not None:
                return cached
            dll = self._load_dll()
            alg = ct.c_void_p()
            status = dll.BCryptOpenAlgorithmProvider(ct.byref(alg), "AES", None, 0)
            if status != 0:
                raise RuntimeError(f"BCryptOpenAlgorithmProvider 失败: 0x{status & 0xFFFFFFFF:08X}")
            try:
                mode_utf16 = (self._MODE_NAMES[mode] + "\x00").encode("utf-16-le")
                status = dll.BCryptSetProperty(
                    alg, self._BCRYPT_CHAINING_MODE, mode_utf16, len(mode_utf16), 0,
                )
                if status != 0:
                    raise RuntimeError(f"BCryptSetProperty({mode}) 失败: 0x{status & 0xFFFFFFFF:08X}")

                obj_len = wt.ULONG(0)
                res_len = wt.ULONG(0)
                status = dll.BCryptGetProperty(
                    alg, self._BCRYPT_OBJECT_LENGTH, ct.byref(obj_len), ct.sizeof(obj_len), ct.byref(res_len), 0,
                )
                if status != 0 or obj_len.value == 0:
                    raise RuntimeError(f"BCryptGetProperty(ObjectLength) 失败: 0x{status & 0xFFFFFFFF:08X}")
            except BaseException:
                dll.BCryptCloseAlgorithmProvider(alg, 0)
                raise
            pair = (alg, int(obj_len.value))
            self._alg_handles[mode] = pair
            return pair

    def transform(self, mode: str, encrypt: bool, key: bytes, data: bytes, iv: bytes | None = None) -> bytes:
        """执行单次完整 AES-ECB 或 AES-CBC 加解密（无自动填充）。"""
        if not data:
            return b""
        alg, obj_len = self._get_alg(mode)
        dll = self._dll
        key_obj = ct.create_string_buffer(obj_len)
        key_handle = ct.c_void_p()
        status = dll.BCryptGenerateSymmetricKey(
            alg, ct.byref(key_handle), key_obj, obj_len, key, len(key), 0,
        )
        if status != 0:
            raise ValueError(f"BCryptGenerateSymmetricKey 失败: 0x{status & 0xFFFFFFFF:08X}")
        try:
            # CNG 会原地更新 IV 缓冲区，因此每次必须拷贝独立可变缓冲
            iv_buf = ct.create_string_buffer(iv, _AES_BLOCK_SIZE) if iv is not None else None
            iv_len = _AES_BLOCK_SIZE if iv is not None else 0
            out_buf = ct.create_string_buffer(len(data))
            out_len = wt.ULONG(0)
            fn = dll.BCryptEncrypt if encrypt else dll.BCryptDecrypt
            status = fn(
                key_handle, data, len(data), None,
                iv_buf, iv_len, out_buf, len(data), ct.byref(out_len), 0,
            )
            if status != 0 or out_len.value != len(data):
                raise ValueError(f"BCrypt{'Encrypt' if encrypt else 'Decrypt'} 失败: 0x{status & 0xFFFFFFFF:08X}")
            return out_buf.raw[:out_len.value]
        finally:
            dll.BCryptDestroyKey(key_handle)


_CNG_ENGINE = _WindowsCngAes() if os.name == "nt" else None


def _fallback_transform(mode: str, encrypt: bool, key: bytes, data: bytes, iv: bytes | None = None) -> bytes:
    """非 Windows 环境下回退至 cryptography 实现。"""
    if not data:
        return b""
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    cipher_mode = modes.ECB() if mode == "ECB" else modes.CBC(iv)
    cipher = Cipher(algorithms.AES(key), cipher_mode)
    worker = cipher.encryptor() if encrypt else cipher.decryptor()
    return worker.update(data) + worker.finalize()


def _transform(mode: str, encrypt: bool, key: bytes, data: bytes, iv: bytes | None = None) -> bytes:
    key_b, data_b, iv_b = _validate_aes_args(key, data, iv)
    if not data_b:
        return b""
    if _CNG_ENGINE is not None:
        return _CNG_ENGINE.transform(mode, encrypt, key_b, data_b, iv_b)
    return _fallback_transform(mode, encrypt, key_b, data_b, iv_b)


def aes_ecb_decrypt(key: bytes, data: bytes) -> bytes:
    """执行无填充 AES-ECB 解密（长度须为 16 字节整数倍）。"""
    return _transform("ECB", False, key, data, None)


def aes_ecb_encrypt(key: bytes, data: bytes) -> bytes:
    """执行无填充 AES-ECB 加密（长度须为 16 字节整数倍）。"""
    return _transform("ECB", True, key, data, None)


def aes_cbc_decrypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    """执行无填充 AES-CBC 解密（长度须为 16 字节整数倍，IV 为 16 字节）。"""
    return _transform("CBC", False, key, data, iv)


def aes_cbc_encrypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    """执行无填充 AES-CBC 加密（长度须为 16 字节整数倍，IV 为 16 字节）。"""
    return _transform("CBC", True, key, data, iv)


def aes_ecb_decrypt_pkcs7(key: bytes, data: bytes) -> bytes:
    """执行 AES-ECB 解密并严格去除 PKCS#7 填充。"""
    return pkcs7_unpad(aes_ecb_decrypt(key, data))


def aes_ecb_encrypt_pkcs7(key: bytes, data: bytes) -> bytes:
    """对明文执行 PKCS#7 填充后进行 AES-ECB 加密。"""
    return aes_ecb_encrypt(key, pkcs7_pad(data))


def aes_cbc_decrypt_pkcs7(key: bytes, iv: bytes, data: bytes) -> bytes:
    """执行 AES-CBC 解密并严格去除 PKCS#7 填充。"""
    return pkcs7_unpad(aes_cbc_decrypt(key, iv, data))


def aes_cbc_encrypt_pkcs7(key: bytes, iv: bytes, data: bytes) -> bytes:
    """对明文执行 PKCS#7 填充后进行 AES-CBC 加密。"""
    return aes_cbc_encrypt(key, iv, pkcs7_pad(data))


def self_check() -> bool:
    """使用 NIST FIPS 197 标准测试向量校验 AES-ECB/CBC 与 PKCS#7 正确性。"""
    # NIST FIPS 197 Appendix B AES-128 ECB 标准测试向量
    key128 = bytes.fromhex("2b7e151628aed2a6abf7158809cf4f3c")
    pt128 = bytes.fromhex("3243f6a8885a308d313198a2e0370734")
    ct128 = bytes.fromhex("3925841d02dc09fbdc118597196a0b32")
    if aes_ecb_encrypt(key128, pt128) != ct128 or aes_ecb_decrypt(key128, ct128) != pt128:
        return False
    # AES-256 CBC + PKCS#7 往返校验
    key256 = bytes(range(32))
    iv = bytes(range(16, 32))
    sample = b"wechat-archive-aes-cng-check-256" + b"!"
    enc = aes_cbc_encrypt_pkcs7(key256, iv, sample)
    return aes_cbc_decrypt_pkcs7(key256, iv, enc) == sample
