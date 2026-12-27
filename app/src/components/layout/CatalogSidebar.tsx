/**
 * 增强版虚拟滚动目录侧栏：
 * - 右边缘可丝滑拖拽调节宽度（220px–420px，双击恢复默认 286px）；
 * - 聊天模式支持「全部 / 单聊 / 群聊」胶囊筛选与「最近 / 条数 / 名称」排序；
 * - 批量模式严格实现「勾选与阅读核对分离」：点复选框勾选，点行主体即可在右侧预览内容；
 * - 明确提示筛选外的隐藏勾选数量，首次加载展示柔和骨架屏。
 */
import { useEffect, useRef, useState } from 'react';
import * as Popover from '@radix-ui/react-popover';
import { useVirtualizer } from '@tanstack/react-virtual';
import {
  ArrowUpDown,
  BookOpen,
  Check,
  CheckSquare,
  Command,
  Copy,
  Download,
  RefreshCw,
  Search,
  Square,
  X,
} from 'lucide-react';
import { buildBinaryMediaUrl } from '@/lib/api';
import { cn, formatShortDate } from '@/lib/utils';
import { useArchiveStore } from '@/store/useArchiveStore';
import type { ArchiveItem, ChatListKind, ChatListOrder } from '@/types/archive';
import { ArchiveAvatar } from '@/components/ui/ArchiveAvatar';
import { ContextMenu, type ContextMenuState } from '@/components/ui/ContextMenu';

const KIND_OPTIONS: { value: ChatListKind; label: string }[] = [
  { value: 'all', label: '全部' },
  { value: 'direct', label: '单聊' },
  { value: 'group', label: '群聊' },
];

const ORDER_OPTIONS: { value: ChatListOrder; label: string }[] = [
  { value: 'recent', label: '最近活跃' },
  { value: 'count', label: '消息最多' },
  { value: 'name', label: '名称排序' },
];

function SidebarSkeleton() {
  return (
    <div className="flex flex-col gap-1.5 px-2 pt-1">
      {Array.from({ length: 7 }, (_, idx) => (
        <div key={idx} className="flex items-center gap-2.5 rounded-xl px-2.5 py-2.5">
          <div className="media-shimmer h-10 w-10 shrink-0 rounded-[10px]" />
          <div className="flex flex-1 flex-col gap-2">
            <div className="media-shimmer h-3.5 w-2/3 rounded-md" />
            <div className="media-shimmer h-2.5 w-4/5 rounded-md" />
          </div>
        </div>
      ))}
    </div>
  );
}

