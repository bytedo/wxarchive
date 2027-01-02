/**
 * 三端统一宿主通信适配层（优先级：Tauri 2 原生宿主 > 本地无边框桌面窗口壳 > 浏览器 Vite 代理）：
 * - 在桌面窗口模式下，前端完全不接触后台鉴权 Token，全部图片走 `archive-media://` 二进制直出；
 * - 浏览器开发模式走 Vite 代理 `/api/...`，同一份源码无缝兼容。
 */
import type { BackendError, Envelope, Job, UpdateStatus } from '@/types/archive';

interface EmbeddedDesktopHost {
  rpc: <T>(method: string, params: Record<string, unknown>) => Promise<Envelope<T>>;
  pickDirectory: (defaultPath?: string) => Promise<string | null>;
  openPath: (targetPath: string) => Promise<boolean>;
  openExternal: (url: string) => Promise<void>;
  windowAction: (action: 'minimize' | 'toggleMaximize' | 'close') => Promise<void>;
  subscribeEvents: (listener: (packet: { event: string; data?: Job | UpdateStatus }) => void) => () => void;
}

interface NativeWebView2Host {
  pickDirectory: (defaultPath?: string) => Promise<string | null>;
  openPath: (targetPath: string) => Promise<boolean>;
  openExternal: (url: string) => Promise<void>;
  setTheme: (dark: boolean) => void;
  windowAction: (action: 'minimize' | 'toggleMaximize' | 'close') => void;
  reloadApp?: () => void;
  quitForUpdate?: (scriptPath?: string) => void;
  supportsHostManagedUpdate?: boolean;
}

declare global {
  interface Window {
    __ARCHIVE_V2_HOST__?: EmbeddedDesktopHost;
    __ARCHIVE_V2_WEBVIEW2__?: NativeWebView2Host;
  }
}

export class ApiFailure extends Error {
  readonly code: string;
  constructor(error: BackendError) {
    super(error.message);
    this.name = 'ApiFailure';
    this.code = error.code;
  }
}

export function isTauriRuntime(): boolean {
  return typeof window !== 'undefined' && '__TAURI_INTERNALS__' in window;
}

export function isEmbeddedHostRuntime(): boolean {
  return typeof window !== 'undefined' && !!window.__ARCHIVE_V2_HOST__;
}

export function isNativeWebView2Runtime(): boolean {
  return typeof window !== 'undefined' && !!window.__ARCHIVE_V2_WEBVIEW2__;
}

/** 是否运行在支持系统文件打开与目录选择的桌面宿主内。 */
export function isDesktopWindowRuntime(): boolean {
  return isTauriRuntime() || isEmbeddedHostRuntime() || isNativeWebView2Runtime();
}

/** 是否需要渲染前端自定义无边框标题栏（原生 WebView2 宿主直接使用 Win11 沉浸式标题栏）。 */
export function hasCustomTitlebar(): boolean {
  return isTauriRuntime() || isEmbeddedHostRuntime();
}

/** 同步系统原生窗口标题栏深浅色（仅原生 WebView2 宿主生效）。 */
export function syncWindowTheme(dark: boolean): void {
  if (isNativeWebView2Runtime()) {
    window.__ARCHIVE_V2_WEBVIEW2__!.setTheme(dark);
  }
}

export function isTerminalJob(job: Job | null | undefined): boolean {
  if (!job) return true;
  return ['succeeded', 'partial', 'failed', 'cancelled'].includes(job.state);
}

