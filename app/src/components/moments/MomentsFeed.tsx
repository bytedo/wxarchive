/**
 * Apple Photos / Notes 极简杂志感朋友圈阅读流（双视图完整版）：
 * - 支持「时间线 / 照片墙」Apple Segmented Control 无缝切换，照片墙支持一键跳回原动态；
 * - 搜索关键词温润高光标记（HighlightText），吸顶年月时间标尺；
 * - 防抖阅读位置记忆、双向锚点翻页、触底自动加载、卡片微操作与右下角磨砂「回到顶部」按钮。
 */
import { useEffect, useMemo, useRef, useState } from 'react';
import * as Popover from '@radix-ui/react-popover';
import { AnimatePresence, motion } from 'motion/react';
import {
  ArrowUp,
  Calendar,
  Camera,
  Check,
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  Copy,
  Download,
  ExternalLink,
  Grid2x2,
  Heart,
  Link2,
  List,
  Loader2,
  MessageCircle,
  Search,
  X,
} from 'lucide-react';
import { buildBinaryMediaUrl, openExternalUrl } from '@/lib/api';
import { cn, formatDateTime, formatShortDate } from '@/lib/utils';
import { useArchiveStore } from '@/store/useArchiveStore';
import type { LightboxItem, MomentsPost } from '@/types/archive';
import { AnimatedPillTabs } from '@/components/motion/AnimatedPillTabs';
import { MediaImage } from '@/components/motion/MediaImage';
import { SlidingNumber } from '@/components/motion/SlidingNumber';
import { ArchiveAvatar } from '@/components/ui/ArchiveAvatar';
import { HighlightText } from '@/components/ui/HighlightText';

type MomentsViewMode = 'timeline' | 'gallery';

function yearMonthLabel(timestamp: number): string {
  if (!timestamp || timestamp <= 0) return '时间未知';
  const date = new Date(timestamp * 1000);
  if (Number.isNaN(date.getTime())) return '时间未知';
  return new Intl.DateTimeFormat('zh-CN', {
    timeZone: 'Asia/Shanghai',
    year: 'numeric',
    month: 'long',
  }).format(date);
}

function MomentsSkeleton() {
  return (
    <div className="flex flex-col gap-6 py-6">
      {[0, 1, 2].map(i => (
        <div key={i} className="flex gap-3.5 border-b border-[var(--border-hairline)] pb-6 last:border-b-0">
          <div className="media-shimmer h-10 w-10 shrink-0 rounded-[10px]" />
          <div className="flex flex-1 flex-col gap-2.5">
            <div className="media-shimmer h-4 w-32 rounded-md" />
            <div className="media-shimmer h-3.5 w-full rounded-md" />
            <div className="media-shimmer h-3.5 w-3/4 rounded-md" />
            <div className="mt-1 grid max-w-[420px] grid-cols-2 gap-1.5">
              <div className="media-shimmer aspect-square rounded-xl" />
              <div className="media-shimmer aspect-square rounded-xl" />
            </div>
          </div>
        </div>
      ))}
    </div>
  );
}

function PostMediaGrid({
  post,
  accountId,
  generation,
  previewRevision,
  albumId,
}: {
  post: MomentsPost;
  accountId: string;
  generation: number;
  previewRevision: string;
  albumId: string;
}) {
  const openLightbox = useArchiveStore(s => s.openLightbox);
  const autoLoadRemoteThumbs = useArchiveStore(s => s.autoLoadRemoteThumbs);
  const [remoteAllowed, setRemoteAllowed] = useState<Record<number, boolean>>({});
  const [loadedMap, setLoadedMap] = useState<Record<number, boolean>>({});

  const mediaList = Array.isArray(post.media) ? post.media : [];
  if (!mediaList.length) return null;

  const count = mediaList.length;
  const gridClass =
    count === 1
      ? 'grid-cols-1 max-w-[360px]'
      : count === 2 || count === 4
        ? 'grid-cols-2 max-w-[420px]'
        : 'grid-cols-3 max-w-[460px]';

  const shouldAllowRemote = (canRemote: boolean, index: number) =>
    Boolean(canRemote && (autoLoadRemoteThumbs || remoteAllowed[index]));

  const mediaUrl = (assetId: string | null, index: number, canRemote: boolean, full = false) => {
    if (!assetId) return '';
    return buildBinaryMediaUrl('moments-asset', {
      account_id: accountId,
      source_generation: generation,
      preview_revision: previewRevision,
      album_id: albumId,
      asset_id: assetId,
      allow_remote: (full || shouldAllowRemote(canRemote, index)) ? 1 : undefined,
      full: full ? 1 : undefined,
    });
  };

  const openAt = (clickedMediaIndex: number) => {
    const loadedMedia = mediaList.filter(m => m.asset_id && loadedMap[m.index]);
    const items: LightboxItem[] = loadedMedia.map(m => {
      const thumb = mediaUrl(m.asset_id, m.index, m.can_load_remote, false);
      const isVideo = m.type === 'video';
      return {
        url: isVideo ? thumb : mediaUrl(m.asset_id, m.index, m.can_load_remote, true),
        thumbUrl: thumb,
        title: `${post.author || '好友'} · ${formatDateTime(post.timestamp)}`,
        subtitle: typeof post.text === 'string' && post.text ? post.text.slice(0, 80) : undefined,
        isVideoCover: isVideo,
        postId: post.post_id,
      };
    });
    const startIndex = Math.max(0, loadedMedia.findIndex(m => m.index === clickedMediaIndex));
    openLightbox(items, startIndex);
  };

  return (
    <div className={cn('mt-3 grid gap-1.5', gridClass)}>
      {mediaList.map((media, idx) => (
        <MediaImage
          key={`${post.post_id}-${media.index}`}
          src={mediaUrl(media.asset_id, media.index, media.can_load_remote)}
          alt={`${post.author} 的${media.type === 'video' ? '视频封面' : '图片'} ${idx + 1}`}
          isVideoCover={media.type === 'video'}
          canLoadRemote={media.can_load_remote && !shouldAllowRemote(media.can_load_remote, media.index)}
          onRequestRemote={() => setRemoteAllowed(prev => ({ ...prev, [media.index]: true }))}
          onStatusChange={state => setLoadedMap(prev => ({ ...prev, [media.index]: state === 'loaded' }))}
          onClick={() => openAt(media.index)}
          className={cn(
            'rounded-xl border border-[var(--border-hairline)]',
            count === 1 ? 'aspect-[4/3] max-h-[300px]' : 'aspect-square',
          )}
        />
      ))}
    </div>
  );
}

