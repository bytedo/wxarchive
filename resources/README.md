# 运行资源与媒体解码器说明

本目录管理聊天语音（SILK v3）与微信专用图片（WXGF / HEVC）两个独立命令行解码器的构建配方、来源摘要与完整许可文本。本目录**不保存任何用户数据、微信数据库或运行期二进制**（`.exe` 与大型上游源码 `.tar.gz` 均已在 `.gitignore` 中排除）。

| 位置 | 内容 | 说明 |
| --- | --- | --- |
| [`resource-manifest.json`](resource-manifest.json) | 固定解码器版本、上游来源与参考 SHA-256 | 本机严格校验与 CI 恢复依据 |
| [`silk/`](silk/source.json) | Skype SILK SDK 1.0.9 C/H 源码包（188 KB）、`SILK-LICENSE.txt`、`silk_codec.c` | 可通过 `python scripts/build_silk_decoder.py` 用 MinGW `gcc` 数秒重建 |
| [`image/`](image/BUILDING.md) | 极简 LGPL-3.0 FFmpeg HEVC 图像解码器构建配方、11 份完整许可文本与上游源码 SHA-256 清单 | `build_decoder.py` 支持按 `source.json` 固定 URL 与 SHA-256 自动拉取源码并重建 |
| [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md) | 第三方组件与开源许可汇总 | 随源码与发布说明同步维护 |

## 开发者准备说明

- **仅运行合成演示（`--demo`）与界面开发**：无需提前构建 SILK 或 FFmpeg 解码器，直接按根目录 [README.md](../README.md) 启动前后端即可。
- **本机构建完整便携包或验证完整媒体转换**：

```powershell
# 自动校验本地解码器；若缺失则自动从固定 SHA-256 上游源码重建（需 MinGW gcc + Git Bash）
& .venv\Scripts\python.exe scripts/setup_resources.py --build-missing
```

在 GitHub Actions 发布流水线（[`.github/workflows/release.yml`](../.github/workflows/release.yml)）中，上述构建步骤自动执行并按源码哈希缓存，无需手动上传任何二进制到 Git 仓库。
