# 微信图片解码器的对应源码与重建

`runtime/ffmpeg.exe` 是独立运行的 Windows x64 程序。应用通过标准输入送入 WXGF 中的 HEVC 数据，通过标准输出接收 PNG；主程序不与 FFmpeg 发生静态或动态链接。该程序只启用原生 HEVC 解码器、HEVC parser/demuxer、PNG encoder、image2pipe muxer 和 pipe 协议。未启用网络、GPL 或 nonfree 组件；未链接 PyAV、x264、x265 或其他外部编解码厂商的库。

运行程序采用 FFmpeg LGPL-3.0-or-later、Zlib 许可、MinGW runtime 许可和 GCC Runtime Library Exception。GNU make 是构建工具，许可为 GPL-3.0-or-later；它不在应用运行文件中。`licenses/` 保留完整许可文本和版权说明，包含专门用于 MinGW 静态运行库再分发的完整通知、顶层／完整 COPYING 和 AUTHORS；LGPL v3 所引用的 GPL v3 基础文本也一并提供。

## 固定材料

- FFmpeg 源码：提交 `d4070a14cecc7e29eb278f9b6036c2284255f70d`，完整未修改的上游源码包。
- Zlib 源码：1.3.1，完整未修改的上游源码包。
- GNU make 源码：4.4.1，完整未修改的上游源码包。
- 构建配方：`build_decoder.py`。配方根据上游 Windows 构建文件中的源文件列表编译 GNU make，再构建 zlib 与 FFmpeg。
- 文件来源、长度与 SHA-256：`source.json`。
- 版本、PE 导入和合成 WXGF 解码证据：`runtime-validation.json`。

生产二进制为 2,106,880 字节，SHA-256 为 `2654caa67df011ab6ac59da732b80d24f066d4634158cdb9e9abe7611a40b7a4`。仅导入 Windows 系统提供的 `bcrypt.dll`、`KERNEL32.dll`、`msvcrt.dll` 与 `SHELL32.dll`，不需要随应用分发编解码 DLL。

## 重建

需要 Windows x64、Python 3.14 或其他支持 `tarfile` 的 `filter="data"` 安全解包的 Python 版本、MinGW GCC 和 Git for Windows 中的 Bash 与 Unix 工具。配方只用 Python 标准库，构建不需要 PyAV、Pillow、NASM 或外部 codec SDK。

当前二进制使用 GCC 15.2.0、GNU make 4.4.1、MinGW 头文件报告的 11.0.1 alpha。已安装编译器的 Scoop 清单指向 `https://nuwen.net/files/mingw/components-20.0.7z`，包哈希记录在 `source.json`。Git for Windows 仅作为构建工具。上述工具不包含在运行目录中。

在 PowerShell 中运行，路径替换成自己的安装目录：

```powershell
python .\build_decoder.py --gcc-bin 'C:\Tools\mingw\bin' --git-bash 'C:\Program Files\Git\bin\bash.exe' --output 'C:\Build\wechat-image-decoder'
```

源压缩包默认从配方旁的 `sources/` 读取；也可以用 `--sources` 指定完整源码目录。程序先校验源码哈希，再解包、构建。临时文件、make 工具、对象文件与日志都写入 `--output`；环境变量仅传给构建子进程，不改系统 PATH。首次构建结束后，程序在终端打印产物路径、长度和 SHA-256。

产物位于 `--output` 的 `ffmpeg-build/ffmpeg.exe`。检查版本和能力：

```powershell
& 'C:\Build\wechat-image-decoder\ffmpeg-build\ffmpeg.exe' -version
& 'C:\Build\wechat-image-decoder\ffmpeg-build\ffmpeg.exe' -L
& 'C:\Build\wechat-image-decoder\ffmpeg-build\ffmpeg.exe' -hide_banner -decoders
& 'C:\Build\wechat-image-decoder\ffmpeg-build\ffmpeg.exe' -hide_banner -encoders
& 'C:\Build\wechat-image-decoder\ffmpeg-build\ffmpeg.exe' -hide_banner -protocols
```

版本必须包含 `n9.0.2-48-gd4070a14ce-wechat-image-native-hevc`；解码器为 `hevc`、编码器为 `png`，输入和输出协议都只有 `pipe`。FFmpeg 默认必需滤镜由 configure 一并启用；这不代表启用其他编解码器。

相同构建目录中可用 `--resume` 复用 configure 结果。改编译器、配置或构建位置后，应使用新的输出目录进行完整构建。脚本显式固定 FFmpeg `REVISION`，不让源码包继承外层应用仓库的版本。生成的 MSYS 源码路径会改写成 Windows GNU make 能读取的驱动器路径，此调整只针对生成文件，不修改上游源压缩包。

构建目录的绝对路径会进入 FFmpeg 的 configuration 元数据；更换工具链或路径后的 SHA-256 可以不同。配方可用于重建和修改，未声称在任意环境中逐字节复现现有 EXE。

## 验证范围

候选程序已通过真实应用 converter 的合成数据检查：32×24 静态 PNG、alpha 为零的透明 GIF、两帧 GIF。检查仅替换 decoder 路径，实际执行独立子进程并用 Pillow 解码输出；未伪造解码返回值。

该报告验证候选程序本身，不代替应用 resource-manifest、打包目录及真实聊天媒体的集成验证。WXGF 解析、尺寸/帧数/时间/内存限制和 GIF 组合由应用实现；完整 HEVC 支持也不能恢复原本不在本机的附件。
