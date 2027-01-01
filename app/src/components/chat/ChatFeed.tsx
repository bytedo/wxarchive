/**
 * 增强版聊天阅读流（@tanstack/react-virtual 动态高度虚拟滚动）：
 * - 进入会话自动置底看到最新消息；向上加载更早消息自动补偿滚动位置防止跳屏；
 * - 集成苹果风交互式日历（ChatCalendarPopover）与定位上下文「返回先前位置」撤回条；
 * - 气泡 Hover 极简微操作栏（一键复制、长消息分段展开、图片/文件/语音系统打开原文件）。
 */
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { useVirtualizer } from '@tanstack/react-virtual';
import { AnimatePresence, motion } from 'motion/react';
import {
  ArrowDown,
  ArrowLeft,
  Calendar,
  Check,
  ChevronRight,
  Copy,
  CornerDownRight,
  Download,
  ExternalLink,
  FileText,
  FolderOpen,
  Images,
  Layers,
  Link2,
  Loader2,
  MapPin,
  MessageSquare,
  Phone,
  Search,
  UserCheck,
  Video,
  Volume2,
  X,
} from 'lucide-react';
import { buildBinaryMediaUrl, openExternalUrl } from '@/lib/api';
import { cn, formatClock, formatDayHeading, formatIsoDate } from '@/lib/utils';
import { useArchiveStore } from '@/store/useArchiveStore';
import type { ChatMessage } from '@/types/archive';
import { MediaImage } from '@/components/motion/MediaImage';
import { SlidingNumber } from '@/components/motion/SlidingNumber';
import { ArchiveAvatar } from '@/components/ui/ArchiveAvatar';
import { HighlightText } from '@/components/ui/HighlightText';
import { ChatCalendarPopover } from './ChatCalendarPopover';
import { ChatInfoPopover } from './ChatInfoPopover';
import { ChatMediaPanel } from './ChatMediaPanel';
import { ChatSelfPickerPopover } from './ChatSelfPickerPopover';
import { ForwardMessageDialog, type ForwardChildItem, type ForwardLayer } from './ForwardMessageDialog';

function ChatSkeleton() {
  return (
    <div className="flex flex-col gap-5 py-8">
      {[false, true, false, false, true].map((right, i) => (
        <div key={i} className={cn('flex items-start gap-2.5', right && 'flex-row-reverse')}>
          <div className="media-shimmer h-8 w-8 shrink-0 rounded-[10px]" />
          <div className={cn('flex flex-col gap-1.5', right ? 'items-end' : 'items-start')}>
            <div className="media-shimmer h-2.5 w-20 rounded" />
            <div className={cn('media-shimmer h-12 rounded-2xl', i % 2 === 0 ? 'w-64' : 'w-44')} />
          </div>
        </div>
      ))}
    </div>
  );
}

