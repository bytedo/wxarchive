/**
 * 开发联动启动脚本：
 * 1. 先拉起并发 Python 后台服务 desktop_server.py（默认 --demo 合成模式）；
 * 2. 读取首行 JSON 握手获取随机端口与 256 位随机令牌；
 * 3. 通过环境变量注入 Vite 代理，让浏览器或 WebView 无需暴露明文令牌即可直连全部接口与二进制图片流。
 */
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import readline from 'node:readline';
import { fileURLToPath } from 'node:url';

const scriptDir = path.dirname(fileURLToPath(import.meta.url));
const desktopRoot = path.resolve(scriptDir, '..');
const repoRoot = path.resolve(desktopRoot, '..');
const extraArgs = process.argv.slice(2);

const venvPython = path.join(repoRoot, '.venv', process.platform === 'win32' ? 'Scripts/python.exe' : 'bin/python');
const pythonBin = fs.existsSync(venvPython) ? venvPython : 'python';
const serverScript = path.join(repoRoot, 'backend', 'desktop_server.py');

const backendArgs = ['-B', '-u', serverScript, '--parent-pid', String(process.pid), ...extraArgs];
const backend = spawn(pythonBin, backendArgs, {
  cwd: repoRoot,
  stdio: ['ignore', 'pipe', 'inherit'],
  env: { ...process.env, PYTHONUTF8: '1', PYTHONIOENCODING: 'utf-8' },
});

const rl = readline.createInterface({ input: backend.stdout });

const handshake = await new Promise((resolve, reject) => {
  const timer = setTimeout(() => reject(new Error('等待 Python 并发后端启动超时')), 15000);
  backend.once('exit', code => {
    clearTimeout(timer);
    reject(new Error(`Python 后端提前退出，退出码 ${code}`));
  });
  rl.once('line', line => {
    clearTimeout(timer);
    try {
      const parsed = JSON.parse(line);
      if (!parsed.ready || !parsed.port || !parsed.token) throw new Error('握手格式无效');
      resolve(parsed);
    } catch (error) {
      reject(error);
    }
  });
});

const backendUrl = `http://${handshake.host}:${handshake.port}`;
console.log(`[wxarchive] 并发二进制后端就绪: ${backendUrl} (${handshake.demo ? '合成演示模式' : '本机模式'})`);

const viteEntry = path.join(desktopRoot, 'node_modules', 'vite', 'bin', 'vite.js');

const vite = spawn(process.execPath, [viteEntry, '--host', '127.0.0.1', '--port', '1420', '--strictPort'], {
  cwd: desktopRoot,
  stdio: 'inherit',
  shell: false,
  env: {
    ...process.env,
    ARCHIVE_DEV_BACKEND_URL: backendUrl,
    ARCHIVE_DEV_BACKEND_TOKEN: handshake.token,
  },
});

function cleanup() {
  try { vite.kill(); } catch { /* 忽略已退出错误 */ }
  try { backend.kill(); } catch { /* 忽略已退出错误 */ }
}

process.on('SIGINT', () => { cleanup(); process.exit(0); });
process.on('SIGTERM', () => { cleanup(); process.exit(0); });
vite.once('exit', code => {
  cleanup();
  process.exit(code ?? 0);
});
