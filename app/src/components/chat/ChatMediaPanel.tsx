/**
 * 聊天记录右侧「图片与视频」画廊面板：
 * - 按时间倒序展示当前会话中的全部图片与视频（支持「全部 / 图片 / 视频」筛选与年月分组）；
 * - 点击任意图片或视频直接跳转到左侧聊天记录中的对应位置并高亮居中；
 * - 悬停右上角微按钮可快捷在灯箱中查看原图（图片）或调用系统播放器打开本机视频文件（视频）。
 */
import { useMemo } from 'react';
import { motion } from 'motion/react';
import {
  Film,
  FolderOpen,
  Image as ImageIcon,
  Images,
  Loader2,
  Maximize2,
  Play,
  X,
} from 'lucide-react';
import { buildBinaryMediaUrl } from '@/lib/api';
import { cn, formatClock, formatShortDate } from '@/lib/utils';
import { useArchiveStore } from '@/store/useArchiveStore';
import type { ChatMediaFilterKind, ChatMediaGalleryItem } from '@/types/archive';
import { MediaImage } from '@/components/motion/MediaImage';

function formatDuration(durationMs: number): string {
  if (!durationMs || durationMs <= 0) return '';
  const totalSec = Math.max(1, Math.round(durationMs / 1000));
  const mins = Math.floor(totalSec / 60);
  const secs = totalSec % 60;
  return `${mins}:${String(secs).padStart(2, '0')}`;
}

function monthHeading(item: ChatMediaGalleryItem): string {
  if (item.date && /^\d{4}-\d{2}/.test(item.date)) {
    const [year, month] = item.date.split('-');
    return `${year} 年 ${Number(month)} 月`;
  }
  return '时间未知';
}