function ChatBubbleContent({
  message,
  accountId,
  generation,
  cacheRevision,
  conversationId,
  expandedText,
  expanding,
  onExpand,
  highlightQuery,
  onOpenForward,
}: {
  message: ChatMessage;
  accountId: string;
  generation: number;
  cacheRevision: string;
  conversationId: string;
  expandedText?: string;
  expanding: boolean;
  onExpand: () => void;
  highlightQuery: string;
  onOpenForward: (layer: ForwardLayer) => void;
}) {
  const openLightbox = useArchiveStore(s => s.openLightbox);
  const locateChatMessage = useArchiveStore(s => s.locateChatMessage);
  const openChatMediaFile = useArchiveStore(s => s.openChatMediaFile);

  const { record } = message;
  const fields = (record.content_fields || {}) as Record<string, unknown>;
  const cardKind = typeof fields.kind === 'string' ? fields.kind : '';
  const isImage = record.base_type === 3 || record.base_type === 47 || record.kind === 'image' || record.kind === 'sticker';
  const isVoice = record.base_type === 34 || record.kind === 'voice' || cardKind === 'voice';
  const isVideo = record.base_type === 43 || record.kind === 'video' || cardKind === 'video';
  const isCall = cardKind === 'call' || record.base_type === 50;
  const isLocation = cardKind === 'location' || record.base_type === 48;

  if (isImage) {
    const buildImgUrl = (msgId: string, full = false) =>
      buildBinaryMediaUrl('chat-media', {
        account_id: accountId,
        source_generation: generation,
        cache_revision: cacheRevision,
        conversation_id: conversationId,
        message_id: msgId,
        full: full ? 1 : undefined,
      });
    const thumbUrl = buildImgUrl(message.message_id, false);
    const fullUrl = buildImgUrl(message.message_id, true);
    return (
      <MediaImage
        src={thumbUrl}
        alt={record.summary || '聊天图片'}
        onClick={() => {
          // 自动收集当前已加载聊天流中的所有图片，灯箱渐进加载完整原图（含动态 GIF）
          const allMessages = useArchiveStore.getState().messages;
          const gallery = allMessages
            .filter(m => m.record && (m.record.base_type === 3 || m.record.base_type === 47 || m.record.kind === 'image' || m.record.kind === 'sticker'))
            .map(m => ({
              id: m.message_id,
              url: buildImgUrl(m.message_id, true),
              thumbUrl: buildImgUrl(m.message_id, false),
              title: `${m.sender_display_name} · ${formatClock(m.record.time)}`,
            }));
          const startIndex = Math.max(0, gallery.findIndex(item => item.id === message.message_id));
          openLightbox(
            gallery.length > 0
              ? gallery.map(({ url, thumbUrl: tUrl, title }) => ({ url, thumbUrl: tUrl, title }))
              : [{ url: fullUrl, thumbUrl, title: `${message.sender_display_name} · ${formatClock(record.time)}` }],
            startIndex,
          );
        }}
        className="h-[190px] w-[220px] rounded-xl border border-[var(--border-hairline)]"
      />
    );
  }

  if (isCall) {
    const desc = typeof fields.description === 'string' && fields.description ? fields.description : record.content_text || '语音/视频通话';
    return (
      <div className="flex items-center gap-2 text-[13.5px]">
        <Phone className="h-4 w-4 shrink-0 text-[var(--accent)]" />
        <span>{desc}</span>
      </div>
    );
  }

  if (isLocation) {
    const locObj = typeof fields.location === 'object' && fields.location ? (fields.location as Record<string, unknown>) : null;
    const label = (locObj && typeof locObj.label === 'string' && locObj.label) || record.content_text || '[位置]';
    return (
      <div className="flex items-center gap-2 text-[13.5px]">
        <MapPin className="h-4 w-4 shrink-0 text-[#ff3b30]/80" />
        <span><HighlightText text={label} query={highlightQuery} /></span>
      </div>
    );
  }

  if (isVoice || isVideo) {
    const durationMs = typeof fields.duration_ms === 'number' ? fields.duration_ms : 0;
    const seconds = durationMs > 0 ? `${Math.max(1, Math.round(durationMs / 1000))}"` : '';
    const transcript = typeof fields.description === 'string' ? fields.description : '';
    return (
      <div className="flex flex-col gap-1.5">
        <button
          type="button"
          onClick={() => void openChatMediaFile(message.message_id)}
          className="flex items-center gap-2.5 rounded-xl bg-black/[0.04] dark:bg-white/[0.06] px-3 py-2 text-left hover:bg-black/[0.08] dark:hover:bg-white/[0.11] transition-colors cursor-pointer"
        >
          <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-[var(--bg-elevated)] text-[var(--accent)]">
            {isVideo ? <Video className="h-4 w-4" /> : <Volume2 className="h-4 w-4" />}
          </span>
          <div className="min-w-0">
            <div className="flex items-center gap-2 text-[13.5px] font-medium">
              <span>{isVideo ? '视频消息' : '语音消息'}</span>
              {seconds && <span className="text-[12px] text-[var(--text-tertiary)] tabular-nums">{seconds}</span>}
            </div>
            <div className="text-[11.5px] text-[var(--text-tertiary)]">点击打开本机恢复文件</div>
          </div>
        </button>
        {transcript && (
          <div className="px-1 text-[12.5px] text-[var(--text-secondary)]">
            <HighlightText text={transcript} query={highlightQuery} />
          </div>
        )}
      </div>
    );
  }

  if (cardKind === 'forward') {
    const forwardTitle = typeof fields.title === 'string' && fields.title ? fields.title : '聊天记录';
    const forwardItems = Array.isArray(fields.items) ? (fields.items as ForwardChildItem[]) : [];
    const totalCount = typeof fields.total === 'number' ? fields.total : forwardItems.length;
    const notice = typeof fields.notice === 'string' ? fields.notice : undefined;
    return (
      <button
        type="button"
        onClick={() =>
          onOpenForward({
            title: forwardTitle,
            total: totalCount,
            notice,
            items: forwardItems,
          })
        }
        className="w-[270px] max-w-full rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-elevated)] p-3 text-left transition-colors hover:bg-[var(--bg-hover)] cursor-pointer"
      >
        <div className="flex items-center justify-between gap-2">
          <div className="flex min-w-0 items-center gap-2">
            <Layers className="h-4 w-4 shrink-0 text-[var(--accent)]" />
            <span className="truncate text-[13.5px] font-semibold text-[var(--text-primary)]">{forwardTitle}</span>
          </div>
          <ChevronRight className="h-3.5 w-3.5 shrink-0 text-[var(--text-tertiary)]" />
        </div>
        {forwardItems.length > 0 && (
          <div className="mt-2 space-y-1 border-t border-[var(--border-hairline)] pt-2 text-[12px] text-[var(--text-secondary)]">
            {forwardItems.slice(0, 3).map((child, i) => (
              <div key={i} className="truncate">
                {child.sender ? `${child.sender}：` : ''}
                {child.content_text || ''}
              </div>
            ))}
          </div>
        )}
        <div className="mt-2 text-[11px] text-[var(--text-tertiary)]">
          查看完整转发记录（{totalCount} 条）
        </div>
      </button>
    );
  }

  const quoteObj = typeof fields.quote === 'object' && fields.quote ? (fields.quote as Record<string, unknown>) : null;
  const quoteTitle =
    (quoteObj && typeof quoteObj.content === 'string' ? quoteObj.content : '')
    || (typeof fields.quote_text === 'string' ? fields.quote_text : '')
    || (typeof fields.refer_text === 'string' ? fields.refer_text : '');
  const quoteSender =
    (quoteObj && typeof quoteObj.sender === 'string' ? quoteObj.sender : '')
    || (typeof fields.quote_sender === 'string' ? fields.quote_sender : '')
    || (typeof fields.refer_sender === 'string' ? fields.refer_sender : '');

  const cardTitle = typeof fields.title === 'string' ? fields.title : '';
  const cardDesc = typeof fields.description === 'string' ? fields.description : '';
  const cardUrl = typeof fields.url === 'string' ? fields.url : '';
  const isFileCard = cardKind === 'file' && fields.app_type === 6;

  const text = expandedText
    ?? (quoteTitle && cardTitle ? cardTitle : record.content_text ?? record.summary ?? record.content ?? '');

  return (
    <div className="flex flex-col gap-2">
      {text && (
        <div className="whitespace-pre-wrap break-words text-[14px] leading-[1.62]">
          <HighlightText text={text} query={highlightQuery} />
          {message.content_truncated && !expandedText && (
            <button
              type="button"
              disabled={expanding}
              onClick={onExpand}
              className="ml-1.5 text-[12.5px] font-medium text-[var(--accent)] hover:underline cursor-pointer"
            >
              {expanding ? '展开中…' : '展开全文'}
            </button>
          )}
        </div>
      )}

      {quoteTitle && (
        <button
          type="button"
          onClick={() => void locateChatMessage(message.message_id, true)}
          className="flex items-start gap-1.5 rounded-lg bg-black/[0.045] dark:bg-white/[0.07] px-2.5 py-1.5 text-left text-[12px] text-[var(--text-secondary)] hover:bg-black/[0.08] dark:hover:bg-white/[0.11] transition-colors cursor-pointer"
        >
          <CornerDownRight className="mt-0.5 h-3 w-3 shrink-0 opacity-70" />
          <span className="line-clamp-2">
            {quoteSender ? `${quoteSender}：` : ''}
            <HighlightText text={quoteTitle} query={highlightQuery} />
          </span>
        </button>
      )}

      {(cardKind === 'link' || cardKind === 'mini_program' || cardKind === 'file') && cardTitle && (
        <div
          onClick={() => {
            if (isFileCard) void openChatMediaFile(message.message_id);
            else if (cardUrl) void openExternalUrl(cardUrl);
          }}
          className={cn(
            'flex items-center gap-2.5 rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-elevated)] px-3 py-2 text-left',
            (cardUrl || isFileCard) && 'cursor-pointer hover:bg-[var(--bg-hover)] transition-colors',
          )}
        >
          <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-[var(--bg-subtle)] text-[var(--accent)]">
            {cardKind === 'file' ? <FileText className="h-4 w-4" /> : <Link2 className="h-4 w-4" />}
          </span>
          <div className="min-w-0 flex-1">
            <div className="truncate text-[13px] font-medium text-[var(--text-primary)]">{cardTitle}</div>
            {cardDesc && <div className="line-clamp-1 text-[11.5px] text-[var(--text-tertiary)]">{cardDesc}</div>}
          </div>
          {cardUrl ? (
            <ExternalLink className="h-3.5 w-3.5 shrink-0 text-[var(--text-tertiary)]" />
          ) : isFileCard ? (
            <FolderOpen className="h-3.5 w-3.5 shrink-0 text-[var(--text-tertiary)]" />
          ) : null}
        </div>
      )}
    </div>
  );
}

