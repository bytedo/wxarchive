# 安全策略

**微信归档**用于在本机备份与查阅个人微信数据。隐私保护与本机安全边界是本项目的第一优先级。

## 安全与隐私设计边界

- **100% 本机运行**：账号定位、数据库内存密钥认证、SQLite 解密、原图解密与离线网页导出全部在本机完成，绝不向任何第三方服务器上报个人数据。
- **严格回环通信与同源鉴权**：
  - 本地并发后台 [`backend/desktop_server.py`](backend/desktop_server.py) 仅绑定 `127.0.0.1` 随机空闲端口；
  - 每次启动生成 256 位随机令牌与一次性 `boot_code`，换取 `HttpOnly; SameSite=Strict` 同源会话 Cookie，并在写入型 RPC 上强制校验 `Origin` / `Sec-Fetch-Site` 防御 CSRF；
  - 静态文件托管层实施规范路径解析与目录穿越拦截。
- **密钥零落盘**：数据库密钥与聊天图片密钥仅驻留内存，断开连接或进程退出后立即释放，且 Win32 Job Object（`KILL_ON_JOB_CLOSE`）与父进程守护线程双保险防止后台孤儿进程滞留。
- **媒体白名单与资源预算**：朋友圈云端缩略图/原图拉取严格限制在腾讯官方 CDN 域名白名单内（HTTPS + 最多 3 次白名单重定向 + 字节上限），聊天媒体绝不联网下载。
- **严格离线 CSP**：导出的聊天离线 HTML 禁止任意外部脚本、样式与网络请求，且仅投影阅读必需字段，不泄露 `source_username` 或原始数据库记录。

## 报告安全漏洞

如发现鉴权绕过、路径穿越、XSS/CSP 逃逸、密钥泄漏或任意安全隐患，**请勿直接在公开 Issue 中披露完整利用细节**，请通过以下方式私下反馈：

1. 在 GitHub 仓库的 **Security → Advisories → Report a vulnerability** 页面提交私密安全报告（Private Vulnerability Reporting）；
2. 报告内容请仅包含：受影响版本、Windows 版本、漏洞成因或基于 `--demo` 合成数据的最小复现步骤；
3. **切勿**在任何报告、截图或附件中夹带真实微信数据库、密钥、聊天正文、联系人标识或个人媒体文件。

## 第三方组件安全问题

如涉及随包独立解码器（SILK SDK / FFmpeg）或上游前端/Python 依赖的已知漏洞，请一并注明组件名与版本号，详见 [`resources/THIRD_PARTY_NOTICES.md`](resources/THIRD_PARTY_NOTICES.md)。
