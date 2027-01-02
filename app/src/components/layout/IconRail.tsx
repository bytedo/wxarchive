/**
 * 56px 苹果极简左侧 Icon Rail + Cult UI 风格左下角账号胶囊 Popover：
 * - 解放原本占据一整列的账号表单与说明文，左侧仅占 56px；
 * - 共享 layoutId 弹簧高亮导航指示块；
 * - 左下角小头像绿点指示当前在线状态，点开优雅切换/发现/断开账号。
 */
import { useState } from 'react';
import * as Popover from '@radix-ui/react-popover';
import * as Tooltip from '@radix-ui/react-tooltip';
import { motion } from 'motion/react';
import {
  Camera,
  LayoutGrid,
  LogOut,
  MessageSquare,
  Moon,
  RefreshCw,
  Settings,
  Sun,
} from 'lucide-react';
import { cn } from '@/lib/utils';
import { useArchiveStore } from '@/store/useArchiveStore';
import { ArchiveAvatar } from '@/components/ui/ArchiveAvatar';

export type NavSection = 'moments' | 'chat' | 'overview';

const NAV_ITEMS: { id: NavSection; label: string; icon: typeof Camera }[] = [
  { id: 'moments', label: '朋友圈', icon: Camera },
  { id: 'chat', label: '聊天记录', icon: MessageSquare },
  { id: 'overview', label: '数据概览', icon: LayoutGrid },
];