export function CatalogSidebar({
  searchInputRef,
  onOpenBatchExport,
  onExportItem,
}: {
  searchInputRef: React.RefObject<HTMLInputElement | null>;
  onOpenBatchExport: () => void;
  onExportItem: (item: ArchiveItem) => void;
}) {
  const status = useArchiveStore(s => s.status);
  const domain = useArchiveStore(s => s.domain);
  const items = useArchiveStore(s => s.items);
  const total = useArchiveStore(s => s.total);
  const listQuery = useArchiveStore(s => s.listQuery);
  const chatKind = useArchiveStore(s => s.chatKind);
  const chatOrder = useArchiveStore(s => s.chatOrder);
  const listLoading = useArchiveStore(s => s.listLoading);
  const nextOffset = useArchiveStore(s => s.nextOffset);
  const currentItemId = useArchiveStore(s => s.currentItemId);
  const momentsRevision = useArchiveStore(s => s.momentsRevision);
  const chatRevision = useArchiveStore(s => s.chatRevision);
  const batchMode = useArchiveStore(s => s.batchMode);
  const selectedMap = useArchiveStore(s => s.selectedMap);
  const sidebarWidth = useArchiveStore(s => s.sidebarWidth);

  const searchList = useArchiveStore(s => s.searchList);
  const setChatKind = useArchiveStore(s => s.setChatKind);
  const setChatOrder = useArchiveStore(s => s.setChatOrder);
  const refreshList = useArchiveStore(s => s.refreshList);
  const loadMoreList = useArchiveStore(s => s.loadMoreList);
  const openItem = useArchiveStore(s => s.openItem);
  const toggleBatchMode = useArchiveStore(s => s.toggleBatchMode);
  const toggleSelect = useArchiveStore(s => s.toggleSelect);
  const selectAllVisible = useArchiveStore(s => s.selectAllVisible);
  const clearSelection = useArchiveStore(s => s.clearSelection);
  const setSidebarWidth = useArchiveStore(s => s.setSidebarWidth);
  const setCommandOpen = useArchiveStore(s => s.setCommandOpen);
  const showToast = useArchiveStore(s => s.showToast);

  const [input, setInput] = useState(listQuery);
  const [resizing, setResizing] = useState(false);
  const [orderOpen, setOrderOpen] = useState(false);
  const [contextMenu, setContextMenu] = useState<ContextMenuState | null>(null);
  const listRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    setInput(listQuery);
  }, [listQuery, domain]);

  useEffect(() => {
    const timer = setTimeout(() => {
      if (input !== listQuery) void searchList(input);
    }, 220);
    return () => clearTimeout(timer);
  }, [input, listQuery, searchList]);

  // 拖拽调整侧栏宽度
  useEffect(() => {
    if (!resizing) return;
    const onMove = (event: MouseEvent) => {
      // 左侧 IconRail 固定 58px
      setSidebarWidth(event.clientX - 58);
    };
    const onUp = () => setResizing(false);
    document.body.style.cursor = 'col-resize';
    document.body.style.userSelect = 'none';
    window.addEventListener('mousemove', onMove);
    window.addEventListener('mouseup', onUp);
    return () => {
      document.body.style.cursor = '';
      document.body.style.userSelect = '';
      window.removeEventListener('mousemove', onMove);
      window.removeEventListener('mouseup', onUp);
    };
  }, [resizing, setSidebarWidth]);

  const virtualizer = useVirtualizer({
    count: items.length,
    getScrollElement: () => listRef.current,
    estimateSize: () => 64,
    overscan: 8,
    getItemKey: index => items[index]?.id || index,
  });

  const selectedIds = Object.keys(selectedMap);
  const selectedCount = selectedIds.length;
  const visibleIdSet = new Set(items.map(i => i.id));
  const hiddenSelectedCount = selectedIds.filter(id => !visibleIdSet.has(id)).length;
  const isChat = domain === 'chat';

  function avatarUrlFor(item: ArchiveItem): string {
    if (!status?.connected) return '';
    if (isChat) {
      if (!chatRevision || !item.username) return '';
      return buildBinaryMediaUrl('chat-avatar', {
        account_id: status.account_id,
        source_generation: status.source_generation,
        cache_revision: chatRevision,
        conversation_id: item.id,
        source_username: item.username,
      });
    }
    const assetId = item.moments_avatar?.asset_id || item.avatar_asset_id;
    if (!momentsRevision || !assetId) return '';
    return buildBinaryMediaUrl('moments-asset', {
      account_id: status.account_id,
      source_generation: status.source_generation,
      preview_revision: momentsRevision,
      album_id: item.id,
      asset_id: assetId,
    });
  }

  function subtitleFor(item: ArchiveItem): string {
    if (item.preview) return item.preview;
    if (item.subtitle) return item.subtitle;
    if (!isChat) return `${item.counts?.posts ?? 0} 条动态`;
    return item.counts_exact === false
      ? '消息数按需读取'
      : `${item.message_count ?? item.counts?.messages ?? 0} 条消息`;
  }

  return (
    <aside
      style={{ width: `${sidebarWidth}px` }}
      className="relative flex h-full shrink-0 flex-col border-r border-[var(--border-hairline)] bg-[var(--bg-sidebar)] select-none"
    >
      {/* 顶部标题与操作按钮 */}
      <div className="flex h-[54px] shrink-0 items-center justify-between px-4">
        <div className="flex items-baseline gap-2 min-w-0">
          <h1 className="truncate text-[16px] font-semibold tracking-tight text-[var(--text-primary)]">
            {isChat ? '聊天记录' : '朋友圈'}
          </h1>
          <span className="text-[12px] text-[var(--text-tertiary)] tabular-nums">{total}</span>
        </div>

        <div className="flex items-center gap-1">
          <button
            type="button"
            title="全局命令面板 (Ctrl+K)"
            onClick={() => setCommandOpen(true)}
            className="flex h-7 w-7 items-center justify-center rounded-lg text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)] transition-colors cursor-pointer"
          >
            <Command className="h-3.5 w-3.5" />
          </button>
          <button
            type="button"
            title={batchMode ? '退出批量勾选' : '批量勾选导出'}
            onClick={() => toggleBatchMode()}
            className={cn(
              'flex h-7 w-7 items-center justify-center rounded-lg transition-colors cursor-pointer',
              batchMode
                ? 'bg-[var(--accent-soft)] text-[var(--accent)]'
                : 'text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)]',
            )}
          >
            {batchMode ? <CheckSquare className="h-4 w-4" /> : <Square className="h-4 w-4" />}
          </button>
          <button
            type="button"
            title="刷新目录"
            disabled={listLoading}
            onClick={() => void refreshList()}
            className="flex h-7 w-7 items-center justify-center rounded-lg text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)] transition-colors cursor-pointer disabled:opacity-40"
          >
            <RefreshCw className={cn('h-3.5 w-3.5', listLoading && 'animate-spin')} />
          </button>
        </div>
      </div>

      {/* 极简搜索框 */}
      <div className="px-3 pb-2">
        <div className="relative">
          <Search className="pointer-events-none absolute top-1/2 left-2.5 h-3.5 w-3.5 -translate-y-1/2 text-[var(--text-tertiary)]" />
          <input
            ref={searchInputRef}
            type="text"
            value={input}
            onChange={e => setInput(e.target.value)}
            placeholder={isChat ? '过滤会话…' : '过滤好友相册…'}
            className="h-8 w-full rounded-[9px] bg-[var(--bg-subtle)] pl-8 pr-7 text-[13px] text-[var(--text-primary)] placeholder:text-[var(--text-tertiary)] outline-none focus:ring-2 focus:ring-[var(--accent)]/30 transition-shadow"
          />
          {input && (
            <button
              type="button"
              aria-label="清空搜索"
              onClick={() => setInput('')}
              className="absolute top-1/2 right-2 -translate-y-1/2 rounded-full p-0.5 text-[var(--text-tertiary)] hover:text-[var(--text-primary)] cursor-pointer"
            >
              <X className="h-3.5 w-3.5" />
            </button>
          )}
        </div>
      </div>

      {/* 聊天模式专属：单聊/群聊筛选与排序条 */}
      {isChat && (
        <div className="flex items-center justify-between gap-2 px-3 pb-2">
          <div className="inline-flex items-center gap-0.5 rounded-lg bg-[var(--bg-subtle)] p-0.5">
            {KIND_OPTIONS.map(opt => (
              <button
                key={opt.value}
                type="button"
                onClick={() => void setChatKind(opt.value)}
                className={cn(
                  'rounded-md px-2 py-0.5 text-[11.5px] font-medium transition-colors cursor-pointer',
                  chatKind === opt.value
                    ? 'bg-[var(--bg-elevated)] text-[var(--text-primary)] shadow-[0_1px_2px_rgba(0,0,0,0.06)]'
                    : 'text-[var(--text-secondary)] hover:text-[var(--text-primary)]',
                )}
              >
                {opt.label}
              </button>
            ))}
          </div>

          <Popover.Root open={orderOpen} onOpenChange={setOrderOpen}>
            <Popover.Trigger asChild>
              <button
                type="button"
                title="排序方式"
                className="inline-flex items-center gap-1 rounded-lg px-2 py-1 text-[11.5px] text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)] transition-colors cursor-pointer"
              >
                <ArrowUpDown className="h-3 w-3" />
                <span>{ORDER_OPTIONS.find(o => o.value === chatOrder)?.label}</span>
              </button>
            </Popover.Trigger>
            <Popover.Portal>
              <Popover.Content
                align="end"
                sideOffset={6}
                className="z-40 w-32 rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-elevated)] p-1 shadow-[var(--shadow-float)]"
              >
                {ORDER_OPTIONS.map(opt => (
                  <button
                    key={opt.value}
                    type="button"
                    onClick={() => {
                      setOrderOpen(false);
                      void setChatOrder(opt.value);
                    }}
                    className={cn(
                      'flex w-full items-center justify-between rounded-lg px-2.5 py-1.5 text-[12px] transition-colors cursor-pointer',
                      chatOrder === opt.value
                        ? 'bg-[var(--accent-soft)] font-medium text-[var(--accent)]'
                        : 'text-[var(--text-primary)] hover:bg-[var(--bg-hover)]',
                    )}
                  >
                    <span>{opt.label}</span>
                    {chatOrder === opt.value && <Check className="h-3 w-3" />}
                  </button>
                ))}
              </Popover.Content>
            </Popover.Portal>
          </Popover.Root>
        </div>
      )}

      {/* 批量勾选条（区分可见与隐藏已选，提示阅读与勾选独立） */}
      {(batchMode || selectedCount > 0) && (
        <div className="mx-3 mb-2 rounded-xl bg-[var(--accent-soft)] px-3 py-2 text-[12px]">
          <div className="flex items-center justify-between gap-2">
            <span className="font-medium text-[var(--accent)] tabular-nums">已勾选 {selectedCount} 项</span>
            <div className="flex items-center gap-2">
              {batchMode && (
                <button
                  type="button"
                  onClick={selectAllVisible}
                  className="text-[var(--text-secondary)] hover:text-[var(--text-primary)] cursor-pointer"
                >
                  全选当前
                </button>
              )}
              {selectedCount > 0 && (
                <>
                  <button
                    type="button"
                    onClick={clearSelection}
                    className="text-[var(--text-secondary)] hover:text-[var(--text-primary)] cursor-pointer"
                  >
                    清空
                  </button>
                  <button
                    type="button"
                    onClick={onOpenBatchExport}
                    className="inline-flex items-center gap-1 rounded-md bg-[var(--accent)] px-2 py-0.5 font-medium text-white hover:opacity-90 cursor-pointer"
                  >
                    <Download className="h-3 w-3" />
                    <span>导出</span>
                  </button>
                </>
              )}
            </div>
          </div>
          {hiddenSelectedCount > 0 ? (
            <p className="mt-1 text-[11px] text-[var(--text-secondary)]">
              其中 {hiddenSelectedCount} 项不在当前筛选列表，导出时仍会包含。
            </p>
          ) : batchMode ? (
            <p className="mt-1 text-[11px] text-[var(--text-secondary)]">
              点复选框勾选，点行本身可在右侧核对内容。
            </p>
          ) : null}
        </div>
      )}

      {/* 虚拟滚动目录列表 */}
      <div
        ref={listRef}
        onScroll={e => {
          const el = e.currentTarget;
          if (nextOffset !== null && !listLoading && el.scrollHeight - el.scrollTop - el.clientHeight < 120) {
            void loadMoreList();
          }
        }}
        className="flex-1 overflow-y-auto px-2 pb-4"
      >
        {items.length === 0 ? (
          listLoading ? (
            <SidebarSkeleton />
          ) : (
            <div className="flex flex-col items-center justify-center py-16 text-center text-[13px] text-[var(--text-tertiary)]">
              <span>{listQuery ? '没有匹配项' : '暂无可显示条目'}</span>
              {listQuery && (
                <button
                  type="button"
                  onClick={() => setInput('')}
                  className="mt-2 text-[12px] font-medium text-[var(--accent)] hover:underline cursor-pointer"
                >
                  清除列表筛选
                </button>
              )}
            </div>
          )
        ) : (
          <div style={{ height: `${virtualizer.getTotalSize()}px`, position: 'relative', width: '100%' }}>
            {virtualizer.getVirtualItems().map(vRow => {
              const item = items[vRow.index];
              if (!item) return null;
              const title = typeof item.title === 'string' && item.title ? item.title : '未命名项目';
              const active = item.id === currentItemId;
              const checked = !!selectedMap[item.id];
              const dateText = formatShortDate(item.last_time ?? item.timestamp);

              return (
                <div
                  key={vRow.key}
                  style={{
                    position: 'absolute',
                    top: 0,
                    left: 0,
                    width: '100%',
                    height: `${vRow.size}px`,
                    transform: `translateY(${vRow.start}px)`,
                  }}
                  className="py-[2px]"
                >
                  <div
                    role="button"
                    tabIndex={0}
                    onClick={() => void openItem(item.id)}
                    onContextMenu={e => {
                      e.preventDefault();
                      setContextMenu({
                        x: e.clientX,
                        y: e.clientY,
                        items: [
                          {
                            id: 'open',
                            label: isChat ? '打开此会话' : '阅读此相册',
                            icon: <BookOpen className="h-3.5 w-3.5" />,
                            onSelect: () => void openItem(item.id),
                          },
                          {
                            id: 'export',
                            label: '单独导出此项',
                            icon: <Download className="h-3.5 w-3.5" />,
                            onSelect: () => onExportItem(item),
                          },
                          {
                            id: 'toggle',
                            label: checked ? '取消批量勾选' : '加入批量勾选',
                            icon: checked ? <Square className="h-3.5 w-3.5" /> : <CheckSquare className="h-3.5 w-3.5" />,
                            dividerBefore: true,
                            onSelect: () => {
                              if (!batchMode) toggleBatchMode(true);
                              toggleSelect(item);
                            },
                          },
                          {
                            id: 'copy',
                            label: '复制名称',
                            icon: <Copy className="h-3.5 w-3.5" />,
                            onSelect: () => {
                              void navigator.clipboard?.writeText(item.title).then(() => showToast('已复制名称'));
                            },
                          },
                        ],
                      });
                    }}
                    onKeyDown={e => {
                      if (e.key === 'Enter' || e.key === ' ') {
                        e.preventDefault();
                        void openItem(item.id);
                      }
                    }}
                    className={cn(
                      'group flex h-full items-center gap-2.5 rounded-xl px-2.5 transition-colors duration-100 cursor-pointer outline-none',
                      active ? 'bg-[var(--bg-active)]' : 'hover:bg-[var(--bg-hover)]',
                    )}
                  >
                    {batchMode && (
                      <button
                        type="button"
                        aria-label={`勾选 ${item.title}`}
                        aria-pressed={checked}
                        onClick={e => {
                          e.stopPropagation();
                          toggleSelect(item);
                        }}
                        className={cn(
                          'flex h-[18px] w-[18px] shrink-0 items-center justify-center rounded-[5px] border transition-colors cursor-pointer',
                          checked
                            ? 'border-[var(--accent)] bg-[var(--accent)] text-white'
                            : 'border-[var(--border-subtle)] bg-[var(--bg-canvas)] hover:border-[var(--accent)]',
                        )}
                      >
                        {checked && <Check className="h-3 w-3 stroke-[3]" />}
                      </button>
                    )}

                    <ArchiveAvatar src={avatarUrlFor(item)} title={title} size="md" />

                    <div className="min-w-0 flex-1">
                      <div className="flex items-baseline justify-between gap-2">
                        <span className="truncate text-[13.5px] font-medium text-[var(--text-primary)]">
                          {title}
                        </span>
                        {dateText && (
                          <span className="shrink-0 text-[11px] text-[var(--text-tertiary)] tabular-nums">
                            {dateText}
                          </span>
                        )}
                      </div>
                      <p className="mt-0.5 truncate text-[12px] text-[var(--text-secondary)]">
                        {subtitleFor(item)}
                      </p>
                    </div>
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </div>

      {/* 右边缘隐形拖拽调宽手柄 */}
      <div
        role="separator"
        aria-orientation="vertical"
        aria-label="调整侧栏宽度"
        title="拖动调整宽度，双击恢复默认"
        onMouseDown={() => setResizing(true)}
        onDoubleClick={() => setSidebarWidth(286)}
        className={cn(
          'absolute top-0 -right-[3px] bottom-0 z-30 w-[6px] cursor-col-resize transition-colors',
          resizing ? 'bg-[var(--accent)]/60' : 'hover:bg-[var(--accent)]/35',
        )}
      />
      <ContextMenu menu={contextMenu} onClose={() => setContextMenu(null)} />
    </aside>
  );
}
