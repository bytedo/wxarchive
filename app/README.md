# 桌面端工程说明 (`app/`)

本目录包含 **微信归档（wxarchive）** 的桌面前端界面（React 19 + TypeScript + Tailwind CSS v4）与 Windows 原生桌面宿主源码。

## 目录组成

- `src/`：桌面工作台 React 组件、Zustand 状态管理、并发 HTTP/SSE/二进制流客户端与主题样式。
- `native-host/`：默认 Windows x64 原生桌面宿主（C++17 Win32 + Microsoft Edge WebView2 SDK），负责窗口管理、高 DPI 适配、Windows 11 标题栏深浅色同步、原生目录选择器与后台进程生命周期托管。
- `src-tauri/`：可选 Tauri 2 Rust 桌面宿主工程（在具备 MSVC Build Tools 的环境下可通过 `scripts/build_release.py --tauri` 构建）。
- `scripts/`：前后端联调开发脚本（`dev-stack.mjs`、`launch-desktop.mjs`）。

## 开发命令

在 `app/` 目录下运行：

```powershell
# 安装锁定依赖
npm ci

# 启动前后端热更新开发栈（合成演示模式，不触碰真实微信）
npm run dev:demo

# 启动前后端热更新开发栈（连接本机微信模式）
npm run dev:real

# TypeScript 类型检查与 Vite 生产构建
npm run build
```

## 常用快捷键

| 快捷键 | 功能 |
| --- | --- |
| `Ctrl+K` | 打开全局命令面板 |
| `Ctrl+F` | 展开并聚焦当前相册/会话的搜索框 |
| `Alt+↑` / `Alt+↓` | 切换上一项 / 下一项相册或会话 |
| `Ctrl+1` / `Ctrl+2` / `Ctrl+3` | 切换朋友圈 / 聊天记录 / 概览视图 |
| `Ctrl+,` | 打开偏好设置 |
| 灯箱内 `←` / `→` / 滚轮 / 双击 / `Esc` | 切换图片、缩放原图与关闭灯箱 |

## 生产构建

完整便携版构建脚本位于 [`scripts/build_release.py`](../scripts/build_release.py)，构建与发布说明请参阅项目根目录 [README.md](../README.md#源码构建)。
