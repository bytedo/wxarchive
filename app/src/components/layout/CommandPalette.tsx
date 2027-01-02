/**
 * Apple Spotlight / Cult UI 风格全局命令面板（Ctrl+K / Cmd+K）：
 * - 实时模糊检索当前账号下的相册或会话，键盘方向键 + 回车秒跳；
 * - 内置常用动作（切换域、切换主题、导出当前、批量模式、刷新、设置、断开连接）。
 */
import { useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { AnimatePresence, motion } from 'motion/react';
import {
  Camera,
  CheckSquare,
  CornerDownLeft,
  Download,
  LayoutGrid,
  LogOut,
  MessageSquare,
  Moon,
  RefreshCw,
  Search,
  Settings,
  Sparkles,
  Sun,
} from 'lucide-react';
import { cn } from '@/lib/utils';
import { useArchiveStore } from '@/store/useArchiveStore';

interface PaletteAction {
  id: string;
  group: 'jump' | 'action';
  title: string;
  subtitle?: string;
  icon: ReactNode;
  shortcut?: string;
  run: () => void;
}

export function CommandPalette({
  isDark,
  onToggleTheme,
  onOpenSettings,
  onOpenExport,
  onSelectOverview,
}: {
  isDark: boolean;
  onToggleTheme: () => void;
  onOpenSettings: () => void;
  onOpenExport: () => void;
  onSelectOverview: () => void;
}) {
  const open = useArchiveStore(s => s.commandOpen);
  const setOpen = useArchiveStore(s => s.setCommandOpen);
  const status = useArchiveStore(s => s.status);
  const domain = useArchiveStore(s => s.domain);
  const items = useArchiveStore(s => s.items);
  const currentItemId = useArchiveStore(s => s.currentItemId);
  const batchMode = useArchiveStore(s => s.batchMode);

  const setDomain = useArchiveStore(s => s.setDomain);
  const openItem = useArchiveStore(s => s.openItem);
  const toggleBatchMode = useArchiveStore(s => s.toggleBatchMode);
  const refreshList = useArchiveStore(s => s.refreshList);
  const checkForUpdates = useArchiveStore(s => s.checkForUpdates);
  const disconnect = useArchiveStore(s => s.disconnect);

  const [query, setQuery] = useState('');
  const [selectedIndex, setSelectedIndex] = useState(0);
  const inputRef = useRef<HTMLInputElement>(null);

  const connected = !!status?.connected;

  useEffect(() => {
    if (open) {
      setQuery('');
      setSelectedIndex(0);
      requestAnimationFrame(() => inputRef.current?.focus());
    }
  }, [open]);

  const actions = useMemo<PaletteAction[]>(() => {
    const keyword = query.trim().toLowerCase();
    const list: PaletteAction[] = [];

    if (connected) {
      const matchedItems = items
        .filter(item => {
          const title = typeof item.title === 'string' ? item.title.toLowerCase() : '';
          const sub = typeof item.subtitle === 'string' ? item.subtitle.toLowerCase() : '';
          return !keyword || title.includes(keyword) || sub.includes(keyword);
        })
        .slice(0, 8);

      for (const item of matchedItems) {
        list.push({
          id: `item:${item.id}`,
          group: 'jump',
          title: item.title,
          subtitle: domain === 'chat' ? (item.preview || `${item.message_count ?? 0} 条消息`) : `${item.counts?.posts ?? 0} 条动态`,
          icon: domain === 'chat' ? <MessageSquare className="h-4 w-4 text-[var(--text-secondary)]" /> : <Camera className="h-4 w-4 text-[var(--text-secondary)]" />,
          run: () => void openItem(item.id),
        });
      }
    }

    const builtIn: PaletteAction[] = [
      ...(connected
        ? [
            {
              id: 'switch-moments',
              group: 'action' as const,
              title: '切换到朋友圈相册',
              subtitle: '按好友时间线阅读文字与照片',
              icon: <Camera className="h-4 w-4" />,
              shortcut: '1',
              run: () => void setDomain('moments'),
            },
            {
              id: 'switch-chat',
              group: 'action' as const,
              title: '切换到聊天记录',
              subtitle: '按会话检索消息与导出多格式归档',
              icon: <MessageSquare className="h-4 w-4" />,
              shortcut: '2',
              run: () => void setDomain('chat'),
            },
            {
              id: 'switch-overview',
              group: 'action' as const,
              title: '打开数据概览页',
              subtitle: '查看朋友圈与聊天排行及月度统计',
              icon: <LayoutGrid className="h-4 w-4" />,
              shortcut: '3',
              run: onSelectOverview,
            },
            ...(currentItemId
              ? [
                  {
                    id: 'export-current',
                    group: 'action' as const,
                    title: domain === 'chat' ? '导出当前聊天会话' : '导出当前朋友圈相册',
                    subtitle: '打开归档保存确认窗口',
                    icon: <Download className="h-4 w-4" />,
                    run: onOpenExport,
                  },
                ]
              : []),
            {
              id: 'toggle-batch',
              group: 'action' as const,
              title: batchMode ? '退出批量勾选模式' : '开启批量勾选模式',
              subtitle: '同时勾选多个相册或会话进行批量导出',
              icon: <CheckSquare className="h-4 w-4" />,
              run: () => toggleBatchMode(),
            },
            {
              id: 'refresh-list',
              group: 'action' as const,
              title: '刷新当前内容目录',
              subtitle: '重新读取本机缓存列表',
              icon: <RefreshCw className="h-4 w-4" />,
              run: () => void refreshList(),
            },
          ]
        : []),
      {
        id: 'toggle-theme',
        group: 'action',
        title: isDark ? '切换为浅色外观' : '切换为深色外观',
        subtitle: '即时切换浅白纸感 / 石墨深色主题',
        icon: isDark ? <Sun className="h-4 w-4" /> : <Moon className="h-4 w-4" />,
        run: onToggleTheme,
      },
      {
        id: 'open-settings',
        group: 'action',
        title: '打开偏好设置',
        subtitle: '外观、动效强度、热更新与默认导出目录',
        icon: <Settings className="h-4 w-4" />,
        shortcut: ',',
        run: onOpenSettings,
      },
      {
        id: 'check-updates',
        group: 'action',
        title: '检查软件更新',
        subtitle: '从 GitHub Release 检查新版本并支持秒级热更新',
        icon: <Sparkles className="h-4 w-4 text-[var(--accent)]" />,
        run: () => void checkForUpdates(true, false),
      },
      ...(connected
        ? [
            {
              id: 'disconnect',
              group: 'action' as const,
              title: '断开当前微信连接',
              subtitle: '释放本次临时索引并返回账号欢迎页',
              icon: <LogOut className="h-4 w-4 text-[#ff3b30]" />,
              run: () => void disconnect(),
            },
          ]
        : []),
    ];

    for (const act of builtIn) {
      if (!keyword || act.title.toLowerCase().includes(keyword) || (act.subtitle || '').toLowerCase().includes(keyword)) {
        list.push(act);
      }
    }
    return list;
  }, [
    query,
    connected,
    items,
    domain,
    currentItemId,
    batchMode,
    isDark,
    openItem,
    setDomain,
    onOpenExport,
    toggleBatchMode,
    refreshList,
    onToggleTheme,
    onOpenSettings,
    onSelectOverview,
    checkForUpdates,
    disconnect,
  ]);

  useEffect(() => {
    setSelectedIndex(0);
  }, [query, actions.length]);

  function execute(action: PaletteAction | undefined) {
    if (!action) return;
    setOpen(false);
    action.run();
  }

  return (
    <AnimatePresence>
      {open && (
        <motion.div
          key="command-palette-backdrop"
          initial={{ opacity: 0 }}
          animate={{ opacity: 1 }}
          exit={{ opacity: 0 }}
          transition={{ duration: 0.16 }}
          onClick={() => setOpen(false)}
          className="fixed inset-0 z-[70] flex items-start justify-center bg-black/28 pt-[13vh] px-4 backdrop-blur-[4px]"
        >
          <motion.div
            initial={{ opacity: 0, scale: 0.96, y: -8 }}
            animate={{ opacity: 1, scale: 1, y: 0 }}
            exit={{ opacity: 0, scale: 0.97, y: -6 }}
            transition={{ type: 'spring', stiffness: 480, damping: 34 }}
            onClick={e => e.stopPropagation()}
            onKeyDown={e => {
              if (e.key === 'Escape') {
                e.preventDefault();
                setOpen(false);
              } else if (e.key === 'ArrowDown') {
                e.preventDefault();
                setSelectedIndex(i => (actions.length ? (i + 1) % actions.length : 0));
              } else if (e.key === 'ArrowUp') {
                e.preventDefault();
                setSelectedIndex(i => (actions.length ? (i - 1 + actions.length) % actions.length : 0));
              } else if (e.key === 'Enter') {
                e.preventDefault();
                execute(actions[selectedIndex]);
              }
            }}
            className="w-full max-w-[540px] overflow-hidden rounded-2xl border border-[var(--border-subtle)] bg-[var(--bg-elevated)] shadow-[var(--shadow-float)]"
          >
            {/* 顶部搜索输入 */}
            <div className="flex items-center gap-3 border-b border-[var(--border-hairline)] px-4 py-3">
              <Search className="h-4 w-4 shrink-0 text-[var(--text-tertiary)]" />
              <input
                ref={inputRef}
                type="text"
                value={query}
                onChange={e => setQuery(e.target.value)}
                placeholder="快速跳转相册、会话，或输入快捷操作…"
                className="flex-1 bg-transparent text-[14.5px] text-[var(--text-primary)] placeholder:text-[var(--text-tertiary)] outline-none"
              />
              <kbd className="rounded-md border border-[var(--border-subtle)] bg-[var(--bg-subtle)] px-1.5 py-0.5 text-[11px] font-medium text-[var(--text-tertiary)]">
                ESC
              </kbd>
            </div>

            {/* 候选项列表 */}
            <div className="max-h-[340px] overflow-y-auto p-2">
              {actions.length === 0 ? (
                <div className="py-10 text-center text-[13px] text-[var(--text-tertiary)]">
                  没有匹配「{query}」的相册、会话或操作
                </div>
              ) : (
                <div className="flex flex-col gap-0.5">
                  {actions.map((action, idx) => {
                    const active = idx === selectedIndex;
                    const prevGroup = idx > 0 ? actions[idx - 1].group : null;
                    return (
                      <div key={action.id}>
                        {prevGroup !== action.group && (
                          <div className="px-2.5 pb-1 pt-2 text-[11px] font-medium text-[var(--text-tertiary)]">
                            {action.group === 'jump' ? (domain === 'chat' ? '快速跳转会话' : '快速跳转相册') : '快捷操作'}
                          </div>
                        )}
                        <button
                          type="button"
                          onMouseEnter={() => setSelectedIndex(idx)}
                          onClick={() => execute(action)}
                          className={cn(
                            'flex w-full items-center gap-3 rounded-xl px-3 py-2 text-left transition-colors cursor-pointer',
                            active ? 'bg-[var(--accent-soft)] text-[var(--text-primary)]' : 'text-[var(--text-primary)] hover:bg-[var(--bg-hover)]',
                          )}
                        >
                          <span className="flex h-7 w-7 shrink-0 items-center justify-center rounded-lg bg-[var(--bg-subtle)] text-[var(--text-secondary)]">
                            {action.icon}
                          </span>
                          <div className="min-w-0 flex-1">
                            <div className="truncate text-[13.5px] font-medium">{action.title}</div>
                            {action.subtitle && (
                              <div className="truncate text-[11.5px] text-[var(--text-tertiary)]">{action.subtitle}</div>
                            )}
                          </div>
                          {active && <CornerDownLeft className="h-3.5 w-3.5 shrink-0 text-[var(--accent)]" />}
                        </button>
                      </div>
                    );
                  })}
                </div>
              )}
            </div>

            {/* 底部键位提示 */}
            <div className="flex items-center justify-between border-t border-[var(--border-hairline)] bg-[var(--bg-sidebar)] px-4 py-2 text-[11.5px] text-[var(--text-tertiary)]">
              <div className="flex items-center gap-3">
                <span>↑↓ 选择</span>
                <span>↵ 打开 / 执行</span>
              </div>
              <span>⌘ / Ctrl + K</span>
            </div>
          </motion.div>
        </motion.div>
      )}
    </AnimatePresence>
  );
}
