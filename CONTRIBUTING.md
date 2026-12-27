# 贡献指南

感谢关注并参与 **微信归档（wxarchive）** 的开发。为确保代码质量、安全边界与用户体验的一致性，请在提交 Issue 或 Pull Request 前阅读以下说明。

## 开发环境

- **操作系统**：Windows 10 / 11 (x64)
- **Python**：3.14+（依赖声明于 [`requirements.txt`](requirements.txt)）
- **Node.js**：22+（依赖版本由 [`app/package-lock.json`](app/package-lock.json) 锁定）
- **C/C++ 工具链**：MinGW-w64（`gcc`、`g++`、`windres`）

## 工程约束与代码规范

1. **轻量技术栈原则**：核心密码学、压缩与协议解析优先使用 Python 标准库及 Windows 系统原生接口；如需引入新的第三方依赖，请在 PR 中明确说明必要性、体积影响及许可证兼容性，并同步更新 [`resources/THIRD_PARTY_NOTICES.md`](resources/THIRD_PARTY_NOTICES.md)。
2. **离线归档与隐私红线**：
   - 朋友圈与聊天记录离线归档保持独立自包含，不耦合跨模块导航；
   - 聊天离线 HTML 必须维持严格离线 CSP，不发起外部网络请求，不泄露原始账号标识或未投影协议 XML；
   - **严禁**将真实微信账号数据、数据库、密钥、私人聊天截图或本机绝对路径提交至代码库、Issue 或 PR。
3. **代码与测试风格**：
   - 前端代码位于 `app/`，遵循 TypeScript 严格模式并通过 `tsc --noEmit`；
   - 所有新增后端或导出逻辑应附带基于合成数据的单元测试，默认测试套件绝不扫描本机真实微信进程。

## 提交前验证

请根据改动范围执行对应的本地验证命令：

```powershell
# 前端类型检查与生产构建
Push-Location app
try {
    npm run build
} finally {
    Pop-Location
}

# 全量 Python 合成数据单元测试
& .venv\Scripts\python.exe -B -m unittest discover -s tests -q

# 完整构建与冻结态四视图自检（改动桌面宿主、构建脚本或核心服务时执行）
& .venv\Scripts\python.exe scripts/build_release.py --release --replace
```

## Commit 与 PR 规范

- Commit 标题建议使用清晰的类型前缀：`feat:`、`fix:`、`docs:`、`refactor:`、`test:`、`chore:`。
- Pull Request 请按 [`.github/PULL_REQUEST_TEMPLATE.md`](.github/PULL_REQUEST_TEMPLATE.md) 如实填写改动背景、影响范围及实际运行的测试记录。

## 许可协议

本项目采用 **[MIT + NO CLAUDE License (MITNC-1.0)](LICENSE)**。向本仓库提交贡献即表明您同意该贡献按同一许可证对外发布。