export async function rpc<T>(method: string, params: Record<string, unknown> = {}): Promise<T> {
  let envelope: Envelope<T>;
  if (isTauriRuntime()) {
    const { invoke } = await import('@tauri-apps/api/core');
    envelope = await invoke<Envelope<T>>('backend_rpc', { method, params });
  } else if (isEmbeddedHostRuntime()) {
    envelope = await window.__ARCHIVE_V2_HOST__!.rpc<T>(method, params);
  } else {
    const response = await fetch(`/api/rpc/${encodeURIComponent(method)}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(params),
    });
    if (!response.ok) {
      throw new ApiFailure({ code: 'http_error', message: `后台请求失败（HTTP ${response.status}）` });
    }
    envelope = (await response.json()) as Envelope<T>;
  }

  if (!envelope || typeof envelope !== 'object' || !('ok' in envelope)) {
    throw new ApiFailure({ code: 'invalid_response', message: '后台返回的数据格式无效。' });
  }
  if (!envelope.ok) {
    throw new ApiFailure(envelope.error);
  }
  return envelope.value;
}

/** 构造原生二进制图片/头像直出 URL（浏览器原生并发解码 + 强缓存）。 */
export function buildBinaryMediaUrl(
  endpoint: 'chat-avatar' | 'chat-media' | 'moments-asset',
  params: Record<string, string | number | boolean | undefined | null>,
): string {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== null && value !== '') {
      search.set(key, typeof value === 'boolean' ? (value ? '1' : '0') : String(value));
    }
  }
  const query = search.toString();
  if (isTauriRuntime()) {
    return `http://archive-media.localhost/${endpoint}?${query}`;
  }
  if (isEmbeddedHostRuntime()) {
    return `archive-media://media/${endpoint}?${query}`;
  }
  return `/api/binary/${endpoint}?${query}`;
}

export type BackendEventHandler = (packet: { event: string; data?: Job | UpdateStatus }) => void;

/** 订阅实时后端任务事件（Tauri Event / 桌面宿主 IPC / 浏览器 SSE）。 */
export function subscribeBackendEvents(handler: BackendEventHandler): () => void {
  if (isTauriRuntime()) {
    let active = true;
    let unlisten: (() => void) | undefined;
    void import('@tauri-apps/api/event').then(async ({ listen }) => {
      const dispose = await listen<{ event: string; data?: Job | UpdateStatus }>('backend-event', event => {
        if (active && event.payload) handler(event.payload);
      });
      if (!active) dispose();
      else unlisten = dispose;
    });
    return () => {
      active = false;
      unlisten?.();
    };
  }

  if (isEmbeddedHostRuntime()) {
    return window.__ARCHIVE_V2_HOST__!.subscribeEvents(handler);
  }

  const source = new EventSource('/api/events');
  const listener = (event: MessageEvent<string>) => {
    try {
      const parsed = JSON.parse(event.data) as { event: string; data?: Job | UpdateStatus };
      if (parsed && typeof parsed.event === 'string') handler(parsed);
    } catch {
      // 忽略心跳与非 JSON 帧
    }
  };
  source.addEventListener('backend', listener as EventListener);
  return () => {
    source.removeEventListener('backend', listener as EventListener);
    source.close();
  };
}

/** 原生文件夹选择器。 */
export async function pickDirectory(defaultPath?: string): Promise<string | null> {
  if (isTauriRuntime()) {
    const { open } = await import('@tauri-apps/plugin-dialog');
    const selected = await open({ directory: true, multiple: false, defaultPath: defaultPath || undefined });
    return typeof selected === 'string' ? selected : null;
  }
  if (isEmbeddedHostRuntime()) {
    return window.__ARCHIVE_V2_HOST__!.pickDirectory(defaultPath);
  }
  if (isNativeWebView2Runtime()) {
    return window.__ARCHIVE_V2_WEBVIEW2__!.pickDirectory(defaultPath);
  }
  return null;
}

/** 打开本地文件或归档目录。 */
export async function openLocalPath(targetPath: string): Promise<boolean> {
  if (!targetPath) return false;
  if (isTauriRuntime()) {
    const { openPath } = await import('@tauri-apps/plugin-opener');
    await openPath(targetPath);
    return true;
  }
  if (isEmbeddedHostRuntime()) {
    return window.__ARCHIVE_V2_HOST__!.openPath(targetPath);
  }
  if (isNativeWebView2Runtime()) {
    return window.__ARCHIVE_V2_WEBVIEW2__!.openPath(targetPath);
  }
  return false;
}

/** 打开外部安全链接。 */
export async function openExternalUrl(url: string): Promise<void> {
  if (!/^https?:\/\//i.test(url)) return;
  if (isTauriRuntime()) {
    const { openUrl } = await import('@tauri-apps/plugin-opener');
    await openUrl(url);
  } else if (isEmbeddedHostRuntime()) {
    await window.__ARCHIVE_V2_HOST__!.openExternal(url);
  } else if (isNativeWebView2Runtime()) {
    await window.__ARCHIVE_V2_WEBVIEW2__!.openExternal(url);
  } else {
    window.open(url, '_blank', 'noopener,noreferrer');
  }
}

/** 窗口控制（无边框桌面宿主可用）。 */
export async function windowAction(action: 'minimize' | 'toggleMaximize' | 'close'): Promise<void> {
  if (isTauriRuntime()) {
    const { getCurrentWindow } = await import('@tauri-apps/api/window');
    const win = getCurrentWindow();
    if (action === 'minimize') await win.minimize();
    else if (action === 'toggleMaximize') await win.toggleMaximize();
    else await win.close();
  } else if (isEmbeddedHostRuntime()) {
    await window.__ARCHIVE_V2_HOST__!.windowAction(action);
  } else if (isNativeWebView2Runtime()) {
    window.__ARCHIVE_V2_WEBVIEW2__!.windowAction(action);
  }
}

/** 原地刷新页面使刚激活的前端热更新立即生效。 */
export function reloadApplication(): void {
  if (isNativeWebView2Runtime() && typeof window.__ARCHIVE_V2_WEBVIEW2__?.reloadApp === 'function') {
    window.__ARCHIVE_V2_WEBVIEW2__!.reloadApp!();
    return;
  }
  window.location.reload();
}

/** 当前桌面宿主是否支持退出释放资源锁后由宿主直接拉起更新器脚本。 */
export function supportsHostManagedUpdate(): boolean {
  return Boolean(isNativeWebView2Runtime() && window.__ARCHIVE_V2_WEBVIEW2__?.supportsHostManagedUpdate);
}

/** 优雅退出桌面宿主以便更新脚本完成完整包替换并自动拉起新版本。 */
export async function quitForUpdate(scriptPath?: string): Promise<void> {
  if (isNativeWebView2Runtime() && typeof window.__ARCHIVE_V2_WEBVIEW2__?.quitForUpdate === 'function') {
    window.__ARCHIVE_V2_WEBVIEW2__!.quitForUpdate!(scriptPath);
    return;
  }
  await windowAction('close');
}
