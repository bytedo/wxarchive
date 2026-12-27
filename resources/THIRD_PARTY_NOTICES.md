# 第三方组件与开源许可说明

本项目自有源代码与文档采用 **[MIT + NO CLAUDE License (MITNC-1.0)](../LICENSE)**。以下列出的第三方库、SDK 及独立命令行媒体解码器各自适用其原始许可证；本项目不改变任何上游组件的授权条款。

## 桌面宿主与前端依赖（`app/`）

| 组件 | 许可证 | 用途 |
| --- | --- | --- |
| Microsoft Edge WebView2 SDK (`Microsoft.Web.WebView2`) | Microsoft WebView2 SDK License | 原生 C++17 宿主调用官方 `WebView2Loader.dll` 与 `WebView2.h`；发布包附带完整 `WEBVIEW2-LICENSE.txt` |
| React 19 (`react` / `react-dom`) | MIT | 桌面工作台界面框架 |
| Tailwind CSS v4 (`tailwindcss` / `@tailwindcss/vite`) | MIT | 样式系统与主题变量 |
| Motion (`motion`) | MIT | 界面微交互与灯箱过渡动效 |
| Radix UI (`@radix-ui/*`) | MIT | 无障碍对话窗、弹出层与基础交互原语 |
| Zustand (`zustand`) | MIT | 轻量状态管理 |
| TanStack Virtual (`@tanstack/react-virtual`) | MIT | 长列表与聊天消息动态高度虚拟滚动 |
| Lucide React (`lucide-react`) | ISC | 矢量图标集 |
| Vite / TypeScript（仅构建期） | MIT / Apache-2.0 | 前端编译与打包工具，不随运行包分发 |

完整前端依赖版本锁定于 [`app/package-lock.json`](../app/package-lock.json)。

## Python 后台与打包工具

| 组件 | 版本 | 许可说明 |
| --- | --- | --- |
| Python | 3.14 | [Python Software Foundation License](https://docs.python.org/3/license.html)，内置标准库 `compression.zstd` 与 `sqlite3` |
| Pillow | 13.x | [MIT-CMU](https://python-pillow.org/) 及内嵌图像编解码库各自许可 |
| PyInstaller（仅打包期） | 6.x | GPL-2.0-or-later with bootloader exception；runtime hooks 为 Apache-2.0 |

## 独立媒体解码器（子进程调用，非链接集成）

以下组件均作为独立可执行文件由 Python 子进程按需通过标准输入/输出管道调用，不与主程序代码静态或动态链接：

| 组件 | 固定版本 | 许可与来源 |
| --- | --- | --- |
| **Skype SILK SDK** (`silk/silk_codec.exe`) | 1.0.9 | BSD 再分发条款，见 [`silk/SILK-LICENSE.txt`](silk/SILK-LICENSE.txt)（Copyright (c) 2006–2012 Skype Limited）。SDK C/H 源码与适配层 [`silk/silk_codec.c`](silk/silk_codec.c) 随仓库保留，重建脚本为 [`scripts/build_silk_decoder.py`](../scripts/build_silk_decoder.py)。原条款未授予专利许可。 |
| **FFmpeg 极简原生 HEVC 图像解码器** (`image/runtime/ffmpeg.exe`) | `n9.0.2-48-gd4070a14ce` | **LGPL-3.0-or-later**（禁用 GPL、nonfree 与网络模块，仅启用原生 `hevc` 解码、`png` 编码与 `pipe` 协议），辅以 Zlib 许可、MinGW-w64 运行库许可与 GCC Runtime Library Exception。完整 11 份许可证、构建脚本 [`image/build_decoder.py`](image/build_decoder.py)、固定上游源码 URL 与 SHA-256 清单见 [`resources/image/`](image/NOTICE.md)。 |

## 开源社区致谢与设计参考

- 聊天按需缓存索引、富消息分层解析与多格式导出架构参考了 [mofan6/Moect](https://github.com/mofan6/Moect)（GPL-3.0）的部分产品设计思路；本项目全部源码、界面与导出模板均为独立实现。
- 微信 4.x 本地媒体路径、容器结构与解密机制参考了开源社区公开技术资料（包括 `imldy/chatlog`、`LifeArchiveProject/WeChatDataAnalysis`、`sourcepro5/WeChatAgent` 与 `zhuobichen/weflow-cli` 的公开格式文档与源码研究）。