function MomentsPostCard({
  post,
  avatarUrl,
  accountId,
  generation,
  previewRevision,
  albumId,
  highlightQuery,
  highlighted,
}: {
  post: MomentsPost;
  avatarUrl: string;
  accountId: string;
  generation: number;
  previewRevision: string;
  albumId: string;
  highlightQuery: string;
  highlighted: boolean;
}) {
  const showToast = useArchiveStore(s => s.showToast);
  const [expandedText, setExpandedText] = useState(false);
  const [showAllLikes, setShowAllLikes] = useState(false);
  const [showAllComments, setShowAllComments] = useState(false);
  const [copied, setCopied] = useState(false);

  const safeText = typeof post.text === 'string' ? post.text : '';
  const safeLikes = Array.isArray(post.likes) ? post.likes : [];
  const safeComments = Array.isArray(post.comments) ? post.comments : [];
  const isLongText = safeText.length > 260;
  const visibleText = isLongText && !expandedText ? `${safeText.slice(0, 260)}…` : safeText;
  const visibleLikes = showAllLikes ? safeLikes : safeLikes.slice(0, 12);
  const visibleComments = showAllComments ? safeComments : safeComments.slice(0, 4);

  async function copyText() {
    if (!safeText) return;
    try {
      await navigator.clipboard.writeText(safeText);
      setCopied(true);
      showToast('已复制动态正文');
      setTimeout(() => setCopied(false), 1500);
    } catch {
      showToast('复制失败');
    }
  }

  return (
    <article
      data-post-id={post.post_id}
      className={cn(
        'group flex gap-3.5 py-6 px-2 -mx-2 rounded-2xl border-b border-[var(--border-hairline)] last:border-b-0 transition-colors duration-500',
        highlighted && 'bg-[var(--accent-soft)]',
      )}
    >
      <ArchiveAvatar src={avatarUrl} title={post.author} size="md" />

      <div className="min-w-0 flex-1">
        <div className="flex items-center justify-between gap-2">
          <div className="flex items-center gap-2 min-w-0">
            <span className="truncate text-[15px] font-semibold text-[var(--text-primary)]">
              {post.author}
            </span>
            {post.is_private && (
              <span className="rounded-md bg-[var(--bg-subtle)] px-1.5 py-0.5 text-[11px] text-[var(--text-tertiary)]">
                私密
              </span>
            )}
          </div>

          <div className="flex items-center gap-1.5 shrink-0">
            {post.text && (
              <button
                type="button"
                title="复制动态正文"
                onClick={() => void copyText()}
                className="rounded-md p-1 text-[var(--text-tertiary)] opacity-0 group-hover:opacity-100 hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)] transition-all cursor-pointer"
              >
                {copied ? <Check className="h-3.5 w-3.5 text-[var(--online)]" /> : <Copy className="h-3.5 w-3.5" />}
              </button>
            )}
            <time className="text-[12px] text-[var(--text-tertiary)] tabular-nums">
              {formatDateTime(post.timestamp)}
            </time>
          </div>
        </div>

        {/* 正文（含搜索高光） */}
        {post.text && (
          <div className="mt-1.5 text-[14.5px] leading-[1.68] text-[var(--text-primary)] whitespace-pre-wrap break-words">
            <HighlightText text={visibleText} query={highlightQuery} />
            {isLongText && (
              <button
                type="button"
                onClick={() => setExpandedText(v => !v)}
                className="ml-1.5 text-[13px] font-medium text-[var(--accent)] hover:underline cursor-pointer"
              >
                {expandedText ? '收起' : '展开全文'}
              </button>
            )}
          </div>
        )}

        {/* 分享链接微卡片 */}
        {post.shared_link && (
          <button
            type="button"
            onClick={() => void openExternalUrl(post.shared_link)}
            className="mt-3 flex w-full max-w-[460px] items-center gap-3 rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-subtle)] px-3.5 py-2.5 text-left transition-colors hover:bg-[var(--bg-hover)] cursor-pointer"
          >
            <span className="flex h-9 w-9 shrink-0 items-center justify-center rounded-lg bg-[var(--bg-elevated)] text-[var(--accent)] shadow-[var(--shadow-soft)]">
              <Link2 className="h-4 w-4" />
            </span>
            <div className="min-w-0 flex-1">
              <div className="truncate text-[13.5px] font-medium text-[var(--text-primary)]">
                <HighlightText text={post.link_title || '分享链接'} query={highlightQuery} />
              </div>
              <div className="truncate text-[11.5px] text-[var(--text-tertiary)]">
                {post.shared_link}
              </div>
            </div>
            <ExternalLink className="h-3.5 w-3.5 shrink-0 text-[var(--text-tertiary)]" />
          </button>
        )}

        {/* 媒体宫格 */}
        <PostMediaGrid
          post={post}
          accountId={accountId}
          generation={generation}
          previewRevision={previewRevision}
          albumId={albumId}
        />

        {/* 点赞与评论聚合卡片 */}
        {(safeLikes.length > 0 || safeComments.length > 0) && (
          <div className="mt-3.5 max-w-[540px] rounded-xl bg-[var(--bg-subtle)] px-3.5 py-2.5 text-[13px]">
            {safeLikes.length > 0 && (
              <div className="flex items-start gap-2 text-[var(--text-secondary)]">
                <Heart className="mt-[3px] h-3.5 w-3.5 shrink-0 text-[#ff3b30]/80" />
                <span className="leading-relaxed">
                  {visibleLikes.map(l => l.nickname || l.username).join('、')}
                  {safeLikes.length > 12 && (
                    <button
                      type="button"
                      onClick={() => setShowAllLikes(v => !v)}
                      className="ml-1.5 text-[12px] font-medium text-[var(--accent)] hover:underline cursor-pointer"
                    >
                      {showAllLikes ? '收起' : `等 ${post.likes_total} 人`}
                    </button>
                  )}
                  {safeLikes.length <= 12 && post.likes_truncated && (
                    <span className="ml-1 text-[12px] text-[var(--text-tertiary)]">
                      等 {post.likes_total} 人
                    </span>
                  )}
                </span>
              </div>
            )}

            {safeLikes.length > 0 && safeComments.length > 0 && (
              <div className="my-2 h-[0.5px] bg-[var(--border-hairline)]" />
            )}

            {safeComments.length > 0 && (
              <div className="flex flex-col gap-1.5">
                {visibleComments.map((comment, idx) => (
                  <div key={`${post.post_id}-c-${idx}`} className="flex items-start gap-1.5 leading-relaxed">
                    {idx === 0 && (
                      <MessageCircle className="mt-[3px] h-3.5 w-3.5 shrink-0 text-[var(--text-tertiary)]" />
                    )}
                    <div className={cn('min-w-0 flex-1 break-words', idx > 0 && 'pl-5')}>
                      <span className="font-medium text-[var(--text-primary)]">
                        {comment.nickname || comment.username}
                      </span>
                      {comment.to_nickname && (
                        <>
                          <span className="mx-1 text-[var(--text-tertiary)]">回复</span>
                          <span className="font-medium text-[var(--text-primary)]">
                            {comment.to_nickname}
                          </span>
                        </>
                      )}
                      <span className="text-[var(--text-tertiary)]">：</span>
                      <span className="text-[var(--text-secondary)]">
                        <HighlightText text={comment.content || ''} query={highlightQuery} />
                      </span>
                    </div>
                  </div>
                ))}

                {safeComments.length > 4 && (
                  <button
                    type="button"
                    onClick={() => setShowAllComments(v => !v)}
                    className="mt-1 inline-flex items-center gap-1 self-start pl-5 text-[12px] font-medium text-[var(--accent)] hover:underline cursor-pointer"
                  >
                    <span>
                      {showAllComments ? '收起评论' : `展开其余 ${safeComments.length - 4} 条评论`}
                    </span>
                    <ChevronDown className={cn('h-3 w-3 transition-transform', showAllComments && 'rotate-180')} />
                  </button>
                )}
              </div>
            )}
          </div>
        )}
      </div>
    </article>
  );
}