export function IconRail({
  activeSection,
  onSelectSection,
  isDark,
  onToggleTheme,
  onOpenSettings,
}: {
  activeSection: NavSection;
  onSelectSection: (section: NavSection) => void;
  isDark: boolean;
  onToggleTheme: () => void;
  onOpenSettings: () => void;
}) {
  const status = useArchiveStore(s => s.status);
  const accounts = useArchiveStore(s => s.accounts);
  const accountId = useArchiveStore(s => s.accountId);
  const discovering = useArchiveStore(s => s.discovering);
  const updateStatus = useArchiveStore(s => s.updateStatus);
  const hasUpdateBadge = Boolean(
    updateStatus?.has_update || updateStatus?.state === 'ready_reload' || updateStatus?.state === 'ready_restart',
  );

  const discover = useArchiveStore(s => s.discover);
  const selectAccount = useArchiveStore(s => s.selectAccount);
  const connect = useArchiveStore(s => s.connect);
  const disconnect = useArchiveStore(s => s.disconnect);

  const [accountOpen, setAccountOpen] = useState(false);

  const connected = !!status?.connected;
  const activeAccount = accounts.find(a => a.id === (status?.account_id || accountId));
  const accountTitle = status?.account?.title || activeAccount?.title || '未连接账号';

  return (
    <Tooltip.Provider delayDuration={280}>
      <nav
        aria-label="主导航"
        className="flex h-full w-[58px] shrink-0 flex-col items-center justify-between border-r border-[var(--border-hairline)] bg-[var(--bg-rail)] py-3 select-none"
      >
        <div className="flex flex-col items-center gap-3">
          {/* 顶部品牌标 */}
          <div className="mb-1 flex h-9 w-9 items-center justify-center rounded-xl bg-[var(--bg-elevated)] shadow-[var(--shadow-soft)]">
            <img src="/app-mark.svg" alt="微信归档" className="h-6 w-6" />
          </div>

          {/* 域导航按钮（带共享弹簧背景） */}
          <div className="flex flex-col items-center gap-1.5">
            {NAV_ITEMS.map(item => {
              const active = activeSection === item.id;
              const Icon = item.icon;
              return (
                <Tooltip.Root key={item.id}>
                  <Tooltip.Trigger asChild>
                    <button
                      type="button"
                      aria-label={item.label}
                      aria-pressed={active}
                      onClick={() => onSelectSection(item.id)}
                      className={cn(
                        'relative flex h-10 w-10 items-center justify-center rounded-xl transition-colors cursor-pointer',
                        active
                          ? 'text-[var(--text-primary)]'
                          : 'text-[var(--text-tertiary)] hover:text-[var(--text-primary)]',
                      )}
                    >
                      {active && (
                        <motion.span
                          layoutId="rail-active-pill"
                          transition={{ type: 'spring', stiffness: 450, damping: 32 }}
                          className="absolute inset-0 rounded-xl bg-[var(--bg-elevated)] shadow-[var(--shadow-soft)]"
                        />
                      )}
                      <Icon className="relative z-10 h-[19px] w-[19px]" strokeWidth={active ? 2.1 : 1.75} />
                    </button>
                  </Tooltip.Trigger>
                  <Tooltip.Portal>
                    <Tooltip.Content
                      side="right"
                      sideOffset={10}
                      className="z-50 rounded-lg bg-[#1d1d1f] px-2.5 py-1 text-xs font-medium text-white shadow-md"
                    >
                      {item.label}
                    </Tooltip.Content>
                  </Tooltip.Portal>
                </Tooltip.Root>
              );
            })}
          </div>
        </div>

        {/* 底部操作簇：主题切换、设置与账号悬浮胶囊 */}
        <div className="flex flex-col items-center gap-2">
          <Tooltip.Root>
            <Tooltip.Trigger asChild>
              <button
                type="button"
                aria-label={isDark ? '切换浅色外观' : '切换深色外观'}
                onClick={onToggleTheme}
                className="flex h-9 w-9 items-center justify-center rounded-xl text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)] transition-colors cursor-pointer"
              >
                {isDark ? <Sun className="h-[17px] w-[17px]" /> : <Moon className="h-[17px] w-[17px]" />}
              </button>
            </Tooltip.Trigger>
            <Tooltip.Portal>
              <Tooltip.Content
                side="right"
                sideOffset={10}
                className="z-50 rounded-lg bg-[#1d1d1f] px-2.5 py-1 text-xs font-medium text-white shadow-md"
              >
                {isDark ? '浅色模式' : '深色模式'}
              </Tooltip.Content>
            </Tooltip.Portal>
          </Tooltip.Root>

          <Tooltip.Root>
            <Tooltip.Trigger asChild>
              <button
                type="button"
                aria-label="偏好设置"
                onClick={onOpenSettings}
                className="relative flex h-9 w-9 items-center justify-center rounded-xl text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)] transition-colors cursor-pointer"
              >
                <Settings className="h-[17px] w-[17px]" />
                {hasUpdateBadge && (
                  <span
                    aria-hidden="true"
                    className="absolute top-1.5 right-1.5 h-2 w-2 rounded-full bg-[var(--accent)] ring-2 ring-[var(--bg-rail)]"
                  />
                )}
              </button>
            </Tooltip.Trigger>
            <Tooltip.Portal>
              <Tooltip.Content
                side="right"
                sideOffset={10}
                className="z-50 rounded-lg bg-[#1d1d1f] px-2.5 py-1 text-xs font-medium text-white shadow-md"
              >
                {hasUpdateBadge && updateStatus?.latest?.version
                  ? `偏好设置 · 发现新版本 v${updateStatus.latest.version}`
                  : '偏好设置'}
              </Tooltip.Content>
            </Tooltip.Portal>
          </Tooltip.Root>

          {/* 账号胶囊 Popover */}
          <Popover.Root open={accountOpen} onOpenChange={setAccountOpen}>
            <Popover.Trigger asChild>
              <button
                type="button"
                aria-label="账号连接管理"
                className="relative mt-1 rounded-full p-0.5 transition-transform hover:scale-105 cursor-pointer"
              >
                <ArchiveAvatar title={accountTitle} size="sm" shape="circle" />
                <span
                  className={cn(
                    'absolute right-0 bottom-0 h-2.5 w-2.5 rounded-full ring-2 ring-[var(--bg-rail)]',
                    connected ? 'bg-[var(--online)]' : 'bg-[var(--text-tertiary)]',
                  )}
                />
              </button>
            </Popover.Trigger>
            <Popover.Portal>
              <Popover.Content
                side="right"
                align="end"
                sideOffset={12}
                className="z-50 w-[270px] rounded-2xl border border-[var(--border-subtle)] bg-[var(--bg-elevated)] p-3.5 shadow-[var(--shadow-float)]"
              >
                <div className="flex items-center justify-between gap-2 pb-2.5 border-b border-[var(--border-hairline)]">
                  <div className="min-w-0">
                    <div className="truncate text-[13.5px] font-semibold text-[var(--text-primary)]">
                      {accountTitle}
                    </div>
                    <div className="flex items-center gap-1.5 text-[11.5px] text-[var(--text-secondary)]">
                      <span
                        className={cn(
                          'h-1.5 w-1.5 rounded-full',
                          connected ? 'bg-[var(--online)]' : 'bg-[var(--text-tertiary)]',
                        )}
                      />
                      <span>{connected ? (status?.demo ? '演示模式已连接' : '本机缓存已连接') : '未连接'}</span>
                    </div>
                  </div>
                  <button
                    type="button"
                    title="重新发现账号"
                    disabled={discovering}
                    onClick={() => void discover()}
                    className="rounded-lg p-1.5 text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] cursor-pointer"
                  >
                    <RefreshCw className={cn('h-3.5 w-3.5', discovering && 'animate-spin')} />
                  </button>
                </div>

                {accounts.length > 0 && (
                  <div className="my-2.5 flex flex-col gap-1">
                    {accounts.map(acc => (
                      <button
                        key={acc.id}
                        type="button"
                        onClick={async () => {
                          await selectAccount(acc.id);
                          if (!connected || status?.account_id !== acc.id) {
                            setAccountOpen(false);
                            await connect();
                          }
                        }}
                        className={cn(
                          'flex items-center justify-between rounded-lg px-2.5 py-1.5 text-left text-[12.5px] transition-colors cursor-pointer',
                          (status?.account_id || accountId) === acc.id
                            ? 'bg-[var(--accent-soft)] font-medium text-[var(--accent)]'
                            : 'text-[var(--text-primary)] hover:bg-[var(--bg-hover)]',
                        )}
                      >
                        <span className="truncate">{acc.title}</span>
                      </button>
                    ))}
                  </div>
                )}

                {connected && (
                  <button
                    type="button"
                    onClick={() => {
                      setAccountOpen(false);
                      void disconnect();
                    }}
                    className="mt-1 flex w-full items-center justify-center gap-1.5 rounded-xl bg-[var(--bg-subtle)] py-2 text-[12.5px] font-medium text-[#ff3b30] hover:bg-[#ff3b30]/10 transition-colors cursor-pointer"
                  >
                    <LogOut className="h-3.5 w-3.5" />
                    <span>断开当前连接</span>
                  </button>
                )}
              </Popover.Content>
            </Popover.Portal>
          </Popover.Root>
        </div>
      </nav>
    </Tooltip.Provider>
  );
}