export function ChatMediaPanel() {
  const status = useArchiveStore(s => s.status);
  const conversation = useArchiveStore(s => s.activeConversation);
  const cacheRevision = useArchiveStore(s => s.chatRevision);
  const kind = useArchiveStore(s => s.chatMediaKind);
  const items = useArchiveStore(s => s.chatMediaItems);
  const total = useArchiveStore(s => s.chatMediaTotal);
  const imageCount = useArchiveStore(s => s.chatMediaImageCount);
  const videoCount = useArchiveStore(s => s.chatMediaVideoCount);
  const nextOffset = useArchiveStore(s => s.chatMediaNextOffset);
  const loading = useArchiveStore(s => s.chatMediaLoading);
  const activeId = useArchiveStore(s => s.chatMediaActiveId);

  const togglePanel = useArchiveStore(s => s.toggleChatMediaPanel);
  const setKind = useArchiveStore(s => s.setChatMediaKind);
  const loadMore = useArchiveStore(s => s.loadChatMediaList);
  const jumpToMedia = useArchiveStore(s => s.jumpToChatMediaMessage);
  const openLightbox = useArchiveStore(s => s.openLightbox);
  const openChatMediaFile = useArchiveStore(s => s.openChatMediaFile);

  const accountId = status?.account_id || '';
  const generation = status?.source_generation || 0;

  // 按年月对媒体列表分组，保持时间倒序
  const groups = useMemo(() => {
    const result: { label: string; items: ChatMediaGalleryItem[] }[] = [];
    for (const item of items) {
      const label = monthHeading(item);
      const last = result.at(-1);
      if (last && last.label === label) {
        last.items.push(item);
      } else {
        result.push({ label, items: [item] });
      }
    }
    return result;
  }, [items]);

  if (!conversation) return null;

  const buildImageUrl = (msgId: string, full = false) =>
    buildBinaryMediaUrl('chat-media', {
      account_id: accountId,
      source_generation: generation,
      cache_revision: cacheRevision,
      conversation_id: conversation.id,
      message_id: msgId,
      full: full ? 1 : undefined,
    });

  const openImageInLightbox = (targetMsgId: string) => {
    const imageItems = items.filter(i => i.media_kind === 'image');
    const gallery = imageItems.map(i => ({
      id: i.message_id,
      url: buildImageUrl(i.message_id, true),
      thumbUrl: buildImageUrl(i.message_id, false),
      title: `${i.sender_display_name} · ${formatShortDate(i.time)} ${formatClock(i.time)}`,
    }));
    const startIdx = Math.max(0, gallery.findIndex(g => g.id === targetMsgId));
    openLightbox(
      gallery.map(({ url, thumbUrl, title }) => ({ url, thumbUrl, title })),
      startIdx,
    );
  };

  const tabs: { id: ChatMediaFilterKind; label: string; count: number }[] = [
    { id: 'all', label: '全部', count: imageCount + videoCount },
    { id: 'image', label: '图片', count: imageCount },
    { id: 'video', label: '视频', count: videoCount },
  ];

  return (
    <motion.aside
      initial={{ width: 0, opacity: 0 }}
      animate={{ width: 340, opacity: 1 }}
      exit={{ width: 0, opacity: 0 }}
      transition={{ duration: 0.22, ease: [0.22, 1, 0.36, 1] }}
      className="flex h-full shrink-0 flex-col overflow-hidden border-l border-[var(--border-hairline)] bg-[var(--bg-sidebar)] select-none"
    >
      <div className="flex w-[340px] flex-1 flex-col min-h-0">
        {/* 面板头部 */}
        <div className="flex items-center justify-between gap-2 border-b border-[var(--border-hairline)] px-4 py-3">
          <div className="flex items-center gap-2 min-w-0">
            <Images className="h-4 w-4 shrink-0 text-[var(--accent)]" />
            <h3 className="truncate text-[13.5px] font-semibold text-[var(--text-primary)]">图片与视频</h3>
            <span className="text-[11.5px] text-[var(--text-tertiary)] tabular-nums">{total}</span>
          </div>
          <button
            type="button"
            aria-label="关闭图片与视频面板"
            onClick={() => void togglePanel(false)}
            className="flex h-7 w-7 items-center justify-center rounded-lg text-[var(--text-tertiary)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)] transition-colors cursor-pointer"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        {/* 全部 / 图片 / 视频 筛选胶囊 */}
        <div className="flex items-center gap-1 border-b border-[var(--border-hairline)] px-3.5 py-2">
          {tabs.map(tab => {
            const active = kind === tab.id;
            return (
              <button
                key={tab.id}
                type="button"
                onClick={() => void setKind(tab.id)}
                className={cn(
                  'inline-flex flex-1 items-center justify-center gap-1 rounded-lg py-1.5 text-[12px] font-medium transition-colors cursor-pointer',
                  active
                    ? 'bg-[var(--bg-elevated)] text-[var(--text-primary)] shadow-[var(--shadow-soft)]'
                    : 'text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)]',
                )}
              >
                <span>{tab.label}</span>
                <span className="text-[11px] text-[var(--text-tertiary)] tabular-nums">{tab.count}</span>
              </button>
            );
          })}
        </div>

        {/* 引导说明 */}
        <div className="border-b border-[var(--border-hairline)] bg-[var(--bg-subtle)]/50 px-3.5 py-1.5 text-[11.5px] text-[var(--text-tertiary)]">
          点击任意图片或视频，立即定位至聊天记录对应位置
        </div>

        {/* 年月分组三列画廊网格 */}
        <div
          onScroll={e => {
            const el = e.currentTarget;
            if (nextOffset !== null && !loading && el.scrollHeight - el.scrollTop - el.clientHeight < 240) {
              void loadMore(kind, true);
            }
          }}
          className="flex-1 overflow-y-auto px-3 py-3"
        >
          {loading && items.length === 0 ? (
            <div className="grid grid-cols-3 gap-1.5">
              {Array.from({ length: 12 }, (_, idx) => (
                <div key={idx} className="media-shimmer aspect-square rounded-lg" />
              ))}
            </div>
          ) : items.length === 0 ? (
            <div className="flex flex-col items-center justify-center py-20 text-center text-[var(--text-tertiary)]">
              {kind === 'video' ? (
                <Film className="h-8 w-8 opacity-35" />
              ) : (
                <ImageIcon className="h-8 w-8 opacity-35" />
              )}
              <p className="mt-2.5 text-[13px] font-medium text-[var(--text-secondary)]">
                {kind === 'image'
                  ? '该会话暂无图片记录'
                  : kind === 'video'
                    ? '该会话暂无视频记录'
                    : '该会话暂无图片或视频'}
              </p>
            </div>
          ) : (
            <div className="space-y-4 pb-4">
              {groups.map(group => (
                <section key={group.label}>
                  <div className="sticky top-0 z-10 mb-2 bg-[var(--bg-sidebar)]/92 py-1 text-[11.5px] font-medium text-[var(--text-tertiary)] backdrop-blur-sm tabular-nums">
                    {group.label}
                  </div>
                  <div className="grid grid-cols-3 gap-1.5">
                    {group.items.map(item => {
                      const isActive = activeId === item.message_id;
                      const isVideo = item.media_kind === 'video';
                      const durationText = formatDuration(item.duration_ms);
                      const titleHint = `点击定位至聊天记录 · ${item.sender_display_name}（${formatShortDate(item.time)} ${formatClock(item.time)}）`;

                      if (isVideo) {
                        return (
                          <div
                            key={item.message_id}
                            role="button"
                            tabIndex={0}
                            title={titleHint}
                            onClick={() => void jumpToMedia(item.message_id)}
                            onKeyDown={e => {
                              if (e.key === 'Enter' || e.key === ' ') {
                                e.preventDefault();
                                void jumpToMedia(item.message_id);
                              }
                            }}
                            className={cn(
                              'group relative flex aspect-square flex-col items-center justify-center overflow-hidden rounded-lg border border-[var(--border-hairline)] bg-gradient-to-br from-[#272a30] to-[#17191d] text-white transition-all hover:opacity-95 cursor-pointer',
                              isActive && 'ring-2 ring-[var(--accent)] ring-offset-1 ring-offset-[var(--bg-sidebar)]',
                            )}
                          >
                            <span className="flex h-8 w-8 items-center justify-center rounded-full bg-white/16 backdrop-blur-sm transition-transform group-hover:scale-105">
                              <Play className="h-3.5 w-3.5 translate-x-[1px] fill-current" />
                            </span>

                            <div className="pointer-events-none absolute inset-x-1.5 bottom-1 flex items-center justify-between gap-1 text-[10px] text-white/85 tabular-nums">
                              <span className="truncate">{formatShortDate(item.time)}</span>
                              {durationText && <span className="shrink-0 font-medium">{durationText}</span>}
                            </div>

                            {/* 右上角快捷打开本机视频文件 */}
                            <button
                              type="button"
                              title="用系统播放器打开本机视频"
                              aria-label="打开本机视频"
                              onClick={e => {
                                e.stopPropagation();
                                void openChatMediaFile(item.message_id);
                              }}
                              className="absolute top-1 right-1 flex h-6 w-6 items-center justify-center rounded-md bg-black/55 text-white opacity-0 transition-opacity group-hover:opacity-100 hover:bg-black/75 cursor-pointer"
                            >
                              <FolderOpen className="h-3 w-3" />
                            </button>
                          </div>
                        );
                      }

                      return (
                        <div
                          key={item.message_id}
                          role="button"
                          tabIndex={0}
                          title={titleHint}
                          onClick={() => void jumpToMedia(item.message_id)}
                          onKeyDown={e => {
                            if (e.key === 'Enter' || e.key === ' ') {
                              e.preventDefault();
                              void jumpToMedia(item.message_id);
                            }
                          }}
                          className={cn(
                            'group relative aspect-square overflow-hidden rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-subtle)] transition-all cursor-pointer',
                            isActive && 'ring-2 ring-[var(--accent)] ring-offset-1 ring-offset-[var(--bg-sidebar)]',
                          )}
                        >
                          <MediaImage
                            src={buildImageUrl(item.message_id, false)}
                            alt={`${item.sender_display_name} 的聊天图片`}
                            className="h-full w-full"
                          />

                          {/* 悬停底部发送者与日期 */}
                          <div className="pointer-events-none absolute inset-x-0 bottom-0 bg-gradient-to-t from-black/65 via-black/25 to-transparent px-1.5 pt-4 pb-1 opacity-0 transition-opacity group-hover:opacity-100">
                            <div className="truncate text-[10px] text-white/95 tabular-nums">
                              {formatShortDate(item.time)}
                            </div>
                          </div>

                          {/* 悬停右上角快捷灯箱看原图 */}
                          <button
                            type="button"
                            title="在灯箱中查看原图"
                            aria-label="在灯箱中查看原图"
                            onClick={e => {
                              e.stopPropagation();
                              openImageInLightbox(item.message_id);
                            }}
                            className="absolute top-1 right-1 flex h-6 w-6 items-center justify-center rounded-md bg-black/55 text-white opacity-0 transition-opacity group-hover:opacity-100 hover:bg-black/75 cursor-pointer"
                          >
                            <Maximize2 className="h-3 w-3" />
                          </button>
                        </div>
                      );
                    })}
                  </div>
                </section>
              ))}

              {nextOffset !== null ? (
                <div className="flex justify-center pt-1">
                  <button
                    type="button"
                    disabled={loading}
                    onClick={() => void loadMore(kind, true)}
                    className="inline-flex h-8 items-center gap-1.5 rounded-full bg-[var(--bg-subtle)] px-3.5 text-[12px] font-medium text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)] cursor-pointer"
                  >
                    {loading && <Loader2 className="h-3 w-3 animate-spin text-[var(--accent)]" />}
                    <span>{loading ? '正在加载更多…' : '加载更多图片与视频'}</span>
                  </button>
                </div>
              ) : (
                <div className="pt-1 text-center text-[11px] text-[var(--text-tertiary)]/80">
                  — 已显示全部 {total} 项 —
                </div>
              )}
            </div>
          )}
        </div>
      </div>
    </motion.aside>
  );
}
