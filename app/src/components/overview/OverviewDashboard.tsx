/**
 * Apple Bento Grid + Aceternity Spotlight 风格「记忆概览」数据洞察视图：
 * - 并行汇总本机朋友圈与聊天目录（不扫描真实账号、纯复用已连接缓存）；
 * - 4 格光标跟随微光 KPI 卡 + Top 6 相册/会话热榜直跳 + 交互式月度发布柱图（点击柱条直达该月动态）。
 */
import { useEffect, useState, type ReactNode } from 'react';
import { motion } from 'motion/react';
import {
  ArrowUpRight,
  BarChart3,
  Camera,
  Image as ImageIcon,
  Loader2,
  MessageSquare,
  Users,
} from 'lucide-react';
import { buildBinaryMediaUrl, rpc } from '@/lib/api';
import { cn } from '@/lib/utils';
import { useArchiveStore } from '@/store/useArchiveStore';
import type { ArchiveItem, BackendStatus, ChatConversation, Job, MomentsMonthsPage } from '@/types/archive';
import { SlidingNumber } from '@/components/motion/SlidingNumber';
import { ArchiveAvatar } from '@/components/ui/ArchiveAvatar';

interface OverviewSnapshot {
  momentsAlbums: ArchiveItem[];
  momentsTotal: number;
  momentsRevision: string;
  chatConversations: ChatConversation[];
  chatTotal: number;
  chatRevision: string;
  featuredAlbum: ArchiveItem | null;
  featuredMonths: MomentsMonthsPage | null;
}

/** 克制极简平面统计卡片（无光标发光与过度浮雕阴影）。 */
function SpotlightCard({
  children,
  className,
}: {
  children: ReactNode;
  className?: string;
}) {
  return (
    <div
      className={cn(
        'rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-elevated)] p-5 transition-colors hover:border-[var(--border-subtle)]',
        className,
      )}
    >
      <div className="h-full">{children}</div>
    </div>
  );
}

