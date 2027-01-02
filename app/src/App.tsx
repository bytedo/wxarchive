/**
 * 微信归档 v2 根组件：
 * - 极简苹果风无边框三栏布局（58px Icon Rail + 286px 虚拟目录 + 最大画幅阅读区）；
 * - 顶部灵动任务浮岛（DynamicIsland）取代旧版底部常驻状态栏；
 * - 支持 Ctrl+K 快速聚焦目录搜索与系统浅/深主题自动同步。
 */
import { useEffect, useRef, useState } from 'react';
import { MotionConfig } from 'motion/react';
import { Minus, Square, X } from 'lucide-react';
import { hasCustomTitlebar, syncWindowTheme, windowAction } from '@/lib/api';
import { useArchiveStore } from '@/store/useArchiveStore';
import type { ArchiveScope } from '@/types/archive';
import { AmbientWelcome } from '@/components/motion/AmbientWelcome';
import { DynamicIsland } from '@/components/motion/DynamicIsland';
import { UpdateToastCard } from '@/components/motion/UpdateToastCard';
import { IconRail, type NavSection } from '@/components/layout/IconRail';
import { CatalogSidebar } from '@/components/layout/CatalogSidebar';
import { CommandPalette } from '@/components/layout/CommandPalette';
import { MomentsFeed } from '@/components/moments/MomentsFeed';
import { MomentsLightbox } from '@/components/moments/MomentsLightbox';
import { ChatFeed } from '@/components/chat/ChatFeed';
import { OverviewDashboard } from '@/components/overview/OverviewDashboard';
import { ExportDialog } from '@/components/dialogs/ExportDialog';
import { SettingsDialog } from '@/components/dialogs/SettingsDialog';
import { JobResultDialog } from '@/components/dialogs/JobResultDialog';
import { UpdateDialog } from '@/components/dialogs/UpdateDialog';

