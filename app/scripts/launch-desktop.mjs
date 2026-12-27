/**
 * 一键启动已构建的原生 WebView2 桌面程序：
 *   npm run app:demo  -> 启动合成演示窗口
 *   npm run app:real  -> 启动本机真实微信模式窗口
 */
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const scriptDir = path.dirname(fileURLToPath(import.meta.url));
const desktopRoot = path.resolve(scriptDir, '..');
const repoRoot = path.resolve(desktopRoot, '..');
const pkg = JSON.parse(fs.readFileSync(path.join(desktopRoot, 'package.json'), 'utf8'));
const nativeExe = path.join(repoRoot, 'outputs', `微信归档_v${pkg.version}`, '微信归档', '微信归档.exe');

if (!fs.existsSync(nativeExe)) {
  console.error(`未找到已构建的原生桌面程序：${nativeExe}`);
  console.error('请先在仓库根目录执行：python scripts/build_release.py --release --replace');
  process.exit(1);
}

const extraArgs = process.argv.slice(2);
const child = spawn(nativeExe, extraArgs, {
  cwd: path.dirname(nativeExe),
  stdio: 'inherit',
  shell: false,
});

child.once('exit', code => process.exit(code ?? 0));
