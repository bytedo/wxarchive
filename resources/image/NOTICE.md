# 图片解码器第三方声明

本目录的 `runtime/ffmpeg.exe` 来源于 [FFmpeg](https://ffmpeg.org/)，版权归 FFmpeg 开发者及各源码文件声明的作者所有。源代码固定为提交 `d4070a14cecc7e29eb278f9b6036c2284255f70d`；程序按 GNU Lesser General Public License version 3 或更高版本分发。

程序静态包含用于 PNG 压缩的 Zlib 1.3.1。Zlib Copyright (C) 1995–2022 Jean-loup Gailly and Mark Adler，使用 Zlib 许可。

编译器使用 GCC 15.2.0。编译进程序的 GCC runtime 材料适用 GCC Runtime Library Exception，基础许可文本与例外全文一并提供。MinGW-w64 的 runtime 代码保留相应版权和许可通知；专门用于静态运行库再分发的完整通知位于 `licenses/MinGW-w64-RUNTIME-COPYING.txt`，包括 ZPL、BSD、gdtoa 等材料的版权、许可及免责条款。另外提供 MinGW-w64 顶层和完整 COPYING 文本及 AUTHORS，均来自公开 v11.0.1 源码包。

`sources/` 中还附 GNU make 4.4.1 完整源码，用于独立重建构建工具。它使用 GPL-3.0-or-later，属于构建材料，未作为应用运行程序分发。

本目录提供 `build_decoder.py` 构建配方、全部许可文本以及完整 FFmpeg、Zlib 与 GNU make 上游源码的固定下载地址与 SHA-256 校验清单（详见 `source.json` 与 `BUILDING.md`），可在任意标准 Windows MinGW 环境中独立复现。

所有组件均按各许可文本的免责条款提供；FFmpeg 和 Zlib 不提供适销性或特定用途适用性的保证。保留现有许可、版权和说明后，可按相应条款使用、修改和再分发。修改后的解码器仍可作为独立程序被应用调用；应用还会校验发布资源的哈希，开发时需要为修改后的资源更新清单并重建。

LGPL v3 和 GCC exception 所依附的 GPL v3 基础文本位于 `licenses/`。这些基础文本的附带不表示此 FFmpeg 构建启用了 GPL 编解码器。运行程序没有链接 PyAV、x264、x265、BtbN 的预编译二进制或其他外部音视频 codec vendor。