export function OverviewDashboard({
  onJumpToDomainItem,
  onJumpToMonth,
}: {
  onJumpToDomainItem: (domain: 'moments' | 'chat', itemId: string) => void;
  onJumpToMonth: (albumId: string, month: string) => void;
}) {
  const status = useArchiveStore(s => s.status);
  const [loading, setLoading] = useState(true);
  const [data, setData] = useState<OverviewSnapshot | null>(null);

  useEffect(() => {
    if (!status?.connected) return;
    let alive = true;
    const binding = { account_id: status.account_id, source_generation: status.source_generation };

    async function waitBrief(job: Job | null | undefined) {
      if (!job) return;
      const deadline = Date.now() + 20000;
      while (alive && Date.now() < deadline) {
        const latest = await rpc<Job>('get_job', { job_id: job.id });
        if (['succeeded', 'partial', 'failed', 'cancelled'].includes(latest.state)) return;
        await new Promise(r => setTimeout(r, 150));
      }
    }

    async function loadOverview() {
      setLoading(true);
      try {
        // 若此前切页已触发后台任务，先等待其结束再读取，避免并发重复启动触发 busy
        const runningJob = useArchiveStore.getState().activeJob;
        if (runningJob) {
          await waitBrief(runningJob);
        }
        if (!alive) return;

        // 并行准备朋友圈与聊天统计摘要
        const [momentsListRes, chatStatusRes] = await Promise.all([
          rpc<{ items: ArchiveItem[]; total: number; loaded: boolean; preview_revision?: string | null }>('list', {
            ...binding,
            domain: 'moments',
            offset: 0,
            limit: 100,
          }),
          rpc<BackendStatus['chat_cache']>('chat.status', binding),
        ]);

        let momentsItems = momentsListRes.items;
        let momentsTotal = momentsListRes.total;
        let momentsRevision = momentsListRes.preview_revision || '';

        if (!momentsListRes.loaded) {
          const job = await rpc<Job>('start_job', { ...binding, domain: 'moments', action: 'read' });
          await waitBrief(job);
          const refreshed = await rpc<{ items: ArchiveItem[]; total: number; preview_revision?: string | null }>('list', {
            ...binding,
            domain: 'moments',
            offset: 0,
            limit: 100,
          });
          momentsItems = refreshed.items;
          momentsTotal = refreshed.total;
          momentsRevision = refreshed.preview_revision || '';
        }

        let chatRevision = chatStatusRes.cache_revision || '';
        if (!chatStatusRes.ready || !chatRevision) {
          const job = await rpc<Job>('chat.prepare_cache', { ...binding, load_mode: 'on_demand' });
          await waitBrief(job);
          const refreshedStatus = await rpc<BackendStatus['chat_cache']>('chat.status', binding);
          chatRevision = refreshedStatus.cache_revision || '';
        }

        let chatConversations: ChatConversation[] = [];
        let chatTotal = 0;
        if (chatRevision) {
          const convPage = await rpc<{ items: ChatConversation[]; total: number }>('chat.conversations', {
            ...binding,
            cache_revision: chatRevision,
            order: 'count',
            offset: 0,
            limit: 100,
          });
          chatConversations = convPage.items;
          chatTotal = convPage.total;
        }

        // 选取动态最多的一本相册展示月度活跃柱状图
        const sortedAlbums = [...momentsItems].sort((a, b) => (b.counts?.posts ?? 0) - (a.counts?.posts ?? 0));
        const featuredAlbum = sortedAlbums[0] || null;
        let featuredMonths: MomentsMonthsPage | null = null;
        if (featuredAlbum && momentsRevision) {
          try {
            const prep = await rpc<{ preview_revision: string; job: Job | null }>('moments.prepare_album', {
              ...binding,
              album_id: featuredAlbum.id,
            });
            await waitBrief(prep.job);
            const rev = prep.preview_revision || momentsRevision;
            featuredMonths = await rpc<MomentsMonthsPage>('moments.months', {
              ...binding,
              preview_revision: rev,
              album_id: featuredAlbum.id,
            });
            momentsRevision = rev;
          } catch {
            // 月度统计非阻断项
          }
        }

        if (!alive) return;
        setData({
          momentsAlbums: sortedAlbums,
          momentsTotal,
          momentsRevision,
          chatConversations,
          chatTotal,
          chatRevision,
          featuredAlbum,
          featuredMonths,
        });
      } catch {
        // 切页并发或取消导致的读取中断静默收尾，不向全局抛出未捕获拒绝
      } finally {
        if (alive) setLoading(false);
      }
    }

    void loadOverview();
    return () => {
      alive = false;
    };
  }, [status?.connected, status?.account_id, status?.source_generation]);

  if (!status?.connected) return null;

  const accountId = status.account_id;
  const generation = status.source_generation;

  const totalPosts = data?.momentsAlbums.reduce((sum, item) => sum + (item.counts?.posts ?? 0), 0) || 0;
  const totalMedia = data?.momentsAlbums.reduce((sum, item) => sum + (item.counts?.media ?? 0), 0) || 0;
  const totalMessages = data?.chatConversations.reduce((sum, item) => sum + (item.message_count ?? 0), 0) || 0;
  const groupCount = data?.chatConversations.filter(c => c.is_group).length || 0;

  const topAlbums = (data?.momentsAlbums || []).slice(0, 6);
  const maxAlbumPosts = Math.max(1, ...topAlbums.map(a => a.counts?.posts ?? 0));

  const topChats = (data?.chatConversations || []).slice(0, 6);
  const maxChatMessages = Math.max(1, ...topChats.map(c => c.message_count ?? 0));

  const chartMonths = [...(data?.featuredMonths?.items || [])].slice(0, 12).reverse();
  const maxMonthPosts = Math.max(1, ...chartMonths.map(m => m.post_count));

  return (
    <div className="h-full overflow-y-auto bg-[var(--bg-canvas)] px-8 py-7">
      <div className="mx-auto max-w-[960px] pb-12">
        {/* 顶栏标题 */}
        <div className="flex flex-wrap items-end justify-between gap-4 pb-6">
          <div>
            <p className="text-[12px] font-medium text-[var(--text-tertiary)]">数据概览</p>
            <h1 className="mt-1 text-[22px] font-semibold tracking-tight text-[var(--text-primary)]">
              {status.account?.title || '当前微信账号'}
            </h1>
            <p className="mt-1 text-[13px] text-[var(--text-secondary)]">
              点击任意排行或月份柱条即可直接跳转阅读。
            </p>
          </div>
          {loading && (
            <div className="inline-flex items-center gap-2 rounded-full bg-[var(--bg-subtle)] px-3 py-1.5 text-[12px] text-[var(--text-secondary)]">
              <Loader2 className="h-3.5 w-3.5 animate-spin text-[var(--accent)]" />
              <span>正在汇总统计…</span>
            </div>
          )}
        </div>

        {/* 4 格核心 KPI Spotlight 卡 */}
        <motion.div
          initial={{ opacity: 0, y: 10 }}
          animate={{ opacity: 1, y: 0 }}
          transition={{ duration: 0.32, ease: [0.22, 1, 0.36, 1] }}
          className="grid grid-cols-2 gap-3.5 lg:grid-cols-4"
        >
          <SpotlightCard>
            <div className="flex items-center justify-between text-[var(--text-tertiary)]">
              <span className="text-[12.5px] font-medium">朋友圈动态</span>
              <Camera className="h-4 w-4 text-[var(--accent)]" />
            </div>
            <div className="mt-3 text-[28px] font-semibold tracking-tight text-[var(--text-primary)]">
              <SlidingNumber value={totalPosts} />
            </div>
            <div className="mt-1 text-[12px] text-[var(--text-tertiary)]">
              分布在 {data?.momentsTotal ?? 0} 本好友相册
            </div>
          </SpotlightCard>

          <SpotlightCard>
            <div className="flex items-center justify-between text-[var(--text-tertiary)]">
              <span className="text-[12.5px] font-medium">照片与视频封面</span>
              <ImageIcon className="h-4 w-4 text-[#30d158]" />
            </div>
            <div className="mt-3 text-[28px] font-semibold tracking-tight text-[var(--text-primary)]">
              <SlidingNumber value={totalMedia} />
            </div>
            <div className="mt-1 text-[12px] text-[var(--text-tertiary)]">支持照片墙画廊与沉浸灯箱</div>
          </SpotlightCard>

          <SpotlightCard>
            <div className="flex items-center justify-between text-[var(--text-tertiary)]">
              <span className="text-[12.5px] font-medium">聊天会话</span>
              <Users className="h-4 w-4 text-[#ff9f0a]" />
            </div>
            <div className="mt-3 text-[28px] font-semibold tracking-tight text-[var(--text-primary)]">
              <SlidingNumber value={data?.chatTotal ?? 0} />
            </div>
            <div className="mt-1 text-[12px] text-[var(--text-tertiary)]">
              含 {groupCount} 个群聊与 {Math.max(0, (data?.chatConversations.length || 0) - groupCount)} 个单聊
            </div>
          </SpotlightCard>

          <SpotlightCard>
            <div className="flex items-center justify-between text-[var(--text-tertiary)]">
              <span className="text-[12.5px] font-medium">已统计消息</span>
              <MessageSquare className="h-4 w-4 text-[#af52de]" />
            </div>
            <div className="mt-3 text-[28px] font-semibold tracking-tight text-[var(--text-primary)]">
              <SlidingNumber value={totalMessages} />
            </div>
            <div className="mt-1 text-[12px] text-[var(--text-tertiary)]">按需建立索引，支持六格式归档</div>
          </SpotlightCard>
        </motion.div>

        {/* 双列热榜 Bento 卡 */}
        <div className="mt-4 grid grid-cols-1 gap-4 lg:grid-cols-2">
          {/* 朋友圈相册榜 */}
          <SpotlightCard>
            <div className="mb-4 flex items-center justify-between">
              <div>
                <h2 className="text-[15px] font-semibold text-[var(--text-primary)]">朋友圈相册排行</h2>
                <p className="text-[12px] text-[var(--text-tertiary)]">按可读取动态条数排序，点击即刻阅读</p>
              </div>
              <Camera className="h-4 w-4 text-[var(--text-tertiary)]" />
            </div>
            {topAlbums.length === 0 ? (
              <div className="py-10 text-center text-[13px] text-[var(--text-tertiary)]">
                {loading ? '正在整理相册排行…' : '暂无可展示的朋友圈相册'}
              </div>
            ) : (
              <div className="flex flex-col gap-2">
                {topAlbums.map(album => {
                  const posts = album.counts?.posts ?? 0;
                  const pct = Math.max(6, Math.round((posts / maxAlbumPosts) * 100));
                  const assetId = album.moments_avatar?.asset_id || album.avatar_asset_id;
                  const avatarUrl =
                    data?.momentsRevision && assetId
                      ? buildBinaryMediaUrl('moments-asset', {
                          account_id: accountId,
                          source_generation: generation,
                          preview_revision: data.momentsRevision,
                          album_id: album.id,
                          asset_id: assetId,
                        })
                      : '';
                  return (
                    <button
                      key={album.id}
                      type="button"
                      onClick={() => onJumpToDomainItem('moments', album.id)}
                      className="group flex items-center gap-3 rounded-xl px-2.5 py-2 text-left hover:bg-[var(--bg-hover)] transition-colors cursor-pointer"
                    >
                      <ArchiveAvatar src={avatarUrl} title={album.title} size="sm" />
                      <div className="min-w-0 flex-1">
                        <div className="flex items-center justify-between gap-2">
                          <span className="truncate text-[13.5px] font-medium text-[var(--text-primary)]">
                            {album.title}
                          </span>
                          <span className="inline-flex shrink-0 items-center gap-1 text-[12px] text-[var(--text-secondary)] tabular-nums">
                            {posts} 条
                            <ArrowUpRight className="h-3 w-3 opacity-0 group-hover:opacity-100 transition-opacity text-[var(--accent)]" />
                          </span>
                        </div>
                        <div className="mt-1.5 h-1.5 w-full overflow-hidden rounded-full bg-[var(--bg-subtle)]">
                          <div
                            className="h-full rounded-full bg-[var(--accent)]/75 transition-all duration-500"
                            style={{ width: `${pct}%` }}
                          />
                        </div>
                      </div>
                    </button>
                  );
                })}
              </div>
            )}
          </SpotlightCard>

          {/* 聊天最常联系榜 */}
          <SpotlightCard>
            <div className="mb-4 flex items-center justify-between">
              <div>
                <h2 className="text-[15px] font-semibold text-[var(--text-primary)]">高频聊天会话</h2>
                <p className="text-[12px] text-[var(--text-tertiary)]">按会话消息量排序，点击直达消息流</p>
              </div>
              <MessageSquare className="h-4 w-4 text-[var(--text-tertiary)]" />
            </div>
            {topChats.length === 0 ? (
              <div className="py-10 text-center text-[13px] text-[var(--text-tertiary)]">
                {loading ? '正在整理会话统计…' : '暂无可展示的聊天会话'}
              </div>
            ) : (
              <div className="flex flex-col gap-2">
                {topChats.map(conv => {
                  const count = conv.message_count ?? 0;
                  const pct = Math.max(6, Math.round((count / maxChatMessages) * 100));
                  const avatarUrl =
                    data?.chatRevision && conv.username
                      ? buildBinaryMediaUrl('chat-avatar', {
                          account_id: accountId,
                          source_generation: generation,
                          cache_revision: data.chatRevision,
                          conversation_id: conv.id,
                          source_username: conv.username,
                        })
                      : '';
                  return (
                    <button
                      key={conv.id}
                      type="button"
                      onClick={() => onJumpToDomainItem('chat', conv.id)}
                      className="group flex items-center gap-3 rounded-xl px-2.5 py-2 text-left hover:bg-[var(--bg-hover)] transition-colors cursor-pointer"
                    >
                      <ArchiveAvatar src={avatarUrl} title={conv.title} size="sm" />
                      <div className="min-w-0 flex-1">
                        <div className="flex items-center justify-between gap-2">
                          <div className="flex min-w-0 items-center gap-1.5">
                            <span className="truncate text-[13.5px] font-medium text-[var(--text-primary)]">
                              {conv.title}
                            </span>
                            {conv.is_group && (
                              <span className="shrink-0 rounded bg-[var(--bg-subtle)] px-1.5 py-0.5 text-[10px] text-[var(--text-tertiary)]">
                                群聊
                              </span>
                            )}
                          </div>
                          <span className="inline-flex shrink-0 items-center gap-1 text-[12px] text-[var(--text-secondary)] tabular-nums">
                            {count} 条
                            <ArrowUpRight className="h-3 w-3 opacity-0 group-hover:opacity-100 transition-opacity text-[var(--accent)]" />
                          </span>
                        </div>
                        <div className="mt-1.5 h-1.5 w-full overflow-hidden rounded-full bg-[var(--bg-subtle)]">
                          <div
                            className="h-full rounded-full bg-[#30d158]/80 transition-all duration-500"
                            style={{ width: `${pct}%` }}
                          />
                        </div>
                      </div>
                    </button>
                  );
                })}
              </div>
            )}
          </SpotlightCard>
        </div>

        {/* 底部交互式月度发布趋势柱图 */}
        {data?.featuredAlbum && chartMonths.length > 0 && (
          <SpotlightCard className="mt-4">
            <div className="mb-5 flex items-center justify-between gap-4">
              <div>
                <h2 className="text-[15px] font-semibold text-[var(--text-primary)]">
                  月度发布脉络 · {data.featuredAlbum.title}
                </h2>
                <p className="text-[12px] text-[var(--text-tertiary)]">
                  展示最近 {chartMonths.length} 个有记录的月份，点击柱条直接定位该月动态
                </p>
              </div>
              <BarChart3 className="h-4 w-4 text-[var(--text-tertiary)]" />
            </div>

            <div className="flex h-[156px] items-end gap-2.5 pt-4">
              {chartMonths.map(entry => {
                const heightPct = Math.max(12, Math.round((entry.post_count / maxMonthPosts) * 100));
                return (
                  <button
                    key={entry.month}
                    type="button"
                    title={`${entry.month}：${entry.post_count} 条动态（点击直达）`}
                    onClick={() => onJumpToMonth(data.featuredAlbum!.id, entry.month)}
                    className="group flex h-full flex-1 flex-col items-center justify-end gap-1.5 cursor-pointer"
                  >
                    <span className="text-[11px] font-medium text-[var(--text-tertiary)] group-hover:text-[var(--accent)] transition-colors tabular-nums">
                      {entry.post_count}
                    </span>
                    <div className="flex w-full max-w-[36px] flex-1 items-end">
                      <div
                        style={{ height: `${heightPct}%` }}
                        className="w-full rounded-t-lg bg-[var(--accent)]/70 group-hover:bg-[var(--accent)] transition-all duration-300"
                      />
                    </div>
                    <span className="text-[10.5px] text-[var(--text-tertiary)] tabular-nums">
                      {entry.month.slice(2)}
                    </span>
                  </button>
                );
              })}
            </div>
          </SpotlightCard>
        )}
      </div>
    </div>
  );
}
