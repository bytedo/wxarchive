# 更新日志 (Changelog)

本项目遵循语义化版本规范（Semantic Versioning）。

## 2.0.0 (2026-12-27)

首个公开发布版本。

### 桌面端与原生宿主
- **原生 Windows x64 桌面宿主**：基于 C++17 与官方 Microsoft WebView2 SDK 构建，支持 Per-Monitor V2 高 DPI 适配、Windows 11 沉浸式深浅标题栏联动、原生目录选择对话窗及 Win32 Job Object 进程生命周期托管。
- **现代三栏工作台**：基于 React 19、TypeScript、Tailwind CSS v4、Motion、Radix UI、Zustand 与 TanStack Virtual 实现，支持全局命令面板（`Ctrl+K`）、深浅双主题即时切换与系统无障碍动效偏好。
- **高并发本地服务**：基于 Python 3.14 多线程 HTTP 服务提供并发 JSON RPC、SSE 实时任务进度流与原生二进制图像流（支持 `ETag / 304` 缓存与有界 LRU 内存缓存），采用一次性引导码与 `HttpOnly; SameSite=Strict` 同源会话鉴权。

### 朋友圈与聊天记录能力
- **朋友圈预览与归档**：支持时间线与照片墙双视图、视口自动按需加载缩略图、正文关键词高亮检索、按实际有记录月份快速跳转，以及独立离线 HTML / Markdown 归档导出。
- **聊天记录预览与归档**：支持按需建立 SQLite 阅读索引、长会话动态高度虚拟滚动、会话类型与排序筛选、有记录日期交互日历、关键词全文检索、引用回复原消息定位与返回栈、合并转发多层查看，以及 `HTML` / `JSON` / `JSONL` / `TXT` / `CSV` / `Markdown` 六格式自由组合导出。
- **渐进式无损原图灯箱**：点击任意缩略图即刻呈现缩略图并在后台静默加载无损原图无缝替换；朋友圈支持本机归档、微信本地缓存与腾讯 CDN 纯 Python ISAAC-64 原图解密三级解析，聊天支持无损原图与多帧动态 GIF 完整播放，最高支持 400% 缩放与拖拽浏览。

### 本地解密、媒体恢复与离线网页
- **零重型依赖底层实现**：内置纯 Python 微信 ISAAC-64 解码、Windows 原生 CNG (`bcrypt.dll`) AES 硬件加速、Python 3.14 标准库 Zstd 解压与纯标准库 CSS/JS 词法压缩器。
- **本机聊天媒体恢复**：支持明文、XOR、V1/V2 加密图片容器与表情缓存恢复，通过独立受限子进程完成 SILK v3 语音转 24 kHz WAV 及微信专用 WXGF 图片转 PNG / 透明 GIF。
- **独立离线阅读产物**：朋友圈与聊天记录完全独立导出，内置纸感深浅双主题首帧同步切换与严格离线 CSP，超大会话支持 `<noscript>` 智能限流。

### 工程与自动化发布
- 集成 GitHub Actions 持续集成与 Tag 驱动自动化发布流水线，支持自动缓存构建独立解码器、全量合成数据单元测试、冻结态四视图截图自检与 SHA-256 校验清单生成。
- 依据 [MIT + NO CLAUDE License (MITNC-1.0)](LICENSE) 开源发布，完善安全策略、贡献指南与第三方组件许可清单。