/** Apple Photos 风格纯照片墙画廊视图。 */
function MomentsGalleryGrid({
  posts,
  accountId,
  generation,
  previewRevision,
  albumId,
}: {
  posts: MomentsPost[];
  accountId: string;
  generation: number;
  previewRevision: string;
  albumId: string;
}) {
  const openLightbox = useArchiveStore(s => s.openLightbox);
  const [remoteAllowed, setRemoteAllowed] = useState<Record<string, boolean>>({});
  const autoLoadRemoteThumbs = useArchiveStore(s => s.autoLoadRemoteThumbs);
  const [loadedMap, setLoadedMap] = useState<Record<string, boolean>>({});

  const tiles = useMemo(() => {
    const result: {
      key: string;
      postId: string;
      author: string;
      timestamp: number;
      text: string;
      assetId: string;
      isVideo: boolean;
      canRemote: boolean;
    }[] = [];
    for (const post of posts) {
      const list = Array.isArray(post.media) ? post.media : [];
      for (const m of list) {
        if (!m.asset_id) continue;
        result.push({
          key: `${post.post_id}:${m.index}`,
          postId: post.post_id,
          author: post.author || '好友',
          timestamp: post.timestamp,
          text: typeof post.text === 'string' ? post.text : '',
          assetId: m.asset_id,
          isVideo: m.type === 'video',
          canRemote: m.can_load_remote,
        });
      }
    }
    return result;
  }, [posts]);

  if (tiles.length === 0) {
    return (
      <div className="flex flex-col items-center justify-center py-24 text-center text-[var(--text-tertiary)]">
        <Grid2x2 className="mb-2 h-8 w-8 opacity-35" />
        <p className="text-[14px] font-medium text-[var(--text-secondary)]">已读取的动态中暂不包含图片或视频封面</p>
      </div>
    );
  }

  const shouldAllowRemote = (tile: (typeof tiles)[number]) =>
    Boolean(tile.canRemote && (autoLoadRemoteThumbs || remoteAllowed[tile.key]));

  const urlOf = (tile: (typeof tiles)[number], full = false) =>
    buildBinaryMediaUrl('moments-asset', {
      account_id: accountId,
      source_generation: generation,
      preview_revision: previewRevision,
      album_id: albumId,
      asset_id: tile.assetId,
      allow_remote: (full || shouldAllowRemote(tile)) ? 1 : undefined,
      full: full ? 1 : undefined,
    });

  const openGalleryAt = (clickedKey: string) => {
    const readyTiles = tiles.filter(t => loadedMap[t.key]);
    const items: LightboxItem[] = readyTiles.map(t => {
      const thumb = urlOf(t, false);
      return {
        url: t.isVideo ? thumb : urlOf(t, true),
        thumbUrl: thumb,
        title: `${t.author} · ${formatDateTime(t.timestamp)}`,
        subtitle: t.text ? t.text.slice(0, 80) : undefined,
        isVideoCover: t.isVideo,
        postId: t.postId,
      };
    });
    const startIdx = Math.max(0, readyTiles.findIndex(t => t.key === clickedKey));
    openLightbox(items, startIdx);
  };

  return (
    <div className="mx-auto max-w-[920px] py-5">
      <div className="grid grid-cols-2 gap-2.5 sm:grid-cols-3 lg:grid-cols-4">
        {tiles.map(tile => (
          <div key={tile.key} className="group relative aspect-square overflow-hidden rounded-xl border border-[var(--border-hairline)]">
            <MediaImage
              src={urlOf(tile)}
              alt={`${tile.author} ${formatShortDate(tile.timestamp)}`}
              isVideoCover={tile.isVideo}
              canLoadRemote={tile.canRemote && !shouldAllowRemote(tile)}
              onRequestRemote={() => setRemoteAllowed(prev => ({ ...prev, [tile.key]: true }))}
              onStatusChange={state => setLoadedMap(prev => ({ ...prev, [tile.key]: state === 'loaded' }))}
              onClick={() => openGalleryAt(tile.key)}
              className="h-full w-full"
            />
            {loadedMap[tile.key] && (
              <div className="pointer-events-none absolute inset-x-0 bottom-0 bg-gradient-to-t from-black/65 via-black/20 to-transparent px-2.5 pb-2 pt-6 opacity-0 group-hover:opacity-100 transition-opacity duration-200">
                <div className="text-[11px] font-medium text-white/95 tabular-nums">
                  {formatShortDate(tile.timestamp)}
                </div>
                {tile.text && (
                  <div className="truncate text-[11px] text-white/75">{tile.text}</div>
                )}
              </div>
            )}
          </div>
        ))}
      </div>
    </div>
  );
}