export function App() {
  const bootstrap = useArchiveStore(s => s.bootstrap);
  const theme = useArchiveStore(s => s.theme);
  const setTheme = useArchiveStore(s => s.setTheme);
  const reducedMotion = useArchiveStore(s => s.reducedMotion);
  const status = useArchiveStore(s => s.status);
  const domain = useArchiveStore(s => s.domain);
  const demo = useArchiveStore(s => s.description?.demo ?? false);
  const setDomain = useArchiveStore(s => s.setDomain);
  const setCommandOpen = useArchiveStore(s => s.setCommandOpen);

  const [isDark, setIsDark] = useState(false);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [section, setSection] = useState<NavSection>('moments');
  const [focusSearchTrigger, setFocusSearchTrigger] = useState(0);
  const [jumpToPostId, setJumpToPostId] = useState<string | null>(null);
  const [exportState, setExportState] = useState<{ open: boolean; scope: ArchiveScope }>({
    open: false,
    scope: 'current',
  });
  const searchInputRef = useRef<HTMLInputElement>(null);

  // 同步外部命令面板切换 domain 时切出概览页
  useEffect(() => {
    setSection(prev => (prev === 'overview' ? prev : domain));
  }, [domain]);

  function handleSelectSection(next: NavSection) {
    setSection(next);
    if (next === 'moments' || next === 'chat') {
      void setDomain(next);
    }
  }

  // 初始化后台连接与实时事件订阅
  useEffect(() => {
    let cleanup: (() => void) | undefined;
    void bootstrap().then(fn => {
      cleanup = fn;
    });
    return () => {
      cleanup?.();
    };
  }, [bootstrap]);

  // 浅色/深色主题同步
  useEffect(() => {
    const media = window.matchMedia('(prefers-color-scheme: dark)');
    const apply = () => {
      const dark = theme === 'dark' || (theme === 'system' && media.matches);
      setIsDark(dark);
      document.documentElement.classList.toggle('dark', dark);
      syncWindowTheme(dark);
    };
    apply();
    media.addEventListener('change', apply);
    return () => media.removeEventListener('change', apply);
  }, [theme]);

  // 全局快捷键：Ctrl+K 命令面板、Ctrl+F 聚焦阅读查找、Ctrl+, 设置、Ctrl+1/2 切换域、Alt+↑/↓ 切换上下条目
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.altKey && (event.key === 'ArrowUp' || event.key === 'ArrowDown')) {
        const state = useArchiveStore.getState();
        if (!state.status?.connected || !state.items.length) return;
        event.preventDefault();
        const idx = state.items.findIndex(i => i.id === state.currentItemId);
        const step = event.key === 'ArrowDown' ? 1 : -1;
        const nextIdx = idx < 0 ? 0 : (idx + step + state.items.length) % state.items.length;
        void state.openItem(state.items[nextIdx].id);
        return;
      }
      if (!(event.ctrlKey || event.metaKey)) return;
      const key = event.key.toLowerCase();
      if (key === 'k') {
        event.preventDefault();
        setCommandOpen(!useArchiveStore.getState().commandOpen);
      } else if (key === 'f' && useArchiveStore.getState().status?.connected && useArchiveStore.getState().currentItemId) {
        event.preventDefault();
        setFocusSearchTrigger(n => n + 1);
      } else if (key === ',') {
        event.preventDefault();
        setSettingsOpen(v => !v);
      } else if (key === '1' && useArchiveStore.getState().status?.connected) {
        event.preventDefault();
        setSection('moments');
        void setDomain('moments');
      } else if (key === '2' && useArchiveStore.getState().status?.connected) {
        event.preventDefault();
        setSection('chat');
        void setDomain('chat');
      } else if (key === '3' && useArchiveStore.getState().status?.connected) {
        event.preventDefault();
        setSection('overview');
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [setCommandOpen, setDomain]);

  const connected = !!status?.connected;
  const showCustomTitlebar = hasCustomTitlebar();

  return (
    <MotionConfig reducedMotion={reducedMotion ? 'always' : 'user'}>
      <div className="relative flex h-full w-full flex-col overflow-hidden bg-[var(--bg-canvas)] text-[var(--text-primary)]">
        {/* 无边框桌面窗口拖动条（仅 Electron / Tauri 无边框宿主显示；原生 WebView2 宿主使用 Win11 沉浸式标题栏） */}
        {showCustomTitlebar && (
          <div
            data-tauri-drag-region
            className="flex h-8 shrink-0 items-center justify-between border-b border-[var(--border-hairline)] bg-[var(--bg-rail)] px-3 text-[12px] text-[var(--text-tertiary)]"
          >
            <div className="flex items-center gap-2 pointer-events-none">
              <span className="font-medium text-[var(--text-secondary)]">微信归档</span>
              {demo && (
                <span className="rounded-md bg-[var(--bg-subtle)] px-1.5 py-0.5 text-[10.5px]">演示模式</span>
              )}
            </div>
            <div className="flex items-center gap-0.5 no-drag">
              <button
                type="button"
                aria-label="最小化"
                onClick={() => void windowAction('minimize')}
                className="flex h-6 w-8 items-center justify-center rounded-md hover:bg-[var(--bg-hover)] cursor-pointer"
              >
                <Minus className="h-3.5 w-3.5" />
              </button>
              <button
                type="button"
                aria-label="最大化"
                onClick={() => void windowAction('toggleMaximize')}
                className="flex h-6 w-8 items-center justify-center rounded-md hover:bg-[var(--bg-hover)] cursor-pointer"
              >
                <Square className="h-3 w-3" />
              </button>
              <button
                type="button"
                aria-label="关闭窗口"
                onClick={() => void windowAction('close')}
                className="flex h-6 w-8 items-center justify-center rounded-md hover:bg-[#ff3b30] hover:text-white cursor-pointer"
              >
                <X className="h-3.5 w-3.5" />
              </button>
            </div>
          </div>
        )}

        {/* 灵动任务浮岛 */}
        <DynamicIsland />

        {/* 主三栏工作台 */}
        <div className="flex min-h-0 flex-1 overflow-hidden">
          <IconRail
            activeSection={section}
            onSelectSection={handleSelectSection}
            isDark={isDark}
            onToggleTheme={() => setTheme(isDark ? 'light' : 'dark')}
            onOpenSettings={() => setSettingsOpen(true)}
          />

          {!connected ? (
            <main className="min-w-0 flex-1 overflow-hidden">
              <AmbientWelcome />
            </main>
          ) : section === 'overview' ? (
            <main className="min-w-0 flex-1 overflow-hidden">
              <OverviewDashboard
                onJumpToDomainItem={(targetDomain, itemId) => {
                  setSection(targetDomain);
                  void setDomain(targetDomain, itemId);
                }}
                onJumpToMonth={(albumId, ym) => {
                  const [y, m] = ym.split('-').map(Number);
                  const lastDay = String(new Date(y, m, 0).getDate()).padStart(2, '0');
                  setSection('moments');
                  void setDomain('moments', albumId).then(async () => {
                    await useArchiveStore.getState().loadMomentsMonths();
                    await useArchiveStore.getState().applyMomentsFilters('', `${ym}-01`, `${ym}-${lastDay}`);
                  });
                }}
              />
            </main>
          ) : (
            <>
              <CatalogSidebar
                searchInputRef={searchInputRef}
                onOpenBatchExport={() => setExportState({ open: true, scope: 'selected' })}
                onExportItem={item => {
                  const state = useArchiveStore.getState();
                  if (state.currentItemId !== item.id) void state.openItem(item.id);
                  setExportState({ open: true, scope: 'current' });
                }}
              />
              <main className="min-w-0 flex-1 overflow-hidden">
                {domain === 'moments' ? (
                  <MomentsFeed
                    onOpenExport={() => setExportState({ open: true, scope: 'current' })}
                    focusSearchTrigger={focusSearchTrigger}
                    jumpToPostId={jumpToPostId}
                    onClearJumpPost={() => setJumpToPostId(null)}
                  />
                ) : (
                  <ChatFeed
                    onOpenExport={() => setExportState({ open: true, scope: 'current' })}
                    focusSearchTrigger={focusSearchTrigger}
                  />
                )}
              </main>
            </>
          )}
        </div>

        {/* 全局命令面板、沉浸式灯箱与弹窗 */}
        <CommandPalette
          isDark={isDark}
          onToggleTheme={() => setTheme(isDark ? 'light' : 'dark')}
          onOpenSettings={() => setSettingsOpen(true)}
          onOpenExport={() => setExportState({ open: true, scope: 'current' })}
          onSelectOverview={() => setSection('overview')}
        />
        <MomentsLightbox onLocatePost={postId => setJumpToPostId(postId)} />
        <ExportDialog
          open={exportState.open}
          initialScope={exportState.scope}
          onOpenChange={open => setExportState(s => ({ ...s, open }))}
        />
        <SettingsDialog open={settingsOpen} onOpenChange={setSettingsOpen} />
        <UpdateDialog />
        <UpdateToastCard />
        <JobResultDialog />
      </div>
    </MotionConfig>
  );
}
