"""统一 Zstandard 解压适配层。

在 Python 3.14+ 环境中优先直接使用标准库 ``compression.zstd``（内置 ``_zstd.pyd``），
彻底消除打包时同时携带标准库 ``_zstd.pyd`` 与第三方 ``zstandard``（CFFI + C 后端）的
重复体积；在较低版本 Python 中自动平滑回退到第三方 ``zstandard``。
"""
from __future__ import annotations

try:
    from compression import zstd as _stdlib_zstd
except ImportError:  # pragma: no cover - Python < 3.14 回退路径
    _stdlib_zstd = None

if _stdlib_zstd is None:  # pragma: no cover
    import zstandard as _legacy_zstd
    ZstdError = _legacy_zstd.ZstdError
else:
    _legacy_zstd = None
    ZstdError = _stdlib_zstd.ZstdError


def decompress_zstd(blob: bytes, *, max_output_size: int | None = None) -> bytes:
    """安全解压单帧或多帧 Zstandard 压缩载荷（兼容无内容长度头的流式帧）。

    参数：
        blob: 待解压的压缩字节串。
        max_output_size: 可选最大解压字节上限，防止异常压缩炸弹耗尽内存。

    返回：
        解压后的完整原始字节串。

    异常：
        ZstdError: 当输入损坏、帧不完整或超出 ``max_output_size`` 限制时抛出。
    """
    raw = bytes(blob) if not isinstance(blob, bytes) else blob
    if _stdlib_zstd is not None:
        decompressor = _stdlib_zstd.ZstdDecompressor()
        if max_output_size is not None:
            # 多请求 1 字节用于准确区分“正好到达上限”与“超出上限”
            result = decompressor.decompress(raw, max_length=max_output_size + 1)
            if len(result) > max_output_size or not decompressor.eof:
                raise ZstdError("zstd payload exceeds max_output_size or is incomplete")
            return result
        result = decompressor.decompress(raw)
        if not decompressor.eof:
            raise ZstdError("incomplete compressed message")
        return result

    decompressor = _legacy_zstd.ZstdDecompressor()
    if max_output_size is not None:
        return decompressor.decompress(raw, max_output_size=max_output_size)
    try:
        return decompressor.decompress(raw)
    except _legacy_zstd.ZstdError:
        stream = decompressor.decompressobj()
        result = stream.decompress(raw)
        if not stream.eof:
            raise _legacy_zstd.ZstdError("incomplete compressed message")
        return result


def compress_zstd(data: bytes) -> bytes:
    """使用当前可用后端压缩数据（供单元测试与自检构造合成数据）。"""
    raw = bytes(data) if not isinstance(data, bytes) else data
    if _stdlib_zstd is not None:
        return _stdlib_zstd.compress(raw)
    return _legacy_zstd.ZstdCompressor().compress(raw)
