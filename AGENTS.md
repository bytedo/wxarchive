# 微信归档 · 开发者与 Agent 协作规范

## 项目结构

- 桌面前端位于 `app/`，采用 **React 19 + TypeScript + Tailwind CSS v4 + Motion + Radix UI + Zustand + TanStack Virtual**。
- 原生 Windows 桌面宿主位于 `app/native-host/`（C++17 + 官方 Microsoft WebView2 SDK，使用 MinGW `g++` + `windres` 编译）；`app/src-tauri/` 提供可选 Tauri 2 Rust 宿主工程。
- 本地并发后台位于 `backend/`，入口为 `backend/desktop_server.py`（多线程 HTTP JSON RPC + SSE + 二进制图像流），编排 `desktop_backend.py`、`desktop_moments.py`、`desktop_chat.py` 等核心业务模块，离线网页模板位于 `backend/web/`。
- 核心底层能力采用标准库与 Windows 系统原生原语实现：`wx_isaac64.py`（纯 Python ISAAC-64）、`wx_crypto.py`（Windows CNG `bcrypt.dll` AES）、`wx_zstd.py`（Python 3.14 标准库 `compression.zstd`）、`asset_minify.py`（离线 HTML 词法压缩）。新增重型第三方依赖前需充分评估体积与许可证兼容性。

## 导出产物与隐私约束

- 朋友圈与聊天记录离线归档保持独立自包含，不生成聚合首页或跨模块导航。
- 聊天离线 HTML 必须保持严格离线 CSP（零外部网络请求，不泄露 `source_username` 或原始 XML）。
- 所有自动化测试与自检严格使用合成数据（`--demo`），未经明确授权不得扫描本机真实微信进程或读取真实用户数据。

## 验证规范

- 前端改动后须在 `app/` 运行 `npm run build`（含 `tsc --noEmit` 类型检查）。
- 后端与导出改动后须运行 `python -B -m unittest discover -s tests -q`。
- 发布构建使用 `python scripts/build_release.py --release --replace`，自动执行资源哈希校验与 `--demo --self-test` 四视图截图验收。
