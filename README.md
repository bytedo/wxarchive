<div align="center">

<img src="assets/brand/app-mark.svg" alt="微信归档 Logo" width="76" height="76" />

# 微信归档 (wxarchive)

**面向 Windows 桌面端微信的本地数据归档与离线阅读工具**

支持本机 **朋友圈** 与 **聊天记录** 的高速浏览、全文检索、无损原图查看及独立离线多格式导出

[![Release](https://img.shields.io/github/v/release/bytedo/wxarchive?style=flat-square&color=1f6feb)](https://github.com/bytedo/wxarchive/releases)
[![CI](https://img.shields.io/github/actions/workflow/status/bytedo/wxarchive/ci.yml?branch=main&style=flat-square&label=CI)](https://github.com/bytedo/wxarchive/actions/workflows/ci.yml)
[![Platform](https://img.shields.io/badge/platform-Windows%2010%2F11%20x64-0078d4?style=flat-square)](#安装与运行)
[![Stack](https://img.shields.io/badge/stack-WebView2%20%2B%20React%2019%20%2B%20Python%203.14-2ea44f?style=flat-square)](#技术架构)
[![License](https://img.shields.io/badge/license-MITNC--1.0-f59e0b?style=flat-square)](LICENSE)

[功能概览](#功能概览) · [安装与运行](#安装与运行) · [技术架构](#技术架构) · [源码构建](#源码构建) · [持续集成与发布](#持续集成与发布) · [安全与隐私](#安全与隐私)

</div>

---

<p align="center">
  <img src="assets/preview/desktop-preview.png" alt="微信归档桌面工作台预览" width="920" />
</p>

## 简介

**微信归档** 是一款运行于 Windows 10 / 11 (x64) 的本机桌面工具，用于将当前电脑上已缓存的微信 **朋友圈** 与 **聊天记录** 整理为结构清晰、可长期保存且完全离线可用的阅读网页与标准数据文件。

程序所有数据库解析、密钥认证、媒体解码与文件导出均在本地完成，不依赖外部服务器，不上传用户个人数据。

---

## 功能概览

### 朋友圈归档与浏览
- **双视图阅读**：支持时间线与照片墙两种浏览模式，支持按关键词高亮检索正文及按有记录月份快速跳转。
- **按需缩略图与渐进式无损原图**：图片进入视口后自动按需加载缩略图（可在设置中关闭自动联网拉取）；点击任意图片进入全屏灯箱时，优先呈现缩略图并在后台无缝切换为无损原图（依次检索本机归档原图、微信本地缓存与腾讯官方 CDN），支持最高 `400%` 缩放与拖拽浏览。
- **独立离线归档**：支持导出单个好友或批量好友的独立离线 HTML 阅读页与 Markdown 文档，完整保留正文、点赞、评论与已恢复媒体。

### 聊天记录归档与浏览
- **流畅长会话阅读**：采用动态高度虚拟滚动与按需缓存索引，支持单聊/群聊筛选、按活跃时间/消息量/名称排序。
- **多维检索与上下文溯源**：内置按有记录日期定位的交互日历、关键词搜索、引用回复一键定位原消息与返回阅读栈、合并转发多层查看。
- **本机媒体恢复与查看**：支持无损原图与多帧动态 GIF 灯箱浏览；支持 SILK 语音转 WAV、微信专用 WXGF 图片离线解码，以及本机视频与附件的安全恢复与系统打开。
- **六种导出格式**：单任务支持自由组合导出 `HTML`、`JSON`、`JSONL`、`TXT`、`CSV`、`Markdown`，共享同一冻结消息流与恢复资源目录。

### 独立离线阅读产物
- **模块解耦**：朋友圈与聊天记录各自导出为独立自包含目录，无需安装任何软件，双击 `index.html` 即可在浏览器离线阅读或打印为 PDF。
- **严格离线安全**：聊天离线网页启用严格离线 CSP（零外部网络请求、不内嵌原始账号标识或原始协议 XML），内置浅色/深色双主题切换与超大会话 `<noscript>` 限流保护。

---

## 技术特性

| 模块 | 实现方式 | 说明 |
| --- | --- | --- |
| 桌面宿主 | C++17 Win32 + Microsoft WebView2 SDK（`app/native-host/`） | 复用系统 Edge WebView2 运行时，支持 Per-Monitor V2 高 DPI、Windows 11 深浅标题栏同步与原生目录选择器，宿主程序约 365 KB |
| 桌面界面 | React 19 + TypeScript + Tailwind CSS v4 + Motion + Radix UI + Zustand + TanStack Virtual | 现代三栏工作台、深浅主题无缝切换、键盘命令面板与流畅虚拟滚动 |
| 本地后台服务 | Python 3.14 多线程 HTTP JSON RPC + SSE + 二进制图像流（[`backend/desktop_server.py`](backend/desktop_server.py)） | 支持并发请求、任务进度实时推送、`ETag / 304` 协商缓存与有界内存 LRU 缓存 |
| 底层原生原语 | [`wx_isaac64.py`](backend/wx_isaac64.py) / [`wx_crypto.py`](backend/wx_crypto.py) / [`wx_zstd.py`](backend/wx_zstd.py) / [`asset_minify.py`](backend/asset_minify.py) | 基于 Python 标准库与 Windows CNG (`bcrypt.dll`) 硬件加密接口实现，保持极简运行时体积（免安装目录约 32.2 MB，分发压缩包约 14.9 MB） |
| 独立媒体解码器 | Skype SILK SDK (`silk_codec.exe`) / 极简 LGPL FFmpeg (`ffmpeg.exe`) | 以独立受限子进程按需调用，不与主程序链接，附完整构建配方、固定 SHA-256 与许可文本 |

---

## 安装与运行

### 使用预编译便携包（推荐）

1. 前往 [Releases](https://github.com/bytedo/wxarchive/releases) 页面下载最新版 `wxarchive_vX.Y.Z_Windows_x64.zip`，并可对照 `SHA256SUMS.json` 校验文件完整性。
2. 完整解压压缩包，保留 `微信归档/` 目录内的全部文件（含 `微信归档.exe`、`WebView2Loader.dll`、`dist/`、`backend/`）。
3. 保持 Windows 桌面端微信处于正常登录运行状态，双击 `微信归档.exe` 即可开始使用。

**系统要求**：Windows 10 / 11 (x64)，需具备 Microsoft Edge WebView2 运行时（Windows 11 默认内置）。

**演示模式**：如需在不连接真实微信的情况下体验界面与功能，可在终端运行：

```powershell
.\微信归档.exe --demo
```

---

## 源码构建

### 环境要求

- Windows 10 / 11 (x64)
- Python 3.14+
- Node.js 22+
- MinGW-w64（`gcc` / `g++` / `windres`，用于编译原生 WebView2 宿主及媒体解码器）
- Git Bash（仅本地从源码编译 FFmpeg 解码器时需要）

### 本地开发（合成演示模式）

```powershell
# 1. 创建 Python 虚拟环境并安装依赖
python -m venv .venv
& .venv\Scripts\python.exe -m pip install -r requirements.txt

# 2. 安装前端依赖并启动前后端演示开发栈
Push-Location app
try {
    npm ci
    npm run dev:demo
} finally {
    Pop-Location
}
```

### 运行自动化测试

全部默认测试均基于合成数据执行，不访问本机真实微信进程或用户文件。

```powershell
# 全量 Python 单元测试
& .venv\Scripts\python.exe -B -m unittest discover -s tests -q

# 前端类型检查与生产构建
Push-Location app
try {
    npm run build
} finally {
    Pop-Location
}
```

### 构建发布便携包

```powershell
# 1. 校验或从固定 SHA-256 上游源码自动编译独立媒体解码器
& .venv\Scripts\python.exe scripts/setup_resources.py --build-missing --sync-manifest

# 2. 完整编译前端、后端与原生宿主，执行四视图冻结态自检并生成分发 ZIP
& .venv\Scripts\python.exe scripts/build_release.py --release --replace
```

构建产物输出至 `outputs/微信归档_v<版本号>/`，包含免安装应用目录、Windows x64 便携 ZIP、`SHA256SUMS.json` 与 `RELEASE_NOTES.md`。

---

## 持续集成与发布

仓库已配置完整的 GitHub Actions 自动化流程：

- **CI 检查（[`.github/workflows/ci.yml`](.github/workflows/ci.yml)）**：在每次 Push 与 Pull Request 时于 `windows-latest` 自动执行静态语法检查、990+ 项合成数据单元测试、前端类型检查与构建，以及 C++17 原生 WebView2 宿主编译检查。
- **版本发布（[`.github/workflows/release.yml`](.github/workflows/release.yml)）**：推送语义化版本标签（如 `v2.0.0`）或在 Actions 页面手动触发后，自动校验版本号一致性、编译并缓存独立媒体解码器、运行全量测试与四视图自检，并自动创建 GitHub Release 上传便携压缩包与 SHA-256 校验清单。

---

## 技术架构

```text
├── app/                       # 桌面端工程（React 19 前端 + 原生宿主）
│   ├── src/                   # React 19 + TypeScript + Tailwind v4 工作台
│   ├── native-host/           # C++17 Win32 + Microsoft WebView2 原生宿主
│   ├── src-tauri/             # 可选 Tauri 2 Rust 宿主工程
│   └── scripts/               # 前端开发联动与本地启动脚本
├── backend/                   # Python 并发后台与离线归档引擎
│   ├── desktop_server.py      # 多线程 HTTP RPC + SSE + 二进制图像流服务
│   ├── desktop_backend.py     # 账号绑定、任务调度、取消协调与配置持久化
│   ├── desktop_moments.py     # 朋友圈快照索引、月份导航与媒体缓存队列
│   ├── desktop_chat.py        # 聊天按需缓存、分页搜索、定位与导出编排
│   ├── sns_snapshot.py        # 只读进程内存密钥认证与 WAL 一致快照
│   ├── wx_isaac64.py          # 纯 Python 微信 ISAAC-64 媒体解码器
│   ├── wx_crypto.py           # Windows CNG (bcrypt.dll) AES 硬件加速封装
│   ├── wx_zstd.py             # Python 3.14 标准库 Zstd 解压封装
│   ├── asset_minify.py        # 离线 HTML 内联 CSS/JS 词法压缩器
│   ├── build_moments_archive.py  # 朋友圈独立离线归档生成器
│   ├── chat_archive.py        # 聊天记录独立离线网页与六格式导出器
│   └── web/                   # 离线归档网页样式与交互模板资源
├── assets/                    # 应用图标 (app.ico)、品牌矢量与预览图
├── resources/                 # 独立媒体解码器构建配方、校验清单与第三方许可
├── scripts/                   # 正式发布构建 (build_release.py) 与工具脚本
├── tests/                     # 合成数据单元测试与安全边界回归套件
└── .github/                   # GitHub Actions CI/Release 与社区模板
```

### 相关文档

- [更新日志](CHANGELOG.md)
- [贡献指南](CONTRIBUTING.md)
- [安全策略](SECURITY.md)
- [第三方组件与许可说明](resources/THIRD_PARTY_NOTICES.md)

---

## 安全与隐私

- **纯本机处理**：所有数据库解密、索引构建、图片还原与归档导出均在本机执行，不向任何外部服务采集或上报个人数据。
- **严格回环鉴权**：后台服务仅监听 `127.0.0.1` 随机空闲端口，使用一次性 `boot_code` 交换 `HttpOnly; SameSite=Strict` 同源会话 Cookie，并在写入型接口校验同源 Origin 与 `Sec-Fetch-Site` 防御 CSRF。
- **密钥仅驻留内存**：数据库与媒体解密密钥仅保存在当前连接的进程内存中，断开连接或进程退出后立即销毁；宿主通过 Win32 Job Object 绑定后台生命周期，避免孤儿进程残留。
- **受限媒体访问**：朋友圈云端媒体拉取严格限制于腾讯官方 CDN HTTPS 白名单与重定向/字节上限；聊天媒体仅从本机缓存恢复，不联网下载。

完整安全策略与漏洞报告渠道请参阅 [SECURITY.md](SECURITY.md)。

---

## 免责声明与许可证

- 本项目仅面向个人合法备份与离线查阅**本人本机已缓存的微信数据**，与腾讯及微信官方无任何隶属或合作关系。请严格遵守所在司法辖区法律法规及平台条款，禁止将本工具用于任何未经授权的第三方数据访问。
- 本项目自有源代码与文档依据 **[MIT + NO CLAUDE License (MITNC-1.0)](LICENSE)** 发布。
- 本项目所使用的第三方库、SDK 及独立命令行解码器各自遵循其原始许可证，详情请参阅 [`resources/THIRD_PARTY_NOTICES.md`](resources/THIRD_PARTY_NOTICES.md)。