export function MomentsFeed({
  onOpenExport,
  focusSearchTrigger,
  jumpToPostId,
  onClearJumpPost,
}: {
  onOpenExport: () => void;
  focusSearchTrigger: number;
  jumpToPostId: string | null;
  onClearJumpPost: () => void;
}) {
  const status = useArchiveStore(s => s.status);
  const album = useArchiveStore(s => s.momentsAlbum);
  const posts = useArchiveStore(s => s.momentsPosts);
  const total = useArchiveStore(s => s.momentsTotal);
  const loading = useArchiveStore(s => s.momentsLoading);
  const nextCursor = useArchiveStore(s => s.momentsNextCursor);
  const prevCursor = useArchiveStore(s => s.momentsPrevCursor);
  const revision = useArchiveStore(s => s.momentsRevision);
  const query = useArchiveStore(s => s.momentsQuery);
  const dateFrom = useArchiveStore(s => s.momentsDateFrom);
  const dateTo = useArchiveStore(s => s.momentsDateTo);
  const months = useArchiveStore(s => s.momentsMonths);
  const error = useArchiveStore(s => s.momentsError);
  const anchorTarget = useArchiveStore(s => s.momentsAnchorTarget);

  const applyFilters = useArchiveStore(s => s.applyMomentsFilters);
  const loadMore = useArchiveStore(s => s.loadMoreMoments);
  const loadPrevious = useArchiveStore(s => s.loadPreviousMoments);
  const loadMonths = useArchiveStore(s => s.loadMomentsMonths);
  const rememberAnchor = useArchiveStore(s => s.rememberMomentsAnchor);

  const feedRef = useRef<HTMLDivElement>(null);
  const searchInputRef = useRef<HTMLInputElement>(null);
  const anchorTimerRef = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  const [viewMode, setViewMode] = useState<MomentsViewMode>('timeline');
  const [searchOpen, setSearchOpen] = useState(false);
  const [draftQuery, setDraftQuery] = useState('');
  const [draftFrom, setDraftFrom] = useState('');
  const [draftTo, setDraftTo] = useState('');
  const [monthOpen, setMonthOpen] = useState(false);
  const [showBackTop, setShowBackTop] = useState(false);
  const [highlightedPostId, setHighlightedPostId] = useState<string | null>(null);

  useEffect(() => {
    setDraftQuery(query);
    setDraftFrom(dateFrom);
    setDraftTo(dateTo);
  }, [query, dateFrom, dateTo]);

  // 响应 Ctrl+F 聚焦阅读区查找框
  useEffect(() => {
    if (!focusSearchTrigger) return;
    setSearchOpen(true);
    requestAnimationFrame(() => {
      searchInputRef.current?.focus();
      searchInputRef.current?.select();
    });
  }, [focusSearchTrigger]);

  // 从灯箱跳转回指定动态
  useEffect(() => {
    if (!jumpToPostId) return;
    setViewMode('timeline');
    requestAnimationFrame(() => {
      const target = feedRef.current?.querySelector<HTMLElement>(`[data-post-id="${CSS.escape(jumpToPostId)}"]`);
      if (target) {
        target.scrollIntoView({ behavior: 'smooth', block: 'center' });
        setHighlightedPostId(jumpToPostId);
        setTimeout(() => setHighlightedPostId(cur => (cur === jumpToPostId ? null : cur)), 1800);
      }
      onClearJumpPost();
    });
  }, [jumpToPostId, onClearJumpPost]);

  useEffect(() => () => clearTimeout(anchorTimerRef.current), []);

  useEffect(() => {
    if (!anchorTarget || !feedRef.current || viewMode !== 'timeline') return;
    const container = feedRef.current;
    requestAnimationFrame(() => {
      if (!anchorTarget.postId) {
        container.scrollTop = 0;
        return;
      }
      const el = container.querySelector<HTMLElement>(`[data-post-id="${CSS.escape(anchorTarget.postId)}"]`);
      if (el) el.scrollIntoView({ block: 'start' });
    });
  }, [anchorTarget?.seq, viewMode]);

  const avatarUrl = useMemo(() => {
    const assetId = album?.avatar_asset_id || album?.avatar?.asset_id;
    if (!status?.connected || !album || !revision || !assetId) return '';
    return buildBinaryMediaUrl('moments-asset', {
      account_id: status.account_id,
      source_generation: status.source_generation,
      preview_revision: revision,
      album_id: album.id,
      asset_id: assetId,
    });
  }, [status, album, revision]);

  // 必须在所有条件 return 之前声明 Hook，避免触发 React #310 错误
  const activeSingleMonth = useMemo(() => {
    if (!dateFrom || !dateTo || dateFrom.slice(0, 7) !== dateTo.slice(0, 7)) return '';
    const ym = dateFrom.slice(0, 7);
    const [y, m] = ym.split('-').map(Number);
    const lastDay = String(new Date(y, m, 0).getDate()).padStart(2, '0');
    return dateFrom === `${ym}-01` && dateTo === `${ym}-${lastDay}` ? ym : '';
  }, [dateFrom, dateTo]);

  function handleFeedScroll() {
    const el = feedRef.current;
    if (!el) return;

    setShowBackTop(el.scrollTop > 520);

    if (nextCursor && !loading && el.scrollHeight - el.scrollTop - el.clientHeight < 280) {
      void loadMore();
    }

    if (viewMode === 'timeline') {
      clearTimeout(anchorTimerRef.current);
      anchorTimerRef.current = setTimeout(() => {
        if (!feedRef.current) return;
        const top = feedRef.current.getBoundingClientRect().top;
        const cards = feedRef.current.querySelectorAll<HTMLElement>('[data-post-id]');
        for (const card of cards) {
          if (card.getBoundingClientRect().bottom > top + 24) {
            if (card.dataset.postId) rememberAnchor(card.dataset.postId);
            break;
          }
        }
      }, 360);
    }
  }

  async function handleLoadPrevious() {
    const el = feedRef.current;
    const prevHeight = el?.scrollHeight || 0;
    const prevTop = el?.scrollTop || 0;
    await loadPrevious();
    if (el) {
      requestAnimationFrame(() => {
        el.scrollTop = prevTop + Math.max(0, el.scrollHeight - prevHeight);
      });
    }
  }

  if (!album) {
    return (
      <div className="flex h-full flex-col items-center justify-center gap-2 text-[var(--text-tertiary)]">
        <Camera className="h-7 w-7 opacity-40" />
        <p className="text-[14px] font-medium text-[var(--text-secondary)]">从左侧选择一本朋友圈相册</p>
        <p className="text-[12.5px]">支持全文搜索、时间线与照片墙浏览</p>
      </div>
    );
  }

  const hasFilters = !!(query || dateFrom || dateTo);

  const monthList = months?.items || [];
  const activeMonthIndex = activeSingleMonth ? monthList.findIndex(item => item.month === activeSingleMonth) : -1;
  // months.items 按降序排列：index - 1 为更新的月，index + 1 为更早的月
  const olderMonth = activeMonthIndex >= 0 && activeMonthIndex < monthList.length - 1 ? monthList[activeMonthIndex + 1].month : null;
  const newerMonth = activeMonthIndex > 0 ? monthList[activeMonthIndex - 1].month : null;

  function selectMonth(ym: string) {
    const [year, month] = ym.split('-').map(Number);
    const lastDay = new Date(year, month, 0).getDate();
    setMonthOpen(false);
    void applyFilters(query, `${ym}-01`, `${ym}-${String(lastDay).padStart(2, '0')}`);
  }

  return (
    <div className="relative flex h-full flex-col bg-[var(--bg-canvas)]">
      {/* 单层极简玻璃顶栏（54px） */}
      <header className="apple-glass sticky top-0 z-20 flex h-[54px] shrink-0 items-center justify-between gap-4 border-b border-[var(--border-hairline)] px-6">
        <div className="flex min-w-0 items-center gap-3">
          <ArchiveAvatar src={avatarUrl} title={album.title} size="sm" />
          <div className="min-w-0">
            <h2 className="truncate text-[15px] font-semibold tracking-tight text-[var(--text-primary)]">
              {album.title}
            </h2>
            <div className="flex items-center gap-1.5 whitespace-nowrap text-[12px] text-[var(--text-tertiary)]">
              <SlidingNumber value={total} />
              <span>条动态</span>
              {album.media_count > 0 && (
                <>
                  <span>·</span>
                  <span>{album.media_count} 媒体</span>
                </>
              )}
            </div>
          </div>
        </div>

        <div className="flex shrink-0 items-center gap-2 whitespace-nowrap">
          {/* Apple Photos 风格：时间线 / 照片墙分段切换 */}
          <AnimatedPillTabs<MomentsViewMode>
            layoutId="moments-view-mode-pill"
            size="xs"
            value={viewMode}
            onChange={setViewMode}
            options={[
              { value: 'timeline', label: '时间线', icon: <List className="h-3.5 w-3.5" /> },
              { value: 'gallery', label: '照片墙', icon: <Grid2x2 className="h-3.5 w-3.5" /> },
            ]}
          />

          {/* 若正在按单月浏览且已有月份目录，呈现相邻月份快捷翻页胶囊 */}
          {activeSingleMonth && (olderMonth || newerMonth) && (
            <div className="inline-flex h-8 items-center rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-subtle)] px-1 text-[12px] tabular-nums">
              <button
                type="button"
                title={olderMonth ? `上一有记录月 (${olderMonth})` : '已是最早月份'}
                disabled={!olderMonth || loading}
                onClick={() => olderMonth && selectMonth(olderMonth)}
                className="flex h-6 w-6 items-center justify-center rounded-md text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] disabled:opacity-30 cursor-pointer"
              >
                <ChevronLeft className="h-3.5 w-3.5" />
              </button>
              <span className="px-1.5 font-medium text-[var(--text-primary)]">{activeSingleMonth}</span>
              <button
                type="button"
                title={newerMonth ? `下一有记录月 (${newerMonth})` : '已是最新月份'}
                disabled={!newerMonth || loading}
                onClick={() => newerMonth && selectMonth(newerMonth)}
                className="flex h-6 w-6 items-center justify-center rounded-md text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] disabled:opacity-30 cursor-pointer"
              >
                <ChevronRight className="h-3.5 w-3.5" />
              </button>
            </div>
          )}

          <Popover.Root
            open={monthOpen}
            onOpenChange={open => {
              setMonthOpen(open);
              if (open && !months) void loadMonths();
            }}
          >
            <Popover.Trigger asChild>
              <button
                type="button"
                className={cn(
                  'inline-flex h-8 shrink-0 items-center gap-1.5 whitespace-nowrap rounded-lg px-2.5 text-[13px] font-medium transition-colors cursor-pointer',
                  dateFrom || dateTo
                    ? 'bg-[var(--accent-soft)] text-[var(--accent)]'
                    : 'text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)]',
                )}
              >
                <Calendar className="h-3.5 w-3.5" />
                <span>月份</span>
              </button>
            </Popover.Trigger>
            <Popover.Portal>
              <Popover.Content
                align="end"
                sideOffset={6}
                className="z-40 w-[264px] max-h-[320px] overflow-y-auto rounded-2xl border border-[var(--border-subtle)] bg-[var(--bg-elevated)] p-3 shadow-[var(--shadow-float)]"
              >
                <div className="mb-2 flex items-center justify-between px-1">
                  <span className="text-[12px] font-medium text-[var(--text-secondary)]">按有记录的月份跳转</span>
                  {(dateFrom || dateTo) && (
                    <button
                      type="button"
                      onClick={() => {
                        setMonthOpen(false);
                        void applyFilters(query, '', '');
                      }}
                      className="text-[11.5px] text-[var(--accent)] hover:underline cursor-pointer"
                    >
                      全部时间
                    </button>
                  )}
                </div>
                {!months ? (
                  <div className="flex items-center justify-center py-6 text-xs text-[var(--text-tertiary)]">
                    <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" />
                    加载月份目录…
                  </div>
                ) : months.items.length === 0 ? (
                  <div className="py-4 text-center text-xs text-[var(--text-tertiary)]">暂无带日期的动态</div>
                ) : (
                  <div className="grid grid-cols-2 gap-1.5">
                    {months.items.map(entry => (
                      <button
                        key={entry.month}
                        type="button"
                        onClick={() => selectMonth(entry.month)}
                        className="flex items-center justify-between rounded-lg bg-[var(--bg-subtle)] px-2.5 py-1.5 text-[12.5px] hover:bg-[var(--bg-hover)] transition-colors cursor-pointer"
                      >
                        <span className="font-medium text-[var(--text-primary)] tabular-nums">{entry.month}</span>
                        <span className="text-[11px] text-[var(--text-tertiary)] tabular-nums">{entry.post_count}</span>
                      </button>
                    ))}
                  </div>
                )}
              </Popover.Content>
            </Popover.Portal>
          </Popover.Root>

          <button
            type="button"
            title="查找动态 (Ctrl+F)"
            onClick={() => setSearchOpen(v => !v)}
            className={cn(
              'inline-flex h-8 shrink-0 items-center gap-1.5 whitespace-nowrap rounded-lg px-2.5 text-[13px] font-medium transition-colors cursor-pointer',
              searchOpen || query
                ? 'bg-[var(--accent-soft)] text-[var(--accent)]'
                : 'text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)]',
            )}
          >
            <Search className="h-3.5 w-3.5" />
            <span>查找</span>
          </button>

          <button
            type="button"
            onClick={onOpenExport}
            className="inline-flex h-8 shrink-0 items-center gap-1.5 whitespace-nowrap rounded-lg bg-[var(--text-primary)] px-3 text-[13px] font-medium text-[var(--bg-canvas)] transition-opacity hover:opacity-90 cursor-pointer"
          >
            <Download className="h-3.5 w-3.5" />
            <span>导出</span>
          </button>
        </div>
      </header>

      {/* 可折叠的查找/日期筛选条 */}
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
                  placeholder="搜索本相册全部缓存正文…"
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
                className="h-8 rounded-lg bg-[var(--accent)] px-3 text-[12.5px] font-medium text-white hover:opacity-90 transition-opacity cursor-pointer"
              >
                筛选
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
                  <span>清除</span>
                </button>
              )}
            </div>
          </motion.form>
        )}
      </AnimatePresence>

      {/* 内容主体：时间线 or 照片墙 */}
      <div ref={feedRef} onScroll={handleFeedScroll} className="flex-1 overflow-y-auto px-6">
        {viewMode === 'gallery' ? (
          <div className="pb-16">
            {posts.length === 0 && loading ? (
              <div className="mx-auto max-w-[920px] grid grid-cols-3 gap-2.5 py-5 lg:grid-cols-4">
                {Array.from({ length: 8 }, (_, i) => (
                  <div key={i} className="media-shimmer aspect-square rounded-xl" />
                ))}
              </div>
            ) : (
              <MomentsGalleryGrid
                posts={posts}
                accountId={status?.account_id || ''}
                generation={status?.source_generation || 0}
                previewRevision={revision}
                albumId={album.id}
              />
            )}
            {nextCursor && (
              <div className="flex justify-center pt-4">
                <button
                  type="button"
                  disabled={loading}
                  onClick={() => void loadMore()}
                  className="inline-flex h-9 items-center gap-2 rounded-full border border-[var(--border-subtle)] bg-[var(--bg-elevated)] px-5 text-[13px] font-medium text-[var(--text-primary)] shadow-[var(--shadow-soft)] hover:bg-[var(--bg-hover)] cursor-pointer"
                >
                  {loading && <Loader2 className="h-3.5 w-3.5 animate-spin" />}
                  <span>加载更多照片（已读 {posts.length} / {total} 条动态）</span>
                </button>
              </div>
            )}
          </div>
        ) : (
          <div className="mx-auto max-w-[740px] pb-16 pt-2">
            {error && (
              <div className="my-4 rounded-xl border border-[#ff3b30]/25 bg-[#ff3b30]/8 px-4 py-3 text-[13px] text-[#ff3b30]">
                {error.message}
              </div>
            )}

            {prevCursor && (
              <div className="my-4 flex justify-center">
                <button
                  type="button"
                  disabled={loading}
                  onClick={() => void handleLoadPrevious()}
                  className="inline-flex h-8 items-center gap-1.5 rounded-full bg-[var(--bg-subtle)] px-4 text-[12.5px] font-medium text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)] transition-colors cursor-pointer"
                >
                  {loading && <Loader2 className="h-3 w-3 animate-spin" />}
                  <span>读取前面的动态</span>
                </button>
              </div>
            )}

            {posts.length === 0 ? (
              loading ? (
                <MomentsSkeleton />
              ) : (
                <div className="flex flex-col items-center justify-center py-24 text-center">
                  <p className="text-[14.5px] font-medium text-[var(--text-secondary)]">
                    {hasFilters ? '没有符合筛选条件的动态' : '当前缓存中还没有普通动态'}
                  </p>
                  {hasFilters && (
                    <button
                      type="button"
                      onClick={() => void applyFilters('', '', '')}
                      className="mt-3 rounded-lg bg-[var(--bg-subtle)] px-3.5 py-1.5 text-[13px] font-medium text-[var(--text-primary)] hover:bg-[var(--bg-hover)] cursor-pointer"
                    >
                      查看全部动态
                    </button>
                  )}
                </div>
              )
            ) : (
              <>
                {posts.map((post, idx) => {
                  const ym = yearMonthLabel(post.timestamp);
                  const prevYm = idx > 0 ? yearMonthLabel(posts[idx - 1].timestamp) : '';
                  const showDivider = idx === 0 || ym !== prevYm;
                  return (
                    <div key={post.post_id}>
                      {showDivider && (
                        <div className="sticky top-0 z-10 -mx-2 bg-[var(--bg-canvas)]/88 px-2 py-2 backdrop-blur-md">
                          <span className="inline-flex items-center rounded-full bg-[var(--bg-subtle)] px-3 py-0.5 text-[12px] font-semibold tracking-tight text-[var(--text-secondary)]">
                            {ym}
                          </span>
                        </div>
                      )}
                      <MomentsPostCard
                        post={post}
                        avatarUrl={avatarUrl}
                        accountId={status?.account_id || ''}
                        generation={status?.source_generation || 0}
                        previewRevision={revision}
                        albumId={album.id}
                        highlightQuery={query}
                        highlighted={highlightedPostId === post.post_id}
                      />
                    </div>
                  );
                })}

                <div className="flex flex-col items-center gap-2 pt-8">
                  {nextCursor ? (
                    <button
                      type="button"
                      disabled={loading}
                      onClick={() => void loadMore()}
                      className="inline-flex h-9 items-center gap-2 rounded-full border border-[var(--border-subtle)] bg-[var(--bg-elevated)] px-5 text-[13px] font-medium text-[var(--text-primary)] shadow-[var(--shadow-soft)] hover:bg-[var(--bg-hover)] transition-colors cursor-pointer disabled:opacity-50"
                    >
                      {loading && <Loader2 className="h-3.5 w-3.5 animate-spin" />}
                      <span>{loading ? '正在加载更多…' : `加载更多动态（已读 ${posts.length} / ${total}）`}</span>
                    </button>
                  ) : (
                    <p className="text-[12px] text-[var(--text-tertiary)]">
                      {prevCursor
                        ? '已读到当前范围末尾，可向上读取前面的动态'
                        : `已完整呈现当前范围的全部 ${total} 条动态`}
                    </p>
                  )}
                </div>
              </>
            )}
          </div>
        )}
      </div>

      {/* 右下角磨砂「回到顶部」悬浮按钮 */}
      <AnimatePresence>
        {showBackTop && (
          <motion.button
            type="button"
            aria-label="回到顶部"
            title="回到顶部"
            initial={{ opacity: 0, scale: 0.88, y: 10 }}
            animate={{ opacity: 1, scale: 1, y: 0 }}
            exit={{ opacity: 0, scale: 0.9, y: 8 }}
            transition={{ type: 'spring', stiffness: 460, damping: 32 }}
            onClick={() => feedRef.current?.scrollTo({ top: 0, behavior: 'smooth' })}
            className="apple-glass absolute right-6 bottom-6 z-20 flex h-10 w-10 items-center justify-center rounded-full border border-[var(--border-subtle)] text-[var(--text-primary)] shadow-[var(--shadow-float)] hover:scale-105 transition-transform cursor-pointer"
          >
            <ArrowUp className="h-4 w-4" />
          </motion.button>
        )}
      </AnimatePresence>
    </div>
  );
}