export function ChatFeed({
  onOpenExport,
  focusSearchTrigger,
}: {
  onOpenExport: () => void;
  focusSearchTrigger: number;
}) {
  const status = useArchiveStore(s => s.status);
  const conversation = useArchiveStore(s => s.activeConversation);
  const messages = useArchiveStore(s => s.messages);
  const total = useArchiveStore(s => s.messageTotal);
  const loading = useArchiveStore(s => s.messagesLoading);
  const loadingOlder = useArchiveStore(s => s.messagesLoadingOlder);
  const loadingNewer = useArchiveStore(s => s.messagesLoadingNewer);
  const prevCursor = useArchiveStore(s => s.messagesPrevCursor);
  const nextCursor = useArchiveStore(s => s.messagesNextCursor);
  const cacheRevision = useArchiveStore(s => s.chatRevision);
  const query = useArchiveStore(s => s.chatQuery);
  const dateFrom = useArchiveStore(s => s.chatDateFrom);
  const dateTo = useArchiveStore(s => s.chatDateTo);
  const returnStack = useArchiveStore(s => s.chatReturnStack);
  const scrollPolicy = useArchiveStore(s => s.chatScrollPolicy);
  const selfSenderByAccount = useArchiveStore(s => s.selfSenderByAccount);
  const mediaPanelOpen = useArchiveStore(s => s.chatMediaPanelOpen);

  const applyFilters = useArchiveStore(s => s.applyChatFilters);
  const jumpToLatest = useArchiveStore(s => s.jumpToChatLatest);
  const loadOlder = useArchiveStore(s => s.loadOlderMessages);
  const loadNewer = useArchiveStore(s => s.loadNewerMessages);
  const locateChatMessage = useArchiveStore(s => s.locateChatMessage);
  const returnToPrevious = useArchiveStore(s => s.returnToPreviousChatPosition);
  const rememberChatScrollTop = useArchiveStore(s => s.rememberChatScrollTop);
  const setChatSelfSender = useArchiveStore(s => s.setChatSelfSender);
  const toggleChatMediaPanel = useArchiveStore(s => s.toggleChatMediaPanel);
  const expandChatRecord = useArchiveStore(s => s.expandChatRecord);
  const openChatMediaFile = useArchiveStore(s => s.openChatMediaFile);
  const showToast = useArchiveStore(s => s.showToast);

  const scrollRef = useRef<HTMLDivElement>(null);
  const searchInputRef = useRef<HTMLInputElement>(null);
  const suppressAutoLoadUntilRef = useRef(0);
  const lastHandledScrollSeqRef = useRef(0);
  const loadingOlderLockRef = useRef(false);
  const loadingNewerLockRef = useRef(false);
  const hideFloatingDateTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const floatingDateHoveredRef = useRef(false);
  const prependAnchorRef = useRef<{
    anchorId: string;
    prevCount: number;
    prevTopInContainer: number;
    prevScrollTop: number;
    prevScrollHeight: number;
  } | null>(null);

  const [calendarOpen, setCalendarOpen] = useState(false);
  const [searchOpen, setSearchOpen] = useState(false);
  const [draftQuery, setDraftQuery] = useState('');
  const [draftFrom, setDraftFrom] = useState('');
  const [draftTo, setDraftTo] = useState('');
  const [copiedId, setCopiedId] = useState<string | null>(null);
  const [expandedMap, setExpandedMap] = useState<Record<string, string>>({});
  const [expandingId, setExpandingId] = useState<string | null>(null);
  const [highlightId, setHighlightId] = useState<string | null>(null);
  const [scrolledAwayFromBottom, setScrolledAwayFromBottom] = useState(false);
  const [visibleDay, setVisibleDay] = useState<{ iso: string; label: string } | null>(null);
  const [showFloatingDate, setShowFloatingDate] = useState(false);
  const [forwardLayer, setForwardLayer] = useState<ForwardLayer | null>(null);

  useEffect(() => {
    setDraftQuery(query);
    setDraftFrom(dateFrom);
    setDraftTo(dateTo);
  }, [query, dateFrom, dateTo]);

  // 响应 Ctrl+F 聚焦聊天查找输入框
  useEffect(() => {
    if (!focusSearchTrigger) return;
    setSearchOpen(true);
    requestAnimationFrame(() => {
      searchInputRef.current?.focus();
      searchInputRef.current?.select();
    });
  }, [focusSearchTrigger]);

  useEffect(() => {
    setExpandedMap({});
    setVisibleDay(null);
    setShowFloatingDate(false);
    setScrolledAwayFromBottom(false);
  }, [conversation?.id]);

  useEffect(() => {
    return () => {
      if (hideFloatingDateTimerRef.current) clearTimeout(hideFloatingDateTimerRef.current);
    };
  }, []);

  const virtualizer = useVirtualizer({
    count: messages.length,
    getScrollElement: () => scrollRef.current,
    estimateSize: () => 86,
    overscan: 10,
    getItemKey: index => messages[index]?.message_id || index,
  });

  // 向上加载历史消息完成后，在浏览器绘制前同步补偿 scrollTop 并按锚点 DOM 二次微校，消除跳屏
  useLayoutEffect(() => {
    const anchor = prependAnchorRef.current;
    const el = scrollRef.current;
    if (!anchor || !el || messages.length <= anchor.prevCount) return;
    prependAnchorRef.current = null;
    const delta = el.scrollHeight - anchor.prevScrollHeight;
    if (delta > 0) {
      el.scrollTop = anchor.prevScrollTop + delta;
    }
    requestAnimationFrame(() => {
      const container = scrollRef.current;
      if (!container) return;
      const escaped = typeof CSS !== 'undefined' && typeof CSS.escape === 'function'
        ? CSS.escape(anchor.anchorId)
        : anchor.anchorId.replace(/["\\]/g, '\\$&');
      const rowEl = container.querySelector<HTMLElement>(`[data-msg-id="${escaped}"]`);
      if (!rowEl) return;
      const currentTopInContainer = rowEl.getBoundingClientRect().top - container.getBoundingClientRect().top;
      const drift = currentTopInContainer - anchor.prevTopInContainer;
      if (Math.abs(drift) > 1 && Math.abs(drift) < 2000) {
        container.scrollTop += drift;
      }
    });
  }, [messages]);

  // 响应滚动策略：每个 scrollPolicy.seq 仅消费一次，避免上下无限滚动加载新消息时把视口重新拽回旧锚点
  useEffect(() => {
    if (!messages.length || !scrollPolicy.seq || scrollPolicy.seq === lastHandledScrollSeqRef.current) return;
    lastHandledScrollSeqRef.current = scrollPolicy.seq;
    // 程序化跳转期间设置短暂冷却期，避免未稳定时连环触发顶部/底部自动加载
    suppressAutoLoadUntilRef.current = performance.now() + 380;
    const frame = requestAnimationFrame(() => {
      if (scrollPolicy.mode === 'restore-scroll' && typeof scrollPolicy.scrollTop === 'number') {
        const el = scrollRef.current;
        if (el) {
          el.scrollTop = scrollPolicy.scrollTop;
          const dist = el.scrollHeight - el.scrollTop - el.clientHeight;
          setScrolledAwayFromBottom(dist > 360);
        }
      } else if (scrollPolicy.mode === 'bottom') {
        virtualizer.scrollToIndex(messages.length - 1, { align: 'end' });
        setScrolledAwayFromBottom(false);
      } else if (scrollPolicy.mode === 'top') {
        virtualizer.scrollToIndex(0, { align: 'start' });
      } else if ((scrollPolicy.mode === 'highlight' || scrollPolicy.mode === 'anchor-top') && scrollPolicy.targetId) {
        const idx = messages.findIndex(m => m.message_id === scrollPolicy.targetId);
        if (idx >= 0) {
          const targetMsg = messages[idx];
          const iso = formatIsoDate(targetMsg?.record?.time);
          if (iso) setVisibleDay({ iso, label: formatDayHeading(targetMsg.record.time) });
          virtualizer.scrollToIndex(idx, {
            align: scrollPolicy.mode === 'anchor-top' ? 'start' : 'center',
          });
          // 日期定位后向上留出少量呼吸边距，让上方的日期分隔条自然进入视野
          if (scrollPolicy.mode === 'anchor-top') {
            requestAnimationFrame(() => {
              const el = scrollRef.current;
              if (el && el.scrollTop > 16) {
                el.scrollTop = Math.max(0, el.scrollTop - 16);
              }
            });
          }
          setHighlightId(scrollPolicy.targetId);
          setTimeout(() => setHighlightId(cur => (cur === scrollPolicy.targetId ? null : cur)), 2200);
        }
      }
    });
    return () => cancelAnimationFrame(frame);
  }, [scrollPolicy.seq, scrollPolicy.mode, scrollPolicy.targetId, scrollPolicy.scrollTop, messages, virtualizer]);

  const handleLoadOlder = useCallback(async () => {
    const el = scrollRef.current;
    if (!el || loading || loadingOlder || loadingOlderLockRef.current || !prevCursor) return;
    loadingOlderLockRef.current = true;
    try {
      const virtualItems = virtualizer.getVirtualItems();
      const firstVisible = virtualItems.find(item => item.end > el.scrollTop) || virtualItems[0];
      const anchorMsg = firstVisible ? messages[firstVisible.index] : null;
      let prevTopInContainer = 0;
      if (anchorMsg) {
        const escaped = typeof CSS !== 'undefined' && typeof CSS.escape === 'function'
          ? CSS.escape(anchorMsg.message_id)
          : anchorMsg.message_id.replace(/["\\]/g, '\\$&');
        const rowEl = el.querySelector<HTMLElement>(`[data-msg-id="${escaped}"]`);
        if (rowEl) {
          prevTopInContainer = rowEl.getBoundingClientRect().top - el.getBoundingClientRect().top;
        }
      }
      // 在请求前即写入锚点快照，确保 Zustand 同步触发渲染时 useLayoutEffect 必然命中补偿
      prependAnchorRef.current = anchorMsg
        ? {
            anchorId: anchorMsg.message_id,
            prevCount: messages.length,
            prevTopInContainer,
            prevScrollTop: el.scrollTop,
            prevScrollHeight: el.scrollHeight,
          }
        : null;
      const added = await loadOlder();
      if (added <= 0) {
        prependAnchorRef.current = null;
      }
    } finally {
      loadingOlderLockRef.current = false;
      suppressAutoLoadUntilRef.current = Math.max(suppressAutoLoadUntilRef.current, performance.now() + 240);
    }
  }, [loading, loadingOlder, prevCursor, virtualizer, messages, loadOlder]);

  const handleLoadNewer = useCallback(async () => {
    if (loading || loadingNewer || loadingNewerLockRef.current || !nextCursor) return;
    loadingNewerLockRef.current = true;
    try {
      await loadNewer();
    } finally {
      loadingNewerLockRef.current = false;
      suppressAutoLoadUntilRef.current = Math.max(suppressAutoLoadUntilRef.current, performance.now() + 240);
    }
  }, [loading, loadingNewer, nextCursor, loadNewer]);

  const scheduleHideFloatingDate = useCallback(() => {
    if (hideFloatingDateTimerRef.current) clearTimeout(hideFloatingDateTimerRef.current);
    hideFloatingDateTimerRef.current = setTimeout(() => {
      if (!floatingDateHoveredRef.current) setShowFloatingDate(false);
    }, 1400);
  }, []);

  const handleFeedScroll = useCallback((el: HTMLDivElement) => {
    const distanceFromBottom = el.scrollHeight - el.scrollTop - el.clientHeight;
    setScrolledAwayFromBottom(distanceFromBottom > 360);
    if (conversation?.id) {
      rememberChatScrollTop(conversation.id, el.scrollTop);
    }

    // 实时同步视口顶部可见消息的日期，驱动微信风格悬浮日期胶囊与日历联动
    const virtualItems = virtualizer.getVirtualItems();
    const firstVisible = virtualItems.find(item => item.end > el.scrollTop + 28) || virtualItems[0];
    const topMsg = firstVisible ? messages[firstVisible.index] : null;
    if (topMsg?.record?.time) {
      const iso = formatIsoDate(topMsg.record.time);
      const label = formatDayHeading(topMsg.record.time);
      if (iso) {
        setVisibleDay(prev => (prev?.iso === iso ? prev : { iso, label }));
        setShowFloatingDate(true);
        scheduleHideFloatingDate();
      }
    }

    // 双向无缝自动加载：滚至接近顶部加载更早记录，滚至接近底部加载后续记录
    if (performance.now() < suppressAutoLoadUntilRef.current) return;
    if (el.scrollTop < 260 && prevCursor && !loading && !loadingOlder) {
      void handleLoadOlder();
    } else if (distanceFromBottom < 320 && nextCursor && !loading && !loadingNewer) {
      void handleLoadNewer();
    }
  }, [conversation?.id, rememberChatScrollTop, virtualizer, messages, scheduleHideFloatingDate, prevCursor, nextCursor, loading, loadingOlder, loadingNewer, handleLoadOlder, handleLoadNewer]);

  async function copyMessageText(message: ChatMessage) {
    const text = expandedMap[message.message_id]
      ?? message.record.content_text
      ?? message.record.summary
      ?? message.record.content
      ?? '';
    if (!text) return;
    try {
      await navigator.clipboard.writeText(text);
      setCopiedId(message.message_id);
      showToast('已复制消息文本');
      setTimeout(() => setCopiedId(cur => (cur === message.message_id ? null : cur)), 1600);
    } catch {
      showToast('复制失败，请手动选中复制');
    }
  }

  if (!conversation) {
    return (
      <div className="flex h-full flex-col items-center justify-center gap-2 text-[var(--text-tertiary)]">
        <MessageSquare className="h-8 w-8 opacity-40" />
        <p className="text-[14px] font-medium text-[var(--text-secondary)]">从左侧选择一个聊天会话</p>
        <p className="text-[12.5px]">按需索引与虚拟滚动，支持万级记录秒开、日历跳转与多格式导出</p>
      </div>
    );
  }

  const hasFilters = !!(query || dateFrom || dateTo);
  const accountId = status?.account_id || '';
  const generation = status?.source_generation || 0;
  const selfUsername = accountId ? selfSenderByAccount[accountId] || '' : '';
  const topReturn = returnStack.at(-1);

  /** 判断消息是否应以「本人」身份靠右展示（用户显式指定本人优先，未指定时沿用后端方向） */
  const isOutgoingMessage = (item: ChatMessage | null | undefined): boolean => {
    if (!item || !item.record || item.direction === 'system') return false;
    if (selfUsername) {
      return Boolean(item.record.sender_username && item.record.sender_username === selfUsername);
    }
    return item.direction === 'outgoing';
  };

  return (
    <div className="relative flex h-full flex-col bg-[var(--bg-canvas)]">
      {/* 单层极简玻璃顶栏 */}
      <header className="apple-glass sticky top-0 z-20 flex h-[54px] shrink-0 items-center justify-between gap-4 border-b border-[var(--border-hairline)] px-6">
        <div className="min-w-0">
          <h2 className="truncate text-[15px] font-semibold tracking-tight text-[var(--text-primary)]">
            {conversation.title}
          </h2>
          <div className="flex items-center gap-1.5 text-[12px] text-[var(--text-tertiary)]">
            <SlidingNumber value={total || conversation.message_count || 0} />
            <span>条记录</span>
            {conversation.is_group && (
              <>
                <span>·</span>
                <span>群聊</span>
              </>
            )}
          </div>
        </div>

        <div className="flex items-center gap-1.5">
          <ChatCalendarPopover
            currentDate={visibleDay?.iso}
            open={calendarOpen}
            onOpenChange={setCalendarOpen}
          />

          <button
            type="button"
            title="在右侧查看当前会话的图片与视频，点击可跳转定位聊天记录"
            onClick={() => void toggleChatMediaPanel()}
            className={cn(
              'inline-flex h-8 items-center gap-1.5 rounded-lg px-2.5 text-[13px] font-medium transition-colors cursor-pointer',
              mediaPanelOpen
                ? 'bg-[var(--accent-soft)] text-[var(--accent)]'
                : 'text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)]',
            )}
          >
            <Images className="h-3.5 w-3.5" />
            <span>图片视频</span>
          </button>

          <button
            type="button"
            title="查找消息 (Ctrl+F)"
            onClick={() => setSearchOpen(v => !v)}
            className={cn(
              'inline-flex h-8 items-center gap-1.5 rounded-lg px-2.5 text-[13px] font-medium transition-colors cursor-pointer',
              searchOpen || query
                ? 'bg-[var(--accent-soft)] text-[var(--accent)]'
                : 'text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)]',
            )}
          >
            <Search className="h-3.5 w-3.5" />
            <span>查找</span>
          </button>

          <ChatSelfPickerPopover />

          <ChatInfoPopover />

          <button
            type="button"
            onClick={onOpenExport}
            className="ml-0.5 inline-flex h-8 items-center gap-1.5 rounded-lg bg-[var(--text-primary)] px-3 text-[13px] font-medium text-[var(--bg-canvas)] transition-opacity hover:opacity-90 cursor-pointer"
          >
            <Download className="h-3.5 w-3.5" />
            <span>导出</span>
          </button>
        </div>
      </header>

      {/* 主体左右分栏：左侧聊天记录流，右侧按需展开图片与视频画廊 */}
      <div className="flex min-h-0 flex-1 overflow-hidden">
        <div className="relative flex min-w-0 flex-1 flex-col">
      {/* 上下文/引用跳转后的返回提示条 */}
      <AnimatePresence initial={false}>
        {topReturn && (
          <motion.div
            initial={{ height: 0, opacity: 0 }}
            animate={{ height: 'auto', opacity: 1 }}
            exit={{ height: 0, opacity: 0 }}
            transition={{ duration: 0.18 }}
            className="overflow-hidden border-b border-[var(--border-hairline)] bg-[var(--accent-soft)]"
          >
            <div className="flex items-center justify-between px-6 py-2 text-[12.5px]">
              <span className="text-[var(--text-primary)]">
                已定位至消息上下文，可随时回到<strong>「{topReturn.label}」</strong>
              </span>
              <button
                type="button"
                onClick={returnToPrevious}
                className="inline-flex items-center gap-1 rounded-lg bg-[var(--bg-elevated)] px-2.5 py-1 text-[12px] font-medium text-[var(--accent)] shadow-[var(--shadow-soft)] hover:opacity-90 cursor-pointer"
              >
                <ArrowLeft className="h-3.5 w-3.5" />
                <span>返回阅读位置</span>
              </button>
            </div>
          </motion.div>
        )}
      </AnimatePresence>

      {/* 折叠式查找与日期范围栏 */}
      <AnimatePresence initial={false}>
        {(searchOpen || hasFilters) && (
          <motion.form
            initial={{ height: 0, opacity: 0 }}
            animate={{ height: 'auto', opacity: 1 }}
            exit={{ height: 0, opacity: 0 }}
            transition={{ duration: 0.2, ease: [0.22, 1, 0.36, 1] }}
            onSubmit={e => {
              e.preventDefault();
              void applyFilters(draftQuery, draftFrom, draftTo);
            }}
            className="overflow-hidden border-b border-[var(--border-hairline)] bg-[var(--bg-sidebar)]"
          >
            <div className="flex flex-wrap items-center gap-2 px-6 py-2.5">
              <div className="relative flex-1 min-w-[180px]">
                <Search className="pointer-events-none absolute top-1/2 left-2.5 h-3.5 w-3.5 -translate-y-1/2 text-[var(--text-tertiary)]" />
                <input
                  ref={searchInputRef}
                  type="text"
                  value={draftQuery}
                  onChange={e => setDraftQuery(e.target.value)}
                  placeholder="搜索会话消息内容…"
                  className="h-8 w-full rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-canvas)] pl-8 pr-3 text-[13px] text-[var(--text-primary)] placeholder:text-[var(--text-tertiary)] outline-none focus:border-[var(--accent)]"
                />
              </div>
              <input
                type="date"
                value={draftFrom}
                onChange={e => setDraftFrom(e.target.value)}
                aria-label="开始日期"
                className="h-8 rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-canvas)] px-2.5 text-[12.5px] text-[var(--text-primary)] outline-none focus:border-[var(--accent)]"
              />
              <span className="text-xs text-[var(--text-tertiary)]">至</span>
              <input
                type="date"
                value={draftTo}
                onChange={e => setDraftTo(e.target.value)}
                aria-label="结束日期"
                className="h-8 rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-canvas)] px-2.5 text-[12.5px] text-[var(--text-primary)] outline-none focus:border-[var(--accent)]"
              />
              <button
                type="submit"
                disabled={loading}
                className="h-8 rounded-lg bg-[var(--accent)] px-3 text-[12.5px] font-medium text-white hover:opacity-90 cursor-pointer"
              >
                应用
              </button>
              {hasFilters && (
                <button
                  type="button"
                  onClick={() => {
                    setDraftQuery('');
                    setDraftFrom('');
                    setDraftTo('');
                    void applyFilters('', '', '');
                  }}
                  className="inline-flex h-8 items-center gap-1 rounded-lg px-2 text-[12.5px] text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] cursor-pointer"
                >
                  <X className="h-3.5 w-3.5" />
                  <span>查看全部</span>
                </button>
              )}
            </div>
          </motion.form>
        )}
      </AnimatePresence>

      {/* 虚拟滚动消息流 */}
      <div className="relative flex min-h-0 flex-1 flex-col">
        {/* 微信风格吸顶浮动日期胶囊（滚动时浮现当前阅读日期，点击直接呼出日历跳转） */}
        <AnimatePresence>
          {showFloatingDate && visibleDay && messages.length > 0 && (
            <motion.button
              type="button"
              initial={{ opacity: 0, y: -8 }}
              animate={{ opacity: 1, y: 0 }}
              exit={{ opacity: 0, y: -6 }}
              transition={{ duration: 0.18 }}
              onMouseEnter={() => {
                floatingDateHoveredRef.current = true;
                if (hideFloatingDateTimerRef.current) clearTimeout(hideFloatingDateTimerRef.current);
              }}
              onMouseLeave={() => {
                floatingDateHoveredRef.current = false;
                scheduleHideFloatingDate();
              }}
              onClick={() => setCalendarOpen(true)}
              title="点击选择日期快速跳转"
              className="apple-glass absolute top-3 left-1/2 z-20 inline-flex -translate-x-1/2 items-center gap-1.5 rounded-full border border-[var(--border-subtle)] px-3.5 py-1 text-[12px] font-medium text-[var(--text-secondary)] shadow-[var(--shadow-soft)] hover:text-[var(--text-primary)] transition-colors cursor-pointer tabular-nums"
            >
              <Calendar className="h-3 w-3 text-[var(--accent)]" />
              <span>{visibleDay.label}</span>
            </motion.button>
          )}
        </AnimatePresence>

      <div
        ref={scrollRef}
        onScroll={e => handleFeedScroll(e.currentTarget)}
        className="flex-1 overflow-y-auto px-6"
      >
        <div className="mx-auto max-w-[780px] py-4">
          {prevCursor ? (
            <div className="mb-4 flex justify-center">
              <button
                type="button"
                disabled={loading || loadingOlder}
                onClick={() => void handleLoadOlder()}
                className="inline-flex h-8 items-center gap-1.5 rounded-full bg-[var(--bg-subtle)] px-4 text-[12px] font-medium text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)] transition-colors cursor-pointer"
              >
                {loadingOlder && <Loader2 className="h-3 w-3 animate-spin text-[var(--accent)]" />}
                <span>{loadingOlder ? '正在加载更早消息…' : '向上滚动或点击加载更早消息'}</span>
              </button>
            </div>
          ) : messages.length > 0 && !loading ? (
            <div className="mb-4 flex justify-center">
              <span className="text-[11.5px] text-[var(--text-tertiary)]/75">
                — 已到最早的聊天记录 —
              </span>
            </div>
          ) : null}

          {messages.length === 0 ? (
            loading ? (
              <ChatSkeleton />
            ) : (
              <div className="flex flex-col items-center justify-center py-24 text-center">
                <p className="text-[14px] text-[var(--text-secondary)]">
                  {hasFilters ? '当前条件下没有匹配消息' : '该会话暂无可显示的记录'}
                </p>
                {hasFilters && (
                  <button
                    type="button"
                    onClick={() => void applyFilters('', '', '')}
                    className="mt-3 rounded-lg bg-[var(--bg-subtle)] px-3.5 py-1.5 text-[13px] font-medium text-[var(--text-primary)] hover:bg-[var(--bg-hover)] cursor-pointer"
                  >
                    查看全部记录
                  </button>
                )}
              </div>
            )
          ) : (
            <div style={{ height: `${virtualizer.getTotalSize()}px`, position: 'relative', width: '100%' }}>
              {virtualizer.getVirtualItems().map(vRow => {
                const msg = messages[vRow.index];
                if (!msg || !msg.record) return null;
                const prev = vRow.index > 0 ? messages[vRow.index - 1] : null;
                const day = formatDayHeading(msg.record.time);
                const showDay = !prev || !prev.record || formatDayHeading(prev.record.time) !== day;
                const isSystem = msg.direction === 'system';
                const isOutgoing = isOutgoingMessage(msg);
                const prevIsSystem = prev?.direction === 'system';
                const prevIsOutgoing = isOutgoingMessage(prev);
                // iMessage 级连续消息聚合：同发送者且同侧且间隔小于 5 分钟且不跨日时合并头像与标题
                const groupedWithPrev = !isSystem
                  && !showDay
                  && !!prev
                  && !!prev.record
                  && !prevIsSystem
                  && prevIsOutgoing === isOutgoing
                  && prev.record.sender_username === msg.record.sender_username
                  && Math.abs((msg.record.time || 0) - (prev.record.time || 0)) < 300;
                const isHighlighted = highlightId === msg.message_id;
                const isMediaOpenable = [3, 34, 43, 47].includes(msg.record.base_type)
                  || (msg.record.base_type === 49 && (msg.record.content_fields as Record<string, unknown> | undefined)?.app_type === 6);

                const senderAvatarUrl =
                  !isSystem && !groupedWithPrev && msg.record.sender_username && cacheRevision
                    ? buildBinaryMediaUrl('chat-avatar', {
                        account_id: accountId,
                        source_generation: generation,
                        cache_revision: cacheRevision,
                        conversation_id: conversation.id,
                        source_username: msg.record.sender_username,
                      })
                    : '';

                return (
                  <div
                    key={vRow.key}
                    data-index={vRow.index}
                    data-msg-id={msg.message_id}
                    ref={virtualizer.measureElement}
                    style={{
                      position: 'absolute',
                      top: 0,
                      left: 0,
                      width: '100%',
                      transform: `translateY(${vRow.start}px)`,
                    }}
                    className={groupedWithPrev ? 'pb-1.5' : 'pb-3.5'}
                  >
                    {showDay && (
                      <div className="my-4 flex justify-center">
                        <span className="rounded-full bg-[var(--bg-subtle)] px-3 py-0.5 text-[11.5px] font-medium text-[var(--text-tertiary)]">
                          {day}
                        </span>
                      </div>
                    )}

                    {isSystem ? (
                      <div className="my-1 flex justify-center">
                        <span className="max-w-[80%] rounded-lg bg-[var(--bg-subtle)] px-3 py-1 text-center text-[12px] text-[var(--text-tertiary)]">
                          {msg.record.content_text || msg.record.summary || msg.record.content}
                        </span>
                      </div>
                    ) : (
                      <div
                        className={cn(
                          'group flex items-start gap-2.5 rounded-2xl px-1.5 py-0.5 transition-colors duration-500',
                          isOutgoing && 'flex-row-reverse',
                          isHighlighted && 'bg-[var(--accent-soft)]',
                        )}
                      >
                        {groupedWithPrev ? (
                          <div className="w-8 shrink-0" aria-hidden="true" />
                        ) : (
                          <ArchiveAvatar src={senderAvatarUrl} title={msg.sender_display_name} size="sm" />
                        )}
                        <div className={cn('flex max-w-[74%] flex-col gap-1', isOutgoing ? 'items-end' : 'items-start')}>
                          {!groupedWithPrev && (
                            <div
                              className={cn(
                                'flex items-center gap-2 px-0.5 text-[11.5px] text-[var(--text-tertiary)]',
                                isOutgoing && 'flex-row-reverse',
                              )}
                            >
                              <span className="font-medium text-[var(--text-secondary)]">
                                {msg.sender_display_name}
                              </span>
                              <time className="tabular-nums">{formatClock(msg.record.time)}</time>

                              {/* 气泡 Hover 极简微操作栏 */}
                              <div className="flex items-center gap-0.5 opacity-0 group-hover:opacity-100 transition-opacity">
                                <button
                                  type="button"
                                  title="复制内容"
                                  onClick={() => void copyMessageText(msg)}
                                  className="rounded p-1 text-[var(--text-tertiary)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)] cursor-pointer"
                                >
                                  {copiedId === msg.message_id ? (
                                    <Check className="h-3 w-3 text-[var(--online)]" />
                                  ) : (
                                    <Copy className="h-3 w-3" />
                                  )}
                                </button>
                                {isMediaOpenable && (
                                  <button
                                    type="button"
                                    title="打开本机媒体/文件"
                                    onClick={() => void openChatMediaFile(msg.message_id)}
                                    className="rounded p-1 text-[var(--text-tertiary)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)] cursor-pointer"
                                  >
                                    <FolderOpen className="h-3 w-3" />
                                  </button>
                                )}
                                {!isOutgoing && msg.record.sender_username && (
                                  <button
                                    type="button"
                                    title={`将「${msg.sender_display_name}」设为本人（靠右展示）`}
                                    onClick={() =>
                                      setChatSelfSender(msg.record.sender_username, msg.sender_display_name)
                                    }
                                    className="rounded p-1 text-[var(--text-tertiary)] hover:bg-[var(--bg-hover)] hover:text-[var(--accent)] cursor-pointer"
                                  >
                                    <UserCheck className="h-3 w-3" />
                                  </button>
                                )}
                              </div>
                            </div>
                          )}

                          <div className={cn('flex items-center gap-1.5', isOutgoing && 'flex-row-reverse')}>
                            <div
                              className={cn(
                                'rounded-2xl px-3.5 py-2.5 shadow-[0_1px_2px_rgba(0,0,0,0.03)]',
                                isOutgoing
                                  ? groupedWithPrev
                                    ? 'rounded-r-[8px] bg-[var(--bubble-out)] text-[var(--bubble-out-text)]'
                                    : 'rounded-tr-[6px] bg-[var(--bubble-out)] text-[var(--bubble-out-text)]'
                                  : groupedWithPrev
                                    ? 'rounded-l-[8px] bg-[var(--bubble-in)] text-[var(--bubble-in-text)]'
                                    : 'rounded-tl-[6px] bg-[var(--bubble-in)] text-[var(--bubble-in-text)]',
                              )}
                            >
                              <ChatBubbleContent
                                message={msg}
                                accountId={accountId}
                                generation={generation}
                                cacheRevision={cacheRevision}
                                conversationId={conversation.id}
                                expandedText={expandedMap[msg.message_id]}
                                expanding={expandingId === msg.message_id}
                                highlightQuery={query}
                                onOpenForward={setForwardLayer}
                                onExpand={async () => {
                                  setExpandingId(msg.message_id);
                                  const full = await expandChatRecord(msg.message_id);
                                  setExpandingId(null);
                                  if (full !== null) setExpandedMap(prevMap => ({ ...prevMap, [msg.message_id]: full }));
                                }}
                              />
                            </div>

                            {groupedWithPrev && (
                              <div className="flex items-center gap-0.5 opacity-0 group-hover:opacity-100 transition-opacity">
                                <button
                                  type="button"
                                  title={`复制（${formatClock(msg.record.time)}）`}
                                  onClick={() => void copyMessageText(msg)}
                                  className="rounded p-1 text-[var(--text-tertiary)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)] cursor-pointer"
                                >
                                  {copiedId === msg.message_id ? (
                                    <Check className="h-3 w-3 text-[var(--online)]" />
                                  ) : (
                                    <Copy className="h-3 w-3" />
                                  )}
                                </button>
                                {isMediaOpenable && (
                                  <button
                                    type="button"
                                    title="打开本机媒体/文件"
                                    onClick={() => void openChatMediaFile(msg.message_id)}
                                    className="rounded p-1 text-[var(--text-tertiary)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)] cursor-pointer"
                                  >
                                    <FolderOpen className="h-3 w-3" />
                                  </button>
                                )}
                                {!isOutgoing && msg.record.sender_username && (
                                  <button
                                    type="button"
                                    title={`将「${msg.sender_display_name}」设为本人（靠右展示）`}
                                    onClick={() =>
                                      setChatSelfSender(msg.record.sender_username, msg.sender_display_name)
                                    }
                                    className="rounded p-1 text-[var(--text-tertiary)] hover:bg-[var(--bg-hover)] hover:text-[var(--accent)] cursor-pointer"
                                  >
                                    <UserCheck className="h-3 w-3" />
                                  </button>
                                )}
                              </div>
                            )}
                          </div>

                          {query && (
                            <button
                              type="button"
                              onClick={() => void locateChatMessage(msg.message_id, false)}
                              className="px-1 text-[11.5px] font-medium text-[var(--accent)] hover:underline cursor-pointer"
                            >
                              定位上下文 #{msg.record_index + 1}
                            </button>
                          )}
                        </div>
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          )}

          {nextCursor && (
            <div className="mt-4 flex justify-center">
              <button
                type="button"
                disabled={loading || loadingNewer}
                onClick={() => void handleLoadNewer()}
                className="inline-flex h-8 items-center gap-1.5 rounded-full bg-[var(--bg-subtle)] px-4 text-[12px] font-medium text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)] transition-colors cursor-pointer"
              >
                {loadingNewer && <Loader2 className="h-3 w-3 animate-spin text-[var(--accent)]" />}
                <span>{loadingNewer ? '正在加载后续消息…' : '向下滚动或点击加载后续消息'}</span>
              </button>
            </div>
          )}
        </div>
      </div>
      </div>

      {/* 右下角微信风「回到最新」悬浮按钮：处于历史日期窗口时常显胶囊一键回最新，在最新页离开底部时显示圆形回底 */}
      <AnimatePresence>
        {(nextCursor || scrolledAwayFromBottom) && messages.length > 0 && (
          <motion.button
            type="button"
            aria-label={nextCursor ? '回到最新消息' : '回到底部最新消息'}
            title={nextCursor ? '回到最新消息' : '回到底部最新消息'}
            initial={{ opacity: 0, scale: 0.9, y: 10 }}
            animate={{ opacity: 1, scale: 1, y: 0 }}
            exit={{ opacity: 0, scale: 0.92, y: 8 }}
            transition={{ type: 'spring', stiffness: 460, damping: 32 }}
            onClick={() => void jumpToLatest()}
            className={cn(
              'apple-glass absolute right-6 bottom-6 z-20 flex items-center justify-center border border-[var(--border-subtle)] text-[var(--text-primary)] shadow-[var(--shadow-float)] hover:scale-[1.03] transition-transform cursor-pointer',
              nextCursor ? 'h-9 gap-1.5 rounded-full px-3.5 text-[12.5px] font-medium text-[var(--accent)]' : 'h-10 w-10 rounded-full',
            )}
          >
            <ArrowDown className="h-4 w-4" />
            {nextCursor && <span>回到最新</span>}
          </motion.button>
        )}
      </AnimatePresence>
        </div>

        {/* 右侧图片与视频查看画廊（点击任意媒体立即定位左侧聊天记录） */}
        <AnimatePresence initial={false}>
          {mediaPanelOpen && <ChatMediaPanel />}
        </AnimatePresence>
      </div>

      {/* 合并转发多层嵌套弹窗 */}
      <ForwardMessageDialog root={forwardLayer} onClose={() => setForwardLayer(null)} />
    </div>
  );
}
