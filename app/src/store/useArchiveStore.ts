/**
 * 细粒度 Zustand 业务状态管理（v2 增强版）：
 * - 完整覆盖朋友圈阅读位置记忆、双向锚点加载、月份导航与全文筛选；
 * - 完整覆盖聊天目录筛选/排序、交互式日历、定位上下文返回栈、长文分段展开与本机媒体打开；
 * - 完整支持批量多选与阅读核对分离、隐藏勾选统计与导出任务结果查看。
 */
import { create } from 'zustand';
import {
  ApiFailure,
  isTerminalJob,
  openExternalUrl,
  openLocalPath,
  quitForUpdate,
  reloadApplication,
  rpc,
  subscribeBackendEvents,
  supportsHostManagedUpdate,
} from '@/lib/api';
import {
  MAX_CACHED_CHAT_MESSAGES,
  MAX_CACHED_MOMENTS_POSTS,
  readCache,
  type ChatReadingReturnSnapshot,
  type OverviewSnapshotCache,
} from '@/lib/readCache';
import type {
  Account,
  ArchiveDomain,
  ArchiveItem,
  ArchiveScope,
  BackendError,
  BackendStatus,
  ChatConversation,
  ChatConversationDetail,
  ChatDatesPage,
  ChatListKind,
  ChatListOrder,
  ChatMediaFilterKind,
  ChatMediaGalleryItem,
  ChatMediaListPage,
  ChatMessage,
  Description,
  Discovery,
  ExportFormat,
  Job,
  LightboxItem,
  MediaOpenResult,
  MessagePage,
  MomentsAlbum,
  MomentsMonthsPage,
  MomentsPost,
  MomentsPostsPage,
  RecordScope,
  Settings,
  ThemeMode,
  UpdateStatus,
  WechatProcess,
} from '@/types/archive';

type ChatReadingSnapshot = ChatReadingReturnSnapshot;

interface MomentsReadingMemory {
  albumId: string;
  revision: string;
  query: string;
  dateFrom: string;
  dateTo: string;
  anchorPostId: string | null;
}

interface ArchiveState {
  // 环境与偏好
  ready: boolean;
  initializing: boolean;
  theme: ThemeMode;
  reducedMotion: boolean;
  autoLoadRemoteThumbs: boolean;
  autoCheckUpdates: boolean;
  sidebarWidth: number;
  commandOpen: boolean;
  resultDialogJob: Job | null;
  toastMessage: { id: number; text: string } | null;

  // 应用内更新与热更状态
  updateStatus: UpdateStatus | null;
  updateDialogOpen: boolean;
  updateBannerDismissedVersion: string;

  // 后台与来源状态
  description: Description | null;
  status: BackendStatus | null;
  accounts: Account[];
  processes: WechatProcess[];
  accountId: string;
  pid: number;
  discovering: boolean;

  // 目录与域状态
  domain: ArchiveDomain;
  items: ArchiveItem[];
  total: number;
  listQuery: string;
  chatKind: ChatListKind;
  chatOrder: ChatListOrder;
  listLoaded: boolean;
  listLoading: boolean;
  nextOffset: number | null;
  currentItemId: string | null;
  lastAlbumId: string | null;
  lastConversationId: string | null;

  // 批量选择（与阅读、筛选解耦）
  batchMode: boolean;
  selectedMap: Record<string, ArchiveItem>;

  // 朋友圈阅读切片
  momentsRevision: string;
  momentsAlbum: MomentsAlbum | null;
  momentsPosts: MomentsPost[];
  momentsTotal: number;
  momentsLoading: boolean;
  momentsNextCursor: string | null;
  momentsPrevCursor: string | null;
  momentsQuery: string;
  momentsDateFrom: string;
  momentsDateTo: string;
  momentsMonths: MomentsMonthsPage | null;
  momentsError: BackendError | null;
  momentsAnchorTarget: { seq: number; postId: string | null } | null;

  // 聊天阅读切片
  chatRevision: string;
  activeConversation: ChatConversation | null;
  messages: ChatMessage[];
  messageTotal: number;
  messagesLoading: boolean;
  messagesLoadingOlder: boolean;
  messagesLoadingNewer: boolean;
  messagesNextCursor: string | null;
  messagesPrevCursor: string | null;
  chatQuery: string;
  chatDateFrom: string;
  chatDateTo: string;
  chatDates: ChatDatesPage | null;
  chatDatesLoading: boolean;
  conversationDetail: ChatConversationDetail | null;
  conversationDetailLoading: boolean;
  /** 按账号持久化保存的用户本人 sender_username（用于真实模式下将本人消息靠右展示） */
  selfSenderByAccount: Record<string, string>;
  /** 右侧「图片与视频」画廊面板状态 */
  chatMediaPanelOpen: boolean;
  chatMediaKind: ChatMediaFilterKind;
  chatMediaItems: ChatMediaGalleryItem[];
  chatMediaTotal: number;
  chatMediaImageCount: number;
  chatMediaVideoCount: number;
  chatMediaNextOffset: number | null;
  chatMediaLoading: boolean;
  chatMediaActiveId: string | null;
  chatReturnStack: ChatReadingSnapshot[];
  chatScrollPolicy: {
    seq: number;
    mode: 'bottom' | 'top' | 'highlight' | 'anchor-top' | 'restore-scroll';
    targetId?: string;
    scrollTop?: number;
  };

  // 导出与设置
  settings: Settings;
  exportFormats: ExportFormat[];
  exportRecordScope: RecordScope;
  exportDateFrom: string;
  exportDateTo: string;

  // 任务与灵动岛状态
  activeJob: Job | null;
  lastFinishedJob: Job | null;
  islandDismissed: boolean;
  error: BackendError | null;

  // 沉浸式灯箱
  lightbox: { items: LightboxItem[]; index: number } | null;

  // 动作
  setTheme: (theme: ThemeMode) => void;
  setReducedMotion: (reduced: boolean) => void;
  setAutoLoadRemoteThumbs: (enabled: boolean) => void;
  setAutoCheckUpdates: (enabled: boolean) => void;
  setSidebarWidth: (width: number) => void;
  setCommandOpen: (open: boolean) => void;
  setUpdateDialogOpen: (open: boolean) => void;
  dismissUpdateBanner: () => void;
  checkForUpdates: (force?: boolean, silent?: boolean) => Promise<UpdateStatus | null>;
  applyUpdate: () => Promise<void>;
  installAndRestartUpdate: () => Promise<void>;
  rollbackHotUi: () => Promise<void>;
  cancelUpdateDownload: () => Promise<void>;
  openResultDialog: (job: Job | null) => void;
  showToast: (text: string) => void;
  bootstrap: () => Promise<() => void>;
  discover: () => Promise<void>;
  selectAccount: (accountId: string) => Promise<void>;
  setPid: (pid: number) => void;
  connect: () => Promise<void>;
  disconnect: () => Promise<void>;
  setDomain: (domain: ArchiveDomain, preferredItemId?: string) => Promise<void>;
  setChatKind: (kind: ChatListKind) => Promise<void>;
  setChatOrder: (order: ChatListOrder) => Promise<void>;
  refreshList: () => Promise<void>;
  searchList: (query: string) => Promise<void>;
  loadMoreList: () => Promise<void>;
  openItem: (id: string) => Promise<void>;
  loadOverviewSnapshot: (force?: boolean) => Promise<OverviewSnapshotCache | null>;

  // 朋友圈阅读操作
  applyMomentsFilters: (query: string, dateFrom: string, dateTo: string) => Promise<void>;
  loadMoreMoments: () => Promise<void>;
  loadPreviousMoments: () => Promise<void>;
  loadMomentsMonths: () => Promise<void>;
  rememberMomentsAnchor: (postId: string) => void;

  // 聊天阅读操作
  applyChatFilters: (query: string, dateFrom: string, dateTo: string) => Promise<void>;
  jumpToChatDate: (date: string) => Promise<void>;
  jumpToChatLatest: () => Promise<void>;
  loadOlderMessages: () => Promise<number>;
  loadNewerMessages: () => Promise<number>;
  loadChatDates: (month?: string) => Promise<void>;
  loadConversationDetail: () => Promise<void>;
  setChatSelfSender: (username: string | null, displayName?: string) => void;
  toggleChatMediaPanel: (next?: boolean) => Promise<void>;
  setChatMediaKind: (kind: ChatMediaFilterKind) => Promise<void>;
  loadChatMediaList: (kind?: ChatMediaFilterKind, append?: boolean) => Promise<void>;
  jumpToChatMediaMessage: (messageId: string) => Promise<void>;
  locateChatMessage: (messageId: string, isQuote?: boolean) => Promise<void>;
  returnToPreviousChatPosition: () => void;
  rememberChatScrollTop: (conversationId: string, scrollTop: number) => void;
  expandChatRecord: (messageId: string) => Promise<string | null>;
  openChatMediaFile: (messageId: string) => Promise<void>;

  // 批量选择与导出
  toggleBatchMode: (next?: boolean) => void;
  toggleSelect: (item: ArchiveItem) => void;
  selectAllVisible: () => void;
  clearSelection: () => void;
  setExportFormats: (formats: ExportFormat[]) => void;
  setExportRecordScope: (scope: RecordScope) => void;
  setExportDateRange: (from: string, to: string) => void;
  saveSettings: (patch: Partial<Settings>) => Promise<boolean>;
  startExport: (scope: ArchiveScope, outputOverride?: string) => Promise<boolean>;
  cancelActiveJob: () => Promise<void>;
  dismissIsland: () => void;
  clearError: () => void;

  // 灯箱
  openLightbox: (items: LightboxItem[], index?: number) => void;
  setLightboxIndex: (index: number) => void;
  closeLightbox: () => void;
}

const jobWaiters = new Map<string, Set<(job: Job) => void>>();
const momentsMemory = new Map<string, MomentsReadingMemory>();
const chatScrollPositions = new Map<string, number>();
const silentlyCancelledJobIds = new Set<string>();
const PREEMPTIBLE_JOB_KINDS = new Set([
  'prepare_conversation',
  'prepare_moments_album',
  'prepare_cache',
  'read',
]);
let sourceEpoch = 0;
let listRequestSeq = 0;
let momentsRequestSeq = 0;
let chatRequestSeq = 0;
let chatMediaRequestSeq = 0;
let overviewRequestSeq = 0;
let toastCounter = 0;
let anchorSeq = 0;
let chatScrollSeq = 0;

function jobTargetKey(job: Job | null | undefined): string | null {
  if (!job) return null;
  const plan = (job.plan || {}) as Record<string, unknown>;
  if (job.kind === 'read') return `read:${job.domain}`;
  if (job.kind === 'prepare_cache') {
    return `prepare_cache:${job.domain}:${String(plan.load_mode || 'on_demand')}`;
  }
  if (job.kind === 'prepare_conversation') {
    const rev = String(plan.cache_revision || '');
    const convId = String(plan.conversation_id || '');
    return rev && convId ? `prepare_conversation:${rev}:${convId}` : null;
  }
  if (job.kind === 'prepare_moments_album') {
    const rev = String(plan.preview_revision || '');
    const albumId = String(plan.album_id || '');
    return rev && albumId ? `prepare_moments_album:${rev}:${albumId}` : null;
  }
  return null;
}

function notifyJobWaiters(job: Job) {
  const listeners = jobWaiters.get(job.id);
  if (!listeners) return;
  for (const fn of listeners) fn(job);
}

async function waitForJobTerminal(initial: Job): Promise<Job> {
  if (isTerminalJob(initial)) return initial;
  return new Promise<Job>((resolve, reject) => {
    let done = false;
    let pollTimer: ReturnType<typeof setInterval> | undefined;

    const finish = (job: Job) => {
      if (done) return;
      done = true;
      if (pollTimer) clearInterval(pollTimer);
      const set = jobWaiters.get(initial.id);
      set?.delete(onUpdate);
      if (set && set.size === 0) jobWaiters.delete(initial.id);
      resolve(job);
    };

    const onUpdate = (job: Job) => {
      if (isTerminalJob(job)) finish(job);
    };

    if (!jobWaiters.has(initial.id)) jobWaiters.set(initial.id, new Set());
    jobWaiters.get(initial.id)!.add(onUpdate);

    pollTimer = setInterval(async () => {
      try {
        const latest = await rpc<Job>('get_job', { job_id: initial.id });
        const silent = silentlyCancelledJobIds.has(latest.id);
        useArchiveStore.setState(s => ({
          activeJob: isTerminalJob(latest) ? (s.activeJob?.id === latest.id ? null : s.activeJob) : latest,
          lastFinishedJob: isTerminalJob(latest) && !silent ? latest : s.lastFinishedJob,
        }));
        if (isTerminalJob(latest)) {
          silentlyCancelledJobIds.delete(latest.id);
          finish(latest);
        }
      } catch (err) {
        if (!done) {
          done = true;
          if (pollTimer) clearInterval(pollTimer);
          reject(err);
        }
      }
    }, 350);
  });
}

function toBackendError(err: unknown): BackendError {
  if (err instanceof ApiFailure) return { code: err.code, message: err.message };
  if (err instanceof Error) return { code: 'operation_failed', message: err.message };
  return { code: 'operation_failed', message: '操作未能完成，请重试。' };
}

function loadSavedTheme(): ThemeMode {
  try {
    const saved = localStorage.getItem('wechat-archive-v2-theme');
    if (saved === 'light' || saved === 'dark' || saved === 'system') return saved;
  } catch { /* 忽略 */ }
  return 'system';
}

function loadSavedSidebarWidth(): number {
  try {
    const raw = Number(localStorage.getItem('wechat-archive-v2-sidebar-width'));
    if (Number.isFinite(raw) && raw >= 220 && raw <= 420) return Math.round(raw);
  } catch { /* 忽略 */ }
  return 286;
}

function loadSavedReducedMotion(): boolean {
  try {
    return localStorage.getItem('wechat-archive-v2-reduced-motion') === '1';
  } catch {
    return false;
  }
}

function loadSavedAutoLoadThumbs(): boolean {
  try {
    // 默认开启自动加载缩略图，避免用户逐张手动点击；仅当显式关闭（'0'）时退回手动模式
    return localStorage.getItem('wechat-archive-v2-auto-load-thumbs') !== '0';
  } catch {
    return true;
  }
}

function loadSavedAutoCheckUpdates(): boolean {
  try {
    return localStorage.getItem('wechat-archive-v2-auto-check-updates') !== '0';
  } catch {
    return true;
  }
}

const SELF_SENDERS_STORAGE_KEY = 'wechat-archive-v2-self-senders';

function loadSavedSelfSenders(): Record<string, string> {
  try {
    const raw = localStorage.getItem(SELF_SENDERS_STORAGE_KEY);
    if (!raw) return {};
    const parsed = JSON.parse(raw) as unknown;
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return {};
    const clean: Record<string, string> = {};
    for (const [key, val] of Object.entries(parsed as Record<string, unknown>)) {
      if (typeof key === 'string' && typeof val === 'string' && key && val) {
        clean[key] = val;
      }
    }
    return clean;
  } catch {
    return {};
  }
}

function saveSelfSenders(map: Record<string, string>): void {
  try {
    localStorage.setItem(SELF_SENDERS_STORAGE_KEY, JSON.stringify(map));
  } catch {
    /* 忽略本地存储空间受限等异常 */
  }
}

export const useArchiveStore = create<ArchiveState>((set, get) => {
  function requireBinding() {
    const status = get().status;
    if (!status?.connected) throw new ApiFailure({ code: 'not_connected', message: '请先连接微信账号。' });
    readCache.syncScope(status.account_id, status.source_generation);
    return { account_id: status.account_id, source_generation: status.source_generation };
  }

  /** 将当前正在阅读的聊天会话或朋友圈相册现场写入多级内存缓存，便于切回时零请求秒恢复。 */
  function saveCurrentReadingSnapshot() {
    const s = get();
    if (!s.status?.connected) return;
    readCache.syncScope(s.status.account_id, s.status.source_generation);

    if (s.chatRevision && s.activeConversation && !s.messagesLoading && s.messages.length > 0) {
      const convKey = readCache.chatConvKey(s.chatRevision, s.activeConversation.id);
      if (s.messages.length <= MAX_CACHED_CHAT_MESSAGES) {
        readCache.chatSessions.set(convKey, {
          conversation: s.activeConversation,
          messages: s.messages,
          messageTotal: s.messageTotal,
          nextCursor: s.messagesNextCursor,
          prevCursor: s.messagesPrevCursor,
          query: s.chatQuery,
          dateFrom: s.chatDateFrom,
          dateTo: s.chatDateTo,
          returnStack: s.chatReturnStack,
          scrollTop: chatScrollPositions.get(convKey) ?? null,
        });
      }
    }

    if (s.momentsRevision && s.momentsAlbum && !s.momentsLoading && s.momentsPosts.length > 0) {
      const albumKey = readCache.momentsAlbumKey(s.momentsRevision, s.momentsAlbum.id);
      if (s.momentsPosts.length <= MAX_CACHED_MOMENTS_POSTS) {
        const mem = momentsMemory.get(s.momentsAlbum.id);
        readCache.momentsAlbums.set(albumKey, {
          album: s.momentsAlbum,
          posts: s.momentsPosts,
          total: s.momentsTotal,
          nextCursor: s.momentsNextCursor,
          prevCursor: s.momentsPrevCursor,
          query: s.momentsQuery,
          dateFrom: s.momentsDateFrom,
          dateTo: s.momentsDateTo,
          anchorPostId: mem && mem.revision === s.momentsRevision ? mem.anchorPostId : null,
        });
      }
    }
  }

  /**
   * 静默抢占旧的只读准备任务：
   * 当用户快速切换会话/相册/Tab 时，若后台正在执行另一个可安全中断的只读准备任务
   * （如 prepare_conversation / prepare_moments_album / prepare_cache / read），
   * 先自动取消并等待其收尾，彻底避免向用户弹出「当前任务尚未结束」报错；
   * 若后台运行的是导出或连接任务，则不强行打断，返回 false 由上层友好提示。
   */
  async function preemptOldReadJobIfPossible(
    targetKey: string | null,
    candidateJob: Job | null | undefined,
    isStale: () => boolean,
  ): Promise<'proceed' | 'stale' | 'blocked_export'> {
    if (!candidateJob || isTerminalJob(candidateJob)) return 'proceed';
    if (targetKey && jobTargetKey(candidateJob) === targetKey && !candidateJob.cancel_requested) {
      return 'proceed';
    }
    if (!PREEMPTIBLE_JOB_KINDS.has(candidateJob.kind)) {
      return 'blocked_export';
    }
    silentlyCancelledJobIds.add(candidateJob.id);
    try {
      await rpc<Job>('cancel', { job_id: candidateJob.id });
    } catch {
      // 任务可能刚好已结束，继续等待终态即可
    }
    try {
      await waitForJobTerminal(candidateJob);
    } catch {
      // 忽略旧任务终态查询异常
    } finally {
      silentlyCancelledJobIds.delete(candidateJob.id);
    }
    return isStale() ? 'stale' : 'proceed';
  }

  /** 统一执行需要后端任务槽位的只读准备调用：自动处理旧准备任务抢占与瞬时 busy 重试。 */
  async function runPreemptiblePrepRpc<T>(
    targetKey: string | null,
    invoke: () => Promise<T>,
    isStale: () => boolean,
  ): Promise<T | null> {
    const initialCheck = await preemptOldReadJobIfPossible(targetKey, get().activeJob, isStale);
    if (initialCheck === 'stale') return null;
    if (initialCheck === 'blocked_export') {
      throw new ApiFailure({
        code: 'export_in_progress',
        message: '正在执行导出或连接任务；已加载过的内容可直接浏览，新条目请等待当前任务完成后读取。',
      });
    }

    for (let attempt = 0; attempt < 4; attempt += 1) {
      if (isStale()) return null;
      try {
        return await invoke();
      } catch (err) {
        if (!(err instanceof ApiFailure) || err.code !== 'busy') {
          throw err;
        }
        // 向后端拉取权威 active_job，判断能否安全抢占或等待收尾
        let serverJob: Job | null = null;
        try {
          const latestStatus = await rpc<BackendStatus>('status');
          serverJob = latestStatus.active_job && !isTerminalJob(latestStatus.active_job)
            ? latestStatus.active_job
            : null;
          set({ activeJob: serverJob });
        } catch {
          serverJob = get().activeJob;
        }
        if (isStale()) return null;
        if (!serverJob) {
          // 旧任务刚好在这一瞬间收尾，短停后重试
          await new Promise(resolve => setTimeout(resolve, 60));
          continue;
        }
        if (targetKey && jobTargetKey(serverJob) === targetKey && !serverJob.cancel_requested) {
          await waitForJobTerminal(serverJob);
          continue;
        }
        const decision = await preemptOldReadJobIfPossible(targetKey, serverJob, isStale);
        if (decision === 'stale') return null;
        if (decision === 'blocked_export') {
          throw new ApiFailure({
            code: 'export_in_progress',
            message: '正在执行导出或连接任务；已加载过的内容可直接浏览，新条目请等待当前任务完成后读取。',
          });
        }
      }
    }
    throw new ApiFailure({ code: 'busy', message: '后台正在处理上一次切换，请稍后再试。' });
  }

  async function loadCurrentDomainList(
    query = get().listQuery,
    offset = 0,
    append = false,
    preferredItemId?: string,
  ) {
    const captured = sourceEpoch;
    const reqSeq = ++listRequestSeq;
    const status = get().status;
    if (!status?.connected) return;
    readCache.syncScope(status.account_id, status.source_generation);
    const binding = { account_id: status.account_id, source_generation: status.source_generation };
    const domain = get().domain;
    const isStale = () => captured !== sourceEpoch || reqSeq !== listRequestSeq || get().domain !== domain;

    // 首屏无偏移加载优先命中客户端多级目录缓存，切 Tab 或切回原筛选零请求秒恢复
    if (!append && offset === 0) {
      if (domain === 'moments' && get().momentsRevision) {
        const cached = readCache.momentsLists.get(readCache.momentsListKey(get().momentsRevision, query));
        if (cached) {
          set({
            items: cached.items,
            total: cached.total,
            listLoaded: true,
            listLoading: false,
            nextOffset: cached.nextOffset,
            error: null,
          });
          const desiredId = preferredItemId
            || (get().lastAlbumId && cached.items.some(i => i.id === get().lastAlbumId) ? get().lastAlbumId : cached.items[0]?.id);
          if (desiredId && get().currentItemId !== desiredId) {
            void get().openItem(desiredId);
          }
          return;
        }
      } else if (domain === 'chat' && get().chatRevision) {
        const cached = readCache.chatLists.get(
          readCache.chatListKey(get().chatRevision, get().chatKind, get().chatOrder, query),
        );
        if (cached) {
          set({
            items: cached.items,
            total: cached.total,
            listLoaded: true,
            listLoading: false,
            nextOffset: cached.nextOffset,
            error: null,
          });
          const desiredId = preferredItemId
            || (get().lastConversationId && cached.items.some(i => i.id === get().lastConversationId)
              ? get().lastConversationId
              : cached.items[0]?.id);
          if (desiredId && get().currentItemId !== desiredId) {
            void get().openItem(desiredId);
          }
          return;
        }
      }
    }

    set({ listLoading: true, error: null });

    try {
      if (domain === 'moments') {
        let listing = await rpc<{
          items: ArchiveItem[];
          total: number;
          loaded: boolean;
          preview_revision?: string | null;
        }>('list', { ...binding, domain: 'moments', offset, limit: 120, query });

        if (!listing.loaded && offset === 0 && !query) {
          const readJob = await runPreemptiblePrepRpc(
            'read:moments',
            () => rpc<Job>('start_job', { ...binding, domain: 'moments', action: 'read' }),
            isStale,
          );
          if (!readJob || isStale()) return;
          set({ activeJob: readJob, islandDismissed: false });
          const finished = await waitForJobTerminal(readJob);
          if (isStale()) return;
          if (finished.state === 'cancelled') return;
          if (finished.state === 'failed') {
            throw new ApiFailure(finished.error || { code: 'read_failed', message: '读取朋友圈目录失败。' });
          }
          listing = await rpc('list', { ...binding, domain: 'moments', offset: 0, limit: 120, query });
        }
        if (isStale()) return;
        const merged = append ? [...get().items, ...listing.items] : listing.items;
        const nextRevision = listing.preview_revision || get().momentsRevision;
        const nextOffset = merged.length < listing.total ? merged.length : null;
        if (nextRevision) {
          readCache.momentsLists.set(readCache.momentsListKey(nextRevision, query), {
            items: merged,
            total: listing.total,
            nextOffset,
            revision: nextRevision,
          });
        }
        set({
          items: merged,
          total: listing.total,
          listLoaded: true,
          listLoading: false,
          nextOffset,
          momentsRevision: nextRevision,
        });
        if (!append && merged.length > 0) {
          const targetId = preferredItemId
            || (get().currentItemId && merged.some(i => i.id === get().currentItemId) ? get().currentItemId : null)
            || (get().lastAlbumId && merged.some(i => i.id === get().lastAlbumId) ? get().lastAlbumId : merged[0].id);
          if (targetId && get().currentItemId !== targetId) {
            void get().openItem(targetId);
          }
        }
      } else {
        let revision = get().chatRevision;
        if (!revision) {
          let chatStatus = await rpc<BackendStatus['chat_cache']>('chat.status', binding);
          if (!chatStatus.ready || !chatStatus.cache_revision) {
            const prepJob = await runPreemptiblePrepRpc(
              'prepare_cache:chat:on_demand',
              () => rpc<Job>('chat.prepare_cache', { ...binding, load_mode: 'on_demand' }),
              isStale,
            );
            if (!prepJob || isStale()) return;
            set({ activeJob: prepJob, islandDismissed: false });
            const finished = await waitForJobTerminal(prepJob);
            if (isStale()) return;
            if (finished.state === 'cancelled') return;
            if (finished.state === 'failed') {
              throw new ApiFailure(finished.error || { code: 'chat_prepare_failed', message: '准备聊天目录失败。' });
            }
            chatStatus = await rpc<BackendStatus['chat_cache']>('chat.status', binding);
          }
          if (isStale()) return;
          revision = chatStatus.cache_revision || '';
        }
        const page = await rpc<{
          items: ChatConversation[];
          total: number;
          next_offset: number | null;
        }>('chat.conversations', {
          ...binding,
          cache_revision: revision,
          query: query || undefined,
          kind: get().chatKind,
          order: get().chatOrder,
          offset,
          limit: 120,
        });
        if (isStale()) return;
        const merged = append ? [...get().items, ...page.items] : page.items;
        if (revision) {
          readCache.chatLists.set(
            readCache.chatListKey(revision, get().chatKind, get().chatOrder, query),
            {
              items: merged,
              total: page.total,
              nextOffset: page.next_offset,
              revision,
            },
          );
        }
        set({
          chatRevision: revision,
          items: merged,
          total: page.total,
          listLoaded: true,
          listLoading: false,
          nextOffset: page.next_offset,
        });
        if (!append && merged.length > 0) {
          const targetId = preferredItemId
            || (get().currentItemId && merged.some(i => i.id === get().currentItemId) ? get().currentItemId : null)
            || (get().lastConversationId && merged.some(i => i.id === get().lastConversationId)
              ? get().lastConversationId
              : merged[0].id);
          if (targetId && get().currentItemId !== targetId) {
            void get().openItem(targetId);
          }
        }
      }
    } catch (err) {
      if (captured === sourceEpoch && reqSeq === listRequestSeq) {
        set({ listLoading: false, error: toBackendError(err) });
      }
    }
  }

  return {
    ready: false,
    initializing: true,
    theme: loadSavedTheme(),
    reducedMotion: loadSavedReducedMotion(),
    autoLoadRemoteThumbs: loadSavedAutoLoadThumbs(),
    autoCheckUpdates: loadSavedAutoCheckUpdates(),
    sidebarWidth: loadSavedSidebarWidth(),
    commandOpen: false,
    resultDialogJob: null,
    toastMessage: null,

    updateStatus: null,
    updateDialogOpen: false,
    updateBannerDismissedVersion: '',

    description: null,
    status: null,
    accounts: [],
    processes: [],
    accountId: '',
    pid: 0,
    discovering: false,

    domain: 'moments',
    items: [],
    total: 0,
    listQuery: '',
    chatKind: 'all',
    chatOrder: 'recent',
    listLoaded: false,
    listLoading: false,
    nextOffset: null,
    currentItemId: null,
    lastAlbumId: null,
    lastConversationId: null,

    batchMode: false,
    selectedMap: {},

    momentsRevision: '',
    momentsAlbum: null,
    momentsPosts: [],
    momentsTotal: 0,
    momentsLoading: false,
    momentsNextCursor: null,
    momentsPrevCursor: null,
    momentsQuery: '',
    momentsDateFrom: '',
    momentsDateTo: '',
    momentsMonths: null,
    momentsError: null,
    momentsAnchorTarget: null,

    chatRevision: '',
    activeConversation: null,
    messages: [],
    messageTotal: 0,
    messagesLoading: false,
    messagesLoadingOlder: false,
    messagesLoadingNewer: false,
    messagesNextCursor: null,
    messagesPrevCursor: null,
    chatQuery: '',
    chatDateFrom: '',
    chatDateTo: '',
    chatDates: null,
    chatDatesLoading: false,
    conversationDetail: null,
    conversationDetailLoading: false,
    selfSenderByAccount: loadSavedSelfSenders(),
    chatMediaPanelOpen: false,
    chatMediaKind: 'all',
    chatMediaItems: [],
    chatMediaTotal: 0,
    chatMediaImageCount: 0,
    chatMediaVideoCount: 0,
    chatMediaNextOffset: null,
    chatMediaLoading: false,
    chatMediaActiveId: null,
    chatReturnStack: [],
    chatScrollPolicy: { seq: 0, mode: 'bottom' },

    settings: { output: '', watch: false, analysis: true },
    exportFormats: ['html'],
    exportRecordScope: 'all',
    exportDateFrom: '',
    exportDateTo: '',

    activeJob: null,
    lastFinishedJob: null,
    islandDismissed: false,
    error: null,

    lightbox: null,

    setTheme(theme) {
      try { localStorage.setItem('wechat-archive-v2-theme', theme); } catch { /* 忽略 */ }
      set({ theme });
    },

    setReducedMotion(reducedMotion) {
      try { localStorage.setItem('wechat-archive-v2-reduced-motion', reducedMotion ? '1' : '0'); } catch { /* 忽略 */ }
      set({ reducedMotion });
    },

    setAutoLoadRemoteThumbs(autoLoadRemoteThumbs) {
      try { localStorage.setItem('wechat-archive-v2-auto-load-thumbs', autoLoadRemoteThumbs ? '1' : '0'); } catch { /* 忽略 */ }
      set({ autoLoadRemoteThumbs });
    },

    setAutoCheckUpdates(autoCheckUpdates) {
      try { localStorage.setItem('wechat-archive-v2-auto-check-updates', autoCheckUpdates ? '1' : '0'); } catch { /* 忽略 */ }
      set({ autoCheckUpdates });
    },

    setUpdateDialogOpen(updateDialogOpen) {
      set({ updateDialogOpen });
    },

    dismissUpdateBanner() {
      const ver = get().updateStatus?.latest?.version || get().updateStatus?.staged_version || 'dismissed';
      set({ updateBannerDismissedVersion: ver });
    },

    async checkForUpdates(force = true, silent = false) {
      try {
        const result = await rpc<UpdateStatus>('update.check', { force });
        set({ updateStatus: result });
        if (result.has_update && result.latest?.version) {
          // 无论手动检查还是启动自动检查，检测到新版本均自动弹出更新内容提示弹窗
          const dismissed = get().updateBannerDismissedVersion;
          if (!silent || dismissed !== result.latest.version) {
            set({ updateDialogOpen: true });
          }
        } else if (!silent) {
          if (result.state === 'error' && result.error?.message) {
            get().showToast(result.error.message);
          } else if (result.state === 'up_to_date') {
            get().showToast(result.message || `当前已是最新版本 v${result.effective_version}`);
          }
        }
        return result;
      } catch (err) {
        if (!silent) get().showToast(toBackendError(err).message);
        return null;
      }
    },

    async applyUpdate() {
      const current = get().updateStatus;
      if (current?.update_mode === 'manual' && current.latest?.release_url) {
        await openExternalUrl(current.latest.release_url);
        return;
      }
      try {
        const updated = await rpc<UpdateStatus>('update.apply');
        set({ updateStatus: updated });
      } catch (err) {
        get().showToast(toBackendError(err).message);
      }
    },

    async installAndRestartUpdate() {
      const current = get().updateStatus;
      if (!current) return;
      if (current.state === 'ready_reload') {
        reloadApplication();
        return;
      }
      if (current.state === 'ready_restart') {
        try {
          const hostManaged = supportsHostManagedUpdate();
          const res = await rpc<{
            scheduled: boolean;
            host_managed?: boolean;
            script_path?: string;
            manual_dir?: string;
            message?: string;
          }>('update.install_restart', { host_managed: hostManaged });
          if (res.scheduled) {
            get().showToast(res.message || '正在安装更新并自动重启…');
            setTimeout(() => {
              void quitForUpdate(res.host_managed ? res.script_path : undefined);
            }, 150);
          } else if (res.manual_dir) {
            get().showToast(res.message || '已打开升级包目录，请手动覆盖后重启');
            await openLocalPath(res.manual_dir);
          }
        } catch (err) {
          get().showToast(toBackendError(err).message);
        }
      }
    },

    async rollbackHotUi() {
      try {
        const updated = await rpc<UpdateStatus>('update.rollback_ui');
        set({ updateStatus: updated });
        get().showToast('已恢复随包内置界面，正在刷新…');
        setTimeout(() => reloadApplication(), 350);
      } catch (err) {
        get().showToast(toBackendError(err).message);
      }
    },

    async cancelUpdateDownload() {
      try {
        const updated = await rpc<UpdateStatus>('update.cancel');
        set({ updateStatus: updated });
      } catch {
        // 忽略取消异常
      }
    },

    setSidebarWidth(width) {
      const clamped = Math.max(220, Math.min(420, Math.round(width)));
      try { localStorage.setItem('wechat-archive-v2-sidebar-width', String(clamped)); } catch { /* 忽略 */ }
      set({ sidebarWidth: clamped });
    },

    setCommandOpen(commandOpen) {
      set({ commandOpen });
    },

    openResultDialog(resultDialogJob) {
      set({ resultDialogJob });
    },

    showToast(text) {
      const id = ++toastCounter;
      set({ toastMessage: { id, text } });
      setTimeout(() => {
        if (get().toastMessage?.id === id) set({ toastMessage: null });
      }, 2200);
    },

    async bootstrap() {
      set({ initializing: true, error: null });
      const unsubscribe = subscribeBackendEvents(packet => {
        if (packet.event === 'job' && packet.data) {
          const job = packet.data as Job;
          const terminal = isTerminalJob(job);
          const silent = silentlyCancelledJobIds.has(job.id);
          set(s => ({
            activeJob: terminal ? (s.activeJob?.id === job.id ? null : s.activeJob) : job,
            lastFinishedJob: terminal && !silent ? job : s.lastFinishedJob,
            islandDismissed: terminal && !silent ? false : s.islandDismissed,
          }));
          if (terminal) silentlyCancelledJobIds.delete(job.id);
          notifyJobWaiters(job);
        } else if (packet.event === 'update' && packet.data) {
          set({ updateStatus: packet.data as UpdateStatus });
        }
      });

      let updateTimer: ReturnType<typeof setTimeout> | undefined;
      try {
        const [description, status, updateStatus] = await Promise.all([
          rpc<Description>('describe'),
          rpc<BackendStatus>('status'),
          rpc<UpdateStatus>('update.status').catch(() => null),
        ]);
        set({
          ready: true,
          initializing: false,
          description,
          status,
          updateStatus,
          accountId: status.account_id || '',
          pid: status.pid || 0,
          settings: status.settings || description.settings,
          activeJob: status.active_job && !isTerminalJob(status.active_job) ? status.active_job : null,
        });

        // 每次正常启动默认检查仓库 CHANGELOG.md 最新版本，有更新时自动弹出更新内容提示弹窗
        if (!description.demo && get().autoCheckUpdates) {
          updateTimer = setTimeout(() => {
            void get().checkForUpdates(true, true);
          }, 800);
        }

        if (status.connected) {
          await loadCurrentDomainList('', 0, false);
        } else if (description.demo) {
          await get().discover();
        }
      } catch (err) {
        set({ ready: false, initializing: false, error: toBackendError(err) });
      }
      return () => {
        if (updateTimer) clearTimeout(updateTimer);
        unsubscribe();
      };
    },

    async discover() {
      set({ discovering: true, error: null });
      try {
        const result = await rpc<Discovery>('discover');
        const nextAccount = result.selected_account_id || result.items[0]?.id || '';
        const nextPid = result.processes[0]?.pid || 0;
        set({
          discovering: false,
          accounts: result.items,
          processes: result.processes,
          accountId: nextAccount,
          pid: nextPid,
          error: result.process_error || null,
        });
      } catch (err) {
        set({ discovering: false, error: toBackendError(err) });
      }
    },

    async selectAccount(accountId) {
      set({ accountId, error: null });
      try {
        const status = await rpc<BackendStatus>('select_account', { account_id: accountId });
        set({ status });
      } catch (err) {
        set({ error: toBackendError(err) });
      }
    },

    setPid(pid) {
      set({ pid });
    },

    async connect() {
      const { accountId, pid } = get();
      if (!accountId) {
        set({ error: { code: 'no_account', message: '请先发现并选择一个微信账号。' } });
        return;
      }
      sourceEpoch += 1;
      momentsMemory.clear();
      chatScrollPositions.clear();
      readCache.clearAll();
      const captured = sourceEpoch;
      set({ error: null, islandDismissed: false });
      try {
        const params: Record<string, unknown> = { account_id: accountId };
        if (pid > 0) params.pid = pid;
        const job = await rpc<Job>('connect', params);
        set({ activeJob: job });
        const finished = await waitForJobTerminal(job);
        if (captured !== sourceEpoch) return;
        if (finished.state === 'failed') {
          throw new ApiFailure(finished.error || { code: 'connect_failed', message: '连接微信账号失败。' });
        }
        const status = await rpc<BackendStatus>('status');
        set({
          status,
          items: [],
          total: 0,
          listLoaded: false,
          currentItemId: null,
          lastAlbumId: null,
          lastConversationId: null,
          selectedMap: {},
          momentsAlbum: null,
          momentsPosts: [],
          momentsMonths: null,
          activeConversation: null,
          messages: [],
          chatDates: null,
          conversationDetail: null,
          chatMediaItems: [],
          chatMediaTotal: 0,
          chatMediaImageCount: 0,
          chatMediaVideoCount: 0,
          chatMediaNextOffset: null,
          chatMediaActiveId: null,
          chatReturnStack: [],
        });
        await loadCurrentDomainList('', 0, false);
      } catch (err) {
        if (captured === sourceEpoch) set({ error: toBackendError(err) });
      }
    },

    async disconnect() {
      sourceEpoch += 1;
      momentsMemory.clear();
      chatScrollPositions.clear();
      readCache.clearAll();
      set({ error: null });
      try {
        const status = await rpc<BackendStatus>('disconnect');
        set({
          status,
          items: [],
          total: 0,
          listLoaded: false,
          currentItemId: null,
          lastAlbumId: null,
          lastConversationId: null,
          selectedMap: {},
          batchMode: false,
          momentsRevision: '',
          momentsAlbum: null,
          momentsPosts: [],
          momentsMonths: null,
          chatRevision: '',
          activeConversation: null,
          messages: [],
          chatDates: null,
          chatMediaPanelOpen: false,
          chatMediaItems: [],
          chatMediaTotal: 0,
          chatMediaImageCount: 0,
          chatMediaVideoCount: 0,
          chatMediaNextOffset: null,
          chatMediaActiveId: null,
          chatReturnStack: [],
          lightbox: null,
          resultDialogJob: null,
        });
      } catch (err) {
        set({ error: toBackendError(err) });
      }
    },

    async setDomain(domain, preferredItemId) {
      if (domain === get().domain) {
        if (preferredItemId && get().currentItemId !== preferredItemId) {
          await get().openItem(preferredItemId);
        }
        return;
      }
      // 离开当前域前保存正在阅读的会话/相册快照，切回来零请求瞬时恢复
      saveCurrentReadingSnapshot();
      const cachedRevision = domain === 'moments' ? get().momentsRevision : get().chatRevision;
      const cachedList = cachedRevision
        ? domain === 'moments'
          ? readCache.momentsLists.get(readCache.momentsListKey(cachedRevision, ''))
          : readCache.chatLists.get(readCache.chatListKey(cachedRevision, get().chatKind, get().chatOrder, ''))
        : undefined;
      set({
        domain,
        items: cachedList ? cachedList.items : [],
        total: cachedList ? cachedList.total : 0,
        listQuery: '',
        listLoaded: Boolean(cachedList),
        nextOffset: cachedList ? cachedList.nextOffset : null,
        currentItemId: null,
        batchMode: false,
        selectedMap: {},
        error: null,
      });
      if (get().status?.connected) {
        await loadCurrentDomainList('', 0, false, preferredItemId);
      }
    },

    async setChatKind(chatKind) {
      if (chatKind === get().chatKind) return;
      set({ chatKind });
      if (get().domain === 'chat' && get().status?.connected) {
        await loadCurrentDomainList(get().listQuery, 0, false);
      }
    },

    async setChatOrder(chatOrder) {
      if (chatOrder === get().chatOrder) return;
      set({ chatOrder });
      if (get().domain === 'chat' && get().status?.connected) {
        await loadCurrentDomainList(get().listQuery, 0, false);
      }
    },

    async refreshList() {
      const status = get().status;
      if (!status?.connected) return;
      const binding = requireBinding();
      const captured = sourceEpoch;
      const domain = get().domain;
      const isStale = () => captured !== sourceEpoch || get().domain !== domain;
      try {
        if (domain === 'moments') {
          momentsMemory.clear();
          readCache.clearMoments();
          const readJob = await runPreemptiblePrepRpc(
            'read:moments',
            () => rpc<Job>('start_job', { ...binding, domain: 'moments', action: 'read' }),
            isStale,
          );
          if (!readJob || isStale()) return;
          set({ activeJob: readJob, islandDismissed: false, momentsRevision: '' });
          const finished = await waitForJobTerminal(readJob);
          if (isStale() || finished.state === 'cancelled') return;
        } else {
          chatScrollPositions.clear();
          readCache.clearChat();
          const prepJob = await runPreemptiblePrepRpc(
            'prepare_cache:chat:on_demand',
            () => rpc<Job>('chat.prepare_cache', { ...binding, load_mode: 'on_demand' }),
            isStale,
          );
          if (!prepJob || isStale()) return;
          set({ activeJob: prepJob, islandDismissed: false, chatRevision: '' });
          const finished = await waitForJobTerminal(prepJob);
          if (isStale() || finished.state === 'cancelled') return;
        }
        await loadCurrentDomainList(get().listQuery, 0, false);
      } catch (err) {
        if (!isStale()) set({ error: toBackendError(err) });
      }
    },

    async searchList(query) {
      set({ listQuery: query });
      await loadCurrentDomainList(query, 0, false);
    },

    async loadMoreList() {
      const next = get().nextOffset;
      if (next === null || get().listLoading) return;
      await loadCurrentDomainList(get().listQuery, next, true);
    },

    async openItem(id) {
      const captured = sourceEpoch;
      const binding = requireBinding();
      const domain = get().domain;

      // 重复点击当前已打开且未在加载中的同一相册/会话，直接免重复请求
      if (
        get().currentItemId === id
        && ((domain === 'chat' && get().activeConversation?.id === id && !get().messagesLoading)
          || (domain === 'moments' && get().momentsAlbum?.id === id && !get().momentsLoading))
      ) {
        return;
      }

      // 切走前保存上一个会话/相册的阅读快照
      saveCurrentReadingSnapshot();
      set({ currentItemId: id, error: null });

      if (domain === 'moments') {
        const reqSeq = ++momentsRequestSeq;
        const isStale = () => captured !== sourceEpoch || reqSeq !== momentsRequestSeq || get().currentItemId !== id;
        const currentRev = get().momentsRevision;

        // 命中朋友圈相册阅读缓存，0 RPC 瞬时恢复
        if (currentRev) {
          const albumKey = readCache.momentsAlbumKey(currentRev, id);
          const cachedSnap = readCache.momentsAlbums.get(albumKey);
          if (cachedSnap) {
            set({
              lastAlbumId: id,
              momentsAlbum: cachedSnap.album,
              momentsPosts: cachedSnap.posts,
              momentsTotal: cachedSnap.total,
              momentsNextCursor: cachedSnap.nextCursor,
              momentsPrevCursor: cachedSnap.prevCursor,
              momentsQuery: cachedSnap.query,
              momentsDateFrom: cachedSnap.dateFrom,
              momentsDateTo: cachedSnap.dateTo,
              momentsMonths: readCache.momentsMonths.get(albumKey) || null,
              momentsAnchorTarget: { seq: ++anchorSeq, postId: cachedSnap.anchorPostId },
              momentsError: null,
              momentsLoading: false,
            });
            return;
          }
        }

        const saved = momentsMemory.get(id);
        set({
          lastAlbumId: id,
          momentsLoading: true,
          momentsError: null,
          momentsMonths: currentRev ? readCache.momentsMonths.get(readCache.momentsAlbumKey(currentRev, id)) || null : null,
        });
        try {
          let revision = currentRev;
          let albumMeta: MomentsAlbum | undefined = revision
            ? readCache.preparedAlbums.get(readCache.momentsAlbumKey(revision, id))
            : undefined;

          if (!albumMeta) {
            const prep = await runPreemptiblePrepRpc(
              revision ? `prepare_moments_album:${revision}:${id}` : null,
              () => rpc<{
                ready: boolean;
                preview_revision: string;
                album: MomentsAlbum;
                job: Job | null;
              }>('moments.prepare_album', { ...binding, album_id: id }),
              isStale,
            );
            if (!prep || isStale()) return;
            if (prep.job) {
              set({ activeJob: prep.job, islandDismissed: false });
              const finished = await waitForJobTerminal(prep.job);
              if (isStale()) return;
              if (finished.state === 'cancelled') {
                set({ momentsLoading: false });
                return;
              }
              if (finished.state === 'failed') {
                throw new ApiFailure(finished.error || { code: 'prepare_failed', message: '准备朋友圈相册失败。' });
              }
            }
            revision = prep.preview_revision || revision;
            albumMeta = prep.album;
            if (revision) {
              readCache.preparedAlbums.set(readCache.momentsAlbumKey(revision, id), albumMeta);
            }
          }
          if (isStale()) return;

          // 若存在同 revision 下的阅读位置记忆，使用 anchor_id 恢复上次阅读位置
          const validMemory = saved && saved.revision === revision ? saved : null;
          const params: Record<string, unknown> = {
            ...binding,
            preview_revision: revision,
            album_id: id,
            limit: 24,
          };
          if (validMemory?.query) params.query = validMemory.query;
          if (validMemory?.dateFrom) params.date_from = validMemory.dateFrom;
          if (validMemory?.dateTo) params.date_to = validMemory.dateTo;
          if (validMemory?.anchorPostId) params.anchor_id = validMemory.anchorPostId;

          let page: MomentsPostsPage;
          try {
            page = await rpc<MomentsPostsPage>('moments.posts', params);
          } catch (anchorErr) {
            // 若记忆锚点失效，平滑降级从首条加载
            if (validMemory?.anchorPostId) {
              delete params.anchor_id;
              page = await rpc<MomentsPostsPage>('moments.posts', params);
            } else {
              throw anchorErr;
            }
          }

          if (isStale()) return;
          if (revision && page.items.length <= MAX_CACHED_MOMENTS_POSTS) {
            readCache.momentsAlbums.set(readCache.momentsAlbumKey(revision, id), {
              album: albumMeta,
              posts: page.items,
              total: page.total,
              nextCursor: page.next_cursor,
              prevCursor: page.previous_cursor || null,
              query: validMemory?.query || '',
              dateFrom: validMemory?.dateFrom || '',
              dateTo: validMemory?.dateTo || '',
              anchorPostId: validMemory?.anchorPostId || null,
            });
          }
          set({
            momentsRevision: revision,
            momentsAlbum: albumMeta,
            momentsPosts: page.items,
            momentsTotal: page.total,
            momentsNextCursor: page.next_cursor,
            momentsPrevCursor: page.previous_cursor || null,
            momentsQuery: validMemory?.query || '',
            momentsDateFrom: validMemory?.dateFrom || '',
            momentsDateTo: validMemory?.dateTo || '',
            momentsAnchorTarget: { seq: ++anchorSeq, postId: validMemory?.anchorPostId || null },
            momentsLoading: false,
          });
        } catch (err) {
          if (!isStale()) {
            set({ momentsLoading: false, momentsError: toBackendError(err) });
          }
        }
      } else {
        const reqSeq = ++chatRequestSeq;
        const isStale = () => captured !== sourceEpoch || reqSeq !== chatRequestSeq || get().currentItemId !== id;
        const cacheRevision = get().chatRevision;
        const convKey = cacheRevision ? readCache.chatConvKey(cacheRevision, id) : '';

        // 命中聊天会话阅读快照缓存，0 RPC 瞬时恢复消息流、滚动位置、日历与会话详情
        if (convKey) {
          const cachedSnap = readCache.chatSessions.get(convKey);
          if (cachedSnap) {
            const cachedLatestDates = readCache.chatDates.get(readCache.chatDatesKey(cacheRevision, id));
            const cachedDetail = readCache.chatDetails.get(convKey);
            set({
              lastConversationId: id,
              activeConversation: cachedSnap.conversation,
              messages: cachedSnap.messages,
              messageTotal: cachedSnap.messageTotal,
              messagesNextCursor: cachedSnap.nextCursor,
              messagesPrevCursor: cachedSnap.prevCursor,
              chatQuery: cachedSnap.query,
              chatDateFrom: cachedSnap.dateFrom,
              chatDateTo: cachedSnap.dateTo,
              chatDates: cachedLatestDates || null,
              chatDatesLoading: false,
              conversationDetail: cachedDetail || null,
              conversationDetailLoading: false,
              chatReturnStack: cachedSnap.returnStack,
              chatScrollPolicy:
                cachedSnap.scrollTop !== null
                  ? { seq: ++chatScrollSeq, mode: 'restore-scroll', scrollTop: cachedSnap.scrollTop }
                  : { seq: ++chatScrollSeq, mode: 'bottom' },
              messagesLoading: false,
              messagesLoadingOlder: false,
              messagesLoadingNewer: false,
              chatMediaActiveId: null,
            });
            if (get().chatMediaPanelOpen) {
              void get().loadChatMediaList(get().chatMediaKind, false);
            }
            return;
          }
        }

        set({
          lastConversationId: id,
          messagesLoading: true,
          messagesLoadingOlder: false,
          messagesLoadingNewer: false,
          chatQuery: '',
          chatDateFrom: '',
          chatDateTo: '',
          chatDates: cacheRevision ? readCache.chatDates.get(readCache.chatDatesKey(cacheRevision, id)) || null : null,
          conversationDetail: convKey ? readCache.chatDetails.get(convKey) || null : null,
          chatMediaItems: [],
          chatMediaTotal: 0,
          chatMediaImageCount: 0,
          chatMediaVideoCount: 0,
          chatMediaNextOffset: null,
          chatMediaActiveId: null,
          chatReturnStack: [],
        });
        try {
          let conversationMeta = convKey ? readCache.preparedConversations.get(convKey) : undefined;
          if (!conversationMeta) {
            const prep = await runPreemptiblePrepRpc(
              cacheRevision ? `prepare_conversation:${cacheRevision}:${id}` : null,
              () => rpc<{
                ready: boolean;
                conversation: ChatConversation;
                job: Job | null;
              }>('chat.prepare_conversation', {
                ...binding,
                cache_revision: cacheRevision,
                conversation_id: id,
              }),
              isStale,
            );
            if (!prep || isStale()) return;
            if (prep.job) {
              set({ activeJob: prep.job, islandDismissed: false });
              const finished = await waitForJobTerminal(prep.job);
              if (isStale()) return;
              if (finished.state === 'cancelled') {
                set({ messagesLoading: false });
                return;
              }
              if (finished.state === 'failed') {
                throw new ApiFailure(finished.error || { code: 'prepare_failed', message: '读取所选会话失败。' });
              }
              const resultCount = (finished.result as Record<string, unknown> | null)?.message_count;
              conversationMeta = {
                ...prep.conversation,
                records_ready: true,
                counts_exact: true,
                ...(typeof resultCount === 'number' ? { message_count: resultCount } : {}),
              };
            } else {
              conversationMeta = { ...prep.conversation, records_ready: true };
            }
            if (convKey) {
              readCache.preparedConversations.set(convKey, conversationMeta);
            }
          }
          if (isStale()) return;
          const page = await rpc<MessagePage>('chat.messages', {
            ...binding,
            cache_revision: cacheRevision,
            conversation_id: id,
            limit: 80,
            direction: 'backward',
          });
          if (isStale()) return;
          const updatedConv: ChatConversation = {
            ...conversationMeta,
            message_count: page.total,
            records_ready: true,
            counts_exact: true,
          };
          if (convKey) {
            readCache.preparedConversations.set(convKey, updatedConv);
            readCache.chatSessions.set(convKey, {
              conversation: updatedConv,
              messages: page.items,
              messageTotal: page.total,
              nextCursor: page.next_cursor,
              prevCursor: page.previous_cursor || null,
              query: '',
              dateFrom: '',
              dateTo: '',
              returnStack: [],
              scrollTop: null,
            });
          }
          // 顺带同步左侧列表里该会话的精确消息条数，消除“消息数按需读取”提示
          set(s => ({
            activeConversation: updatedConv,
            items: s.items.map(item =>
              item.id === id
                ? { ...item, message_count: page.total, counts_exact: true, records_ready: true }
                : item,
            ),
            messages: page.items,
            messageTotal: page.total,
            messagesNextCursor: page.next_cursor,
            messagesPrevCursor: page.previous_cursor || null,
            chatScrollPolicy: { seq: ++chatScrollSeq, mode: 'bottom' },
            messagesLoading: false,
          }));
          if (get().chatMediaPanelOpen) {
            void get().loadChatMediaList(get().chatMediaKind, false);
          }
        } catch (err) {
          if (!isStale()) {
            set({ messagesLoading: false, error: toBackendError(err) });
          }
        }
      }
    },

    async loadOverviewSnapshot(force = false) {
      const status = get().status;
      if (!status?.connected) return null;
      const binding = requireBinding();
      const captured = sourceEpoch;
      const reqSeq = ++overviewRequestSeq;
      const isStale = () => captured !== sourceEpoch || reqSeq !== overviewRequestSeq;

      const cacheKey = `${status.account_id}#${status.source_generation}#${get().momentsRevision}#${get().chatRevision}`;
      if (!force && readCache.overview && readCache.overview.key === cacheKey) {
        return readCache.overview;
      }

      try {
        // 复用已缓存的朋友圈目录与 revision，避免重复读取
        let momentsRevision = get().momentsRevision;
        let momentsItems: ArchiveItem[] = [];
        let momentsTotal = 0;

        const cachedMomentsList = momentsRevision
          ? readCache.momentsLists.get(readCache.momentsListKey(momentsRevision, ''))
          : undefined;
        if (cachedMomentsList && !force) {
          momentsItems = cachedMomentsList.items;
          momentsTotal = cachedMomentsList.total;
        } else {
          let momentsListRes = await rpc<{
            items: ArchiveItem[];
            total: number;
            loaded: boolean;
            preview_revision?: string | null;
          }>('list', { ...binding, domain: 'moments', offset: 0, limit: 120 });
          if (isStale()) return null;

          if (!momentsListRes.loaded) {
            const job = await runPreemptiblePrepRpc(
              'read:moments',
              () => rpc<Job>('start_job', { ...binding, domain: 'moments', action: 'read' }),
              isStale,
            );
            if (!job || isStale()) return null;
            set({ activeJob: job, islandDismissed: false });
            const finished = await waitForJobTerminal(job);
            if (isStale() || finished.state === 'cancelled') return null;
            momentsListRes = await rpc('list', { ...binding, domain: 'moments', offset: 0, limit: 120 });
            if (isStale()) return null;
          }
          momentsItems = momentsListRes.items;
          momentsTotal = momentsListRes.total;
          momentsRevision = momentsListRes.preview_revision || momentsRevision;
          if (momentsRevision) {
            readCache.momentsLists.set(readCache.momentsListKey(momentsRevision, ''), {
              items: momentsItems,
              total: momentsTotal,
              nextOffset: momentsItems.length < momentsTotal ? momentsItems.length : null,
              revision: momentsRevision,
            });
            set({ momentsRevision });
          }
        }

        // 复用已缓存的聊天 revision 与按条数排序的会话榜
        let chatRevision = get().chatRevision;
        if (!chatRevision) {
          let chatStatus = await rpc<BackendStatus['chat_cache']>('chat.status', binding);
          if (isStale()) return null;
          if (!chatStatus.ready || !chatStatus.cache_revision) {
            const job = await runPreemptiblePrepRpc(
              'prepare_cache:chat:on_demand',
              () => rpc<Job>('chat.prepare_cache', { ...binding, load_mode: 'on_demand' }),
              isStale,
            );
            if (!job || isStale()) return null;
            set({ activeJob: job, islandDismissed: false });
            const finished = await waitForJobTerminal(job);
            if (isStale() || finished.state === 'cancelled') return null;
            chatStatus = await rpc<BackendStatus['chat_cache']>('chat.status', binding);
            if (isStale()) return null;
          }
          chatRevision = chatStatus.cache_revision || '';
          if (chatRevision) set({ chatRevision });
        }

        let chatConversations: ChatConversation[] = [];
        let chatTotal = 0;
        if (chatRevision) {
          const countListKey = readCache.chatListKey(chatRevision, 'all', 'count', '');
          const cachedTopChats = !force ? readCache.chatLists.get(countListKey) : undefined;
          if (cachedTopChats) {
            chatConversations = cachedTopChats.items as ChatConversation[];
            chatTotal = cachedTopChats.total;
          } else {
            const convPage = await rpc<{ items: ChatConversation[]; total: number; next_offset: number | null }>(
              'chat.conversations',
              {
                ...binding,
                cache_revision: chatRevision,
                order: 'count',
                offset: 0,
                limit: 120,
              },
            );
            if (isStale()) return null;
            chatConversations = convPage.items;
            chatTotal = convPage.total;
            readCache.chatLists.set(countListKey, {
              items: convPage.items,
              total: convPage.total,
              nextOffset: convPage.next_offset,
              revision: chatRevision,
            });
          }
        }

        const sortedAlbums = [...momentsItems].sort((a, b) => (b.counts?.posts ?? 0) - (a.counts?.posts ?? 0));
        const featuredAlbum = sortedAlbums[0] || null;
        let featuredMonths: MomentsMonthsPage | null = null;
        if (featuredAlbum && momentsRevision) {
          const albumKey = readCache.momentsAlbumKey(momentsRevision, featuredAlbum.id);
          const cachedMonths = !force ? readCache.momentsMonths.get(albumKey) : undefined;
          if (cachedMonths) {
            featuredMonths = cachedMonths;
          } else {
            try {
              if (!readCache.preparedAlbums.has(albumKey)) {
                const prep = await runPreemptiblePrepRpc(
                  `prepare_moments_album:${momentsRevision}:${featuredAlbum.id}`,
                  () => rpc<{ preview_revision: string; album: MomentsAlbum; job: Job | null }>('moments.prepare_album', {
                    ...binding,
                    album_id: featuredAlbum.id,
                  }),
                  isStale,
                );
                if (!prep || isStale()) return null;
                if (prep.job) {
                  set({ activeJob: prep.job, islandDismissed: false });
                  const finished = await waitForJobTerminal(prep.job);
                  if (isStale() || finished.state === 'cancelled') return null;
                }
                momentsRevision = prep.preview_revision || momentsRevision;
                readCache.preparedAlbums.set(readCache.momentsAlbumKey(momentsRevision, featuredAlbum.id), prep.album);
              }
              featuredMonths = await rpc<MomentsMonthsPage>('moments.months', {
                ...binding,
                preview_revision: momentsRevision,
                album_id: featuredAlbum.id,
              });
              readCache.momentsMonths.set(readCache.momentsAlbumKey(momentsRevision, featuredAlbum.id), featuredMonths);
            } catch {
              // 月度统计非阻断项
            }
          }
        }

        if (isStale()) return null;
        const finalKey = `${status.account_id}#${status.source_generation}#${momentsRevision}#${chatRevision}`;
        const snapshot: OverviewSnapshotCache = {
          key: finalKey,
          momentsAlbums: sortedAlbums,
          momentsTotal,
          momentsRevision,
          chatConversations,
          chatTotal,
          chatRevision,
          featuredAlbum,
          featuredMonths,
        };
        readCache.overview = snapshot;
        return snapshot;
      } catch {
        return null;
      }
    },

    async applyMomentsFilters(query, dateFrom, dateTo) {
      const album = get().momentsAlbum;
      if (!album) return;
      const binding = requireBinding();
      const captured = sourceEpoch;
      const reqSeq = ++momentsRequestSeq;
      set({ momentsLoading: true, momentsError: null });
      try {
        const params: Record<string, unknown> = {
          ...binding,
          preview_revision: get().momentsRevision,
          album_id: album.id,
          limit: 24,
        };
        if (query.trim()) params.query = query.trim();
        if (dateFrom) params.date_from = dateFrom;
        if (dateTo) params.date_to = dateTo;
        const page = await rpc<MomentsPostsPage>('moments.posts', params);
        if (captured !== sourceEpoch || reqSeq !== momentsRequestSeq || get().momentsAlbum?.id !== album.id) return;
        momentsMemory.set(album.id, {
          albumId: album.id,
          revision: get().momentsRevision,
          query: query.trim(),
          dateFrom,
          dateTo,
          anchorPostId: null,
        });
        set({
          momentsQuery: query.trim(),
          momentsDateFrom: dateFrom,
          momentsDateTo: dateTo,
          momentsPosts: page.items,
          momentsTotal: page.total,
          momentsNextCursor: page.next_cursor,
          momentsPrevCursor: page.previous_cursor || null,
          momentsAnchorTarget: { seq: ++anchorSeq, postId: null },
          momentsLoading: false,
        });
      } catch (err) {
        if (captured === sourceEpoch && reqSeq === momentsRequestSeq) {
          set({ momentsLoading: false, momentsError: toBackendError(err) });
        }
      }
    },

    async loadMoreMoments() {
      const { momentsAlbum, momentsNextCursor, momentsLoading, momentsRevision, momentsQuery, momentsDateFrom, momentsDateTo } = get();
      if (!momentsAlbum || !momentsNextCursor || momentsLoading) return;
      const binding = requireBinding();
      const captured = sourceEpoch;
      const reqSeq = momentsRequestSeq;
      const albumId = momentsAlbum.id;
      set({ momentsLoading: true });
      try {
        const params: Record<string, unknown> = {
          ...binding,
          preview_revision: momentsRevision,
          album_id: albumId,
          cursor: momentsNextCursor,
          limit: 24,
        };
        if (momentsQuery) params.query = momentsQuery;
        if (momentsDateFrom) params.date_from = momentsDateFrom;
        if (momentsDateTo) params.date_to = momentsDateTo;
        const page = await rpc<MomentsPostsPage>('moments.posts', params);
        if (captured !== sourceEpoch || reqSeq !== momentsRequestSeq || get().momentsAlbum?.id !== albumId) return;
        set(s => ({
          momentsPosts: [...s.momentsPosts, ...page.items],
          momentsNextCursor: page.next_cursor,
          momentsLoading: false,
        }));
      } catch (err) {
        if (captured === sourceEpoch && reqSeq === momentsRequestSeq) {
          set({ momentsLoading: false, momentsError: toBackendError(err) });
        }
      }
    },

    async loadPreviousMoments() {
      const { momentsAlbum, momentsPrevCursor, momentsLoading, momentsRevision, momentsQuery, momentsDateFrom, momentsDateTo } = get();
      if (!momentsAlbum || !momentsPrevCursor || momentsLoading) return;
      const binding = requireBinding();
      const captured = sourceEpoch;
      const reqSeq = momentsRequestSeq;
      const albumId = momentsAlbum.id;
      set({ momentsLoading: true });
      try {
        const params: Record<string, unknown> = {
          ...binding,
          preview_revision: momentsRevision,
          album_id: albumId,
          cursor: momentsPrevCursor,
          limit: 24,
        };
        if (momentsQuery) params.query = momentsQuery;
        if (momentsDateFrom) params.date_from = momentsDateFrom;
        if (momentsDateTo) params.date_to = momentsDateTo;
        const page = await rpc<MomentsPostsPage>('moments.posts', params);
        if (captured !== sourceEpoch || reqSeq !== momentsRequestSeq || get().momentsAlbum?.id !== albumId) return;
        set(s => ({
          momentsPosts: [...page.items, ...s.momentsPosts],
          momentsPrevCursor: page.previous_cursor || null,
          momentsLoading: false,
        }));
      } catch (err) {
        if (captured === sourceEpoch && reqSeq === momentsRequestSeq) {
          set({ momentsLoading: false, momentsError: toBackendError(err) });
        }
      }
    },

    async loadMomentsMonths() {
      const album = get().momentsAlbum;
      if (!album) return;
      const binding = requireBinding();
      const captured = sourceEpoch;
      const albumId = album.id;
      const revision = get().momentsRevision;
      if (revision) {
        const cached = readCache.momentsMonths.get(readCache.momentsAlbumKey(revision, albumId));
        if (cached) {
          set({ momentsMonths: cached });
          return;
        }
      }
      try {
        const months = await rpc<MomentsMonthsPage>('moments.months', {
          ...binding,
          preview_revision: revision,
          album_id: albumId,
        });
        if (revision) {
          readCache.momentsMonths.set(readCache.momentsAlbumKey(revision, albumId), months);
        }
        if (captured === sourceEpoch && get().momentsAlbum?.id === albumId) {
          set({ momentsMonths: months });
        }
      } catch {
        // 忽略可选月份导航错误
      }
    },

    rememberMomentsAnchor(postId) {
      const { momentsAlbum, momentsRevision, momentsQuery, momentsDateFrom, momentsDateTo } = get();
      if (!momentsAlbum || !momentsRevision || !postId) return;
      momentsMemory.set(momentsAlbum.id, {
        albumId: momentsAlbum.id,
        revision: momentsRevision,
        query: momentsQuery,
        dateFrom: momentsDateFrom,
        dateTo: momentsDateTo,
        anchorPostId: postId,
      });
      if (momentsMemory.size > 32) {
        const oldest = momentsMemory.keys().next().value;
        if (oldest) momentsMemory.delete(oldest);
      }
    },

    async applyChatFilters(query, dateFrom, dateTo) {
      const conv = get().activeConversation;
      if (!conv) return;
      const binding = requireBinding();
      const captured = sourceEpoch;
      const reqSeq = ++chatRequestSeq;
      const convId = conv.id;
      set({ messagesLoading: true, messagesLoadingOlder: false, messagesLoadingNewer: false, error: null });
      try {
        const trimmed = query.trim();
        const base: Record<string, unknown> = {
          ...binding,
          cache_revision: get().chatRevision,
          conversation_id: convId,
          limit: 80,
        };
        if (dateFrom) base.date_from = dateFrom;
        if (dateTo) base.date_to = dateTo;

        const page = trimmed
          ? await rpc<MessagePage>('chat.search', { ...base, query: trimmed })
          : await rpc<MessagePage>('chat.messages', { ...base, direction: 'backward' });

        if (captured !== sourceEpoch || reqSeq !== chatRequestSeq || get().activeConversation?.id !== convId) return;
        set({
          chatQuery: trimmed,
          chatDateFrom: dateFrom,
          chatDateTo: dateTo,
          messages: page.items,
          messageTotal: page.total,
          messagesNextCursor: page.next_cursor,
          messagesPrevCursor: page.previous_cursor || null,
          chatScrollPolicy: { seq: ++chatScrollSeq, mode: trimmed || dateFrom || dateTo ? 'top' : 'bottom' },
          messagesLoading: false,
        });
      } catch (err) {
        if (captured === sourceEpoch && reqSeq === chatRequestSeq) {
          set({ messagesLoading: false, error: toBackendError(err) });
        }
      }
    },

    async jumpToChatDate(date) {
      const conv = get().activeConversation;
      if (!conv || !date) return;
      const binding = requireBinding();
      const captured = sourceEpoch;
      const reqSeq = ++chatRequestSeq;
      const convId = conv.id;
      const cacheRevision = get().chatRevision;
      set({ messagesLoading: true, messagesLoadingOlder: false, messagesLoadingNewer: false, error: null });
      try {
        const loc = await rpc<{ date?: string; matches?: number; message_id?: string | null }>('chat.locate', {
          ...binding,
          cache_revision: cacheRevision,
          conversation_id: convId,
          date,
        });
        if (captured !== sourceEpoch || reqSeq !== chatRequestSeq || get().activeConversation?.id !== convId) return;
        if (!loc.message_id) {
          set({ messagesLoading: false });
          get().showToast(`${date} 暂无聊天记录`);
          return;
        }
        const anchor = loc.message_id;
        // 以目标日期首条消息为锚点拉取连续完整时间线（不设日期硬过滤），并预取前 20 条上文便于直接向上翻阅
        const forwardPage = await rpc<MessagePage>('chat.messages', {
          ...binding,
          cache_revision: cacheRevision,
          conversation_id: convId,
          anchor_id: anchor,
          direction: 'forward',
          limit: 70,
        });
        if (captured !== sourceEpoch || reqSeq !== chatRequestSeq || get().activeConversation?.id !== convId) return;

        let combined = forwardPage.items;
        let prevCursor = forwardPage.previous_cursor || null;
        if (prevCursor) {
          try {
            const olderPage = await rpc<MessagePage>('chat.messages', {
              ...binding,
              cache_revision: cacheRevision,
              conversation_id: convId,
              cursor: prevCursor,
              direction: 'backward',
              limit: 20,
            });
            if (captured !== sourceEpoch || reqSeq !== chatRequestSeq || get().activeConversation?.id !== convId) return;
            const seen = new Set(forwardPage.items.map(m => m.message_id));
            const uniqueOlder = olderPage.items.filter(m => !seen.has(m.message_id));
            combined = [...uniqueOlder, ...forwardPage.items];
            prevCursor = olderPage.previous_cursor || null;
          } catch {
            // 预取前文失败不影响主日期定位
          }
        }

        set({
          chatQuery: '',
          chatDateFrom: '',
          chatDateTo: '',
          messages: combined,
          messageTotal: forwardPage.total,
          messagesNextCursor: forwardPage.next_cursor,
          messagesPrevCursor: prevCursor,
          chatScrollPolicy: { seq: ++chatScrollSeq, mode: 'anchor-top', targetId: anchor },
          messagesLoading: false,
        });
        const dayCount = typeof loc.matches === 'number' && loc.matches > 0 ? `（当天 ${loc.matches} 条）` : '';
        get().showToast(`已定位至 ${date}${dayCount}`);
      } catch (err) {
        if (captured === sourceEpoch && reqSeq === chatRequestSeq) {
          set({ messagesLoading: false, error: toBackendError(err) });
        }
      }
    },

    async jumpToChatLatest() {
      const { activeConversation, messagesNextCursor, chatQuery, chatDateFrom, chatDateTo } = get();
      if (!activeConversation) return;
      // 若已在最新完整时间线窗口中，直接平滑回到底部，零网络请求
      if (!messagesNextCursor && !chatQuery && !chatDateFrom && !chatDateTo) {
        set({ chatScrollPolicy: { seq: ++chatScrollSeq, mode: 'bottom' } });
        return;
      }
      await get().applyChatFilters('', '', '');
    },

    async loadOlderMessages() {
      const {
        activeConversation,
        messagesPrevCursor,
        messagesLoading,
        messagesLoadingOlder,
        chatRevision,
        chatDateFrom,
        chatDateTo,
      } = get();
      if (!activeConversation || !messagesPrevCursor || messagesLoading || messagesLoadingOlder) return 0;
      const binding = requireBinding();
      const captured = sourceEpoch;
      const reqSeq = chatRequestSeq;
      const convId = activeConversation.id;
      set({ messagesLoadingOlder: true });
      try {
        const params: Record<string, unknown> = {
          ...binding,
          cache_revision: chatRevision,
          conversation_id: convId,
          cursor: messagesPrevCursor,
          direction: 'backward',
          limit: 80,
        };
        if (chatDateFrom) params.date_from = chatDateFrom;
        if (chatDateTo) params.date_to = chatDateTo;
        const page = await rpc<MessagePage>('chat.messages', params);
        if (captured !== sourceEpoch || reqSeq !== chatRequestSeq || get().activeConversation?.id !== convId) return 0;
        let addedCount = 0;
        set(s => {
          const existing = new Set(s.messages.map(m => m.message_id));
          const uniqueOlder = page.items.filter(m => !existing.has(m.message_id));
          addedCount = uniqueOlder.length;
          return {
            messages: [...uniqueOlder, ...s.messages],
            messagesPrevCursor: page.previous_cursor || null,
            messagesLoadingOlder: false,
          };
        });
        return addedCount;
      } catch (err) {
        if (captured === sourceEpoch && reqSeq === chatRequestSeq) {
          set({ messagesLoadingOlder: false, error: toBackendError(err) });
        }
        return 0;
      }
    },

    async loadNewerMessages() {
      const {
        activeConversation,
        messagesNextCursor,
        messagesLoading,
        messagesLoadingNewer,
        chatRevision,
        chatQuery,
        chatDateFrom,
        chatDateTo,
      } = get();
      if (!activeConversation || !messagesNextCursor || messagesLoading || messagesLoadingNewer) return 0;
      const binding = requireBinding();
      const captured = sourceEpoch;
      const reqSeq = chatRequestSeq;
      const convId = activeConversation.id;
      set({ messagesLoadingNewer: true });
      try {
        const params: Record<string, unknown> = {
          ...binding,
          cache_revision: chatRevision,
          conversation_id: convId,
          cursor: messagesNextCursor,
          limit: 80,
        };
        if (chatDateFrom) params.date_from = chatDateFrom;
        if (chatDateTo) params.date_to = chatDateTo;
        const page = chatQuery
          ? await rpc<MessagePage>('chat.search', { ...params, query: chatQuery })
          : await rpc<MessagePage>('chat.messages', { ...params, direction: 'forward' });
        if (captured !== sourceEpoch || reqSeq !== chatRequestSeq || get().activeConversation?.id !== convId) return 0;
        let addedCount = 0;
        set(s => {
          const existing = new Set(s.messages.map(m => m.message_id));
          const uniqueNewer = page.items.filter(m => !existing.has(m.message_id));
          addedCount = uniqueNewer.length;
          return {
            messages: [...s.messages, ...uniqueNewer],
            messagesNextCursor: page.next_cursor,
            messagesLoadingNewer: false,
          };
        });
        return addedCount;
      } catch (err) {
        if (captured === sourceEpoch && reqSeq === chatRequestSeq) {
          set({ messagesLoadingNewer: false, error: toBackendError(err) });
        }
        return 0;
      }
    },

    async loadChatDates(month) {
      const conv = get().activeConversation;
      if (!conv) return;
      const binding = requireBinding();
      const revision = get().chatRevision;
      const cacheKey = revision ? readCache.chatDatesKey(revision, conv.id, month) : '';
      if (cacheKey) {
        const cached = readCache.chatDates.get(cacheKey);
        if (cached) {
          set({ chatDates: cached, chatDatesLoading: false });
          return;
        }
      }
      set({ chatDatesLoading: true });
      try {
        const dates = await rpc<ChatDatesPage>('chat.dates', {
          ...binding,
          cache_revision: revision,
          conversation_id: conv.id,
          ...(month ? { month } : {}),
        });
        if (revision) {
          readCache.chatDates.set(readCache.chatDatesKey(revision, conv.id, month), dates);
          if (dates.month) {
            readCache.chatDates.set(readCache.chatDatesKey(revision, conv.id, dates.month), dates);
          }
        }
        if (get().activeConversation?.id === conv.id) {
          set({ chatDates: dates, chatDatesLoading: false });
        }
      } catch {
        set({ chatDatesLoading: false });
      }
    },

    async loadConversationDetail() {
      const conv = get().activeConversation;
      if (!conv) return;
      const binding = requireBinding();
      const revision = get().chatRevision;
      const convKey = revision ? readCache.chatConvKey(revision, conv.id) : '';
      if (convKey) {
        const cached = readCache.chatDetails.get(convKey);
        if (cached) {
          set({ conversationDetail: cached, conversationDetailLoading: false });
          return;
        }
      }
      set({ conversationDetailLoading: true });
      try {
        const detail = await rpc<ChatConversationDetail>('chat.conversation', {
          ...binding,
          cache_revision: revision,
          conversation_id: conv.id,
          offset: 0,
          limit: 60,
        });
        if (convKey) {
          readCache.chatDetails.set(convKey, detail);
        }
        if (get().activeConversation?.id === conv.id) {
          set({ conversationDetail: detail, conversationDetailLoading: false });
        }
      } catch {
        set({ conversationDetailLoading: false });
      }
    },

    setChatSelfSender(username, displayName) {
      const accountId = get().status?.account_id;
      if (!accountId) return;
      const trimmed = typeof username === 'string' ? username.trim() : '';
      set(s => {
        const next = { ...s.selfSenderByAccount };
        if (trimmed) next[accountId] = trimmed;
        else delete next[accountId];
        saveSelfSenders(next);
        return { selfSenderByAccount: next };
      });
      if (trimmed) {
        get().showToast(`已将「${displayName || '所选成员'}」设为本人（靠右显示，同账号通用）`);
      } else {
        get().showToast('已取消本人视角，恢复默认展示');
      }
    },

    async toggleChatMediaPanel(next) {
      const target = next ?? !get().chatMediaPanelOpen;
      set({ chatMediaPanelOpen: target });
      if (target && get().activeConversation) {
        await get().loadChatMediaList(get().chatMediaKind, false);
      }
    },

    async setChatMediaKind(kind) {
      if (kind === get().chatMediaKind && get().chatMediaItems.length > 0) return;
      set({ chatMediaKind: kind });
      if (get().activeConversation) {
        await get().loadChatMediaList(kind, false);
      }
    },

    async loadChatMediaList(kind = get().chatMediaKind, append = false) {
      const conv = get().activeConversation;
      if (!conv) return;
      const binding = requireBinding();
      const revision = get().chatRevision;
      const captured = sourceEpoch;
      const convId = conv.id;
      const cacheKey = revision ? readCache.chatMediaListKey(revision, convId, kind) : '';

      if (!append && cacheKey) {
        const cached = readCache.chatMediaLists.get(cacheKey);
        if (cached) {
          set({
            chatMediaKind: kind,
            chatMediaItems: cached.items,
            chatMediaTotal: cached.total,
            chatMediaImageCount: cached.image_count,
            chatMediaVideoCount: cached.video_count,
            chatMediaNextOffset: cached.next_offset,
            chatMediaLoading: false,
          });
          return;
        }
      }

      const offset = append ? get().chatMediaNextOffset : 0;
      if (append && (offset === null || get().chatMediaLoading)) return;
      const reqSeq = ++chatMediaRequestSeq;
      set({ chatMediaKind: kind, chatMediaLoading: true });
      try {
        const page = await rpc<ChatMediaListPage>('chat.media_list', {
          ...binding,
          cache_revision: revision,
          conversation_id: convId,
          kind,
          offset: offset ?? 0,
          limit: 60,
        });
        if (captured !== sourceEpoch || reqSeq !== chatMediaRequestSeq || get().activeConversation?.id !== convId) {
          return;
        }
        const mergedItems = append
          ? (() => {
              const seen = new Set(get().chatMediaItems.map(i => i.message_id));
              return [...get().chatMediaItems, ...page.items.filter(i => !seen.has(i.message_id))];
            })()
          : page.items;
        const mergedPage: ChatMediaListPage = {
          ...page,
          items: mergedItems,
        };
        if (cacheKey) {
          readCache.chatMediaLists.set(cacheKey, mergedPage);
        }
        set({
          chatMediaItems: mergedItems,
          chatMediaTotal: page.total,
          chatMediaImageCount: page.image_count,
          chatMediaVideoCount: page.video_count,
          chatMediaNextOffset: page.next_offset,
          chatMediaLoading: false,
        });
      } catch (err) {
        if (captured === sourceEpoch && reqSeq === chatMediaRequestSeq) {
          set({ chatMediaLoading: false, error: toBackendError(err) });
        }
      }
    },

    async jumpToChatMediaMessage(messageId) {
      if (!messageId) return;
      set({ chatMediaActiveId: messageId });
      // 若目标消息已在当前聊天消息流窗口中，直接平滑居中高亮，零网络请求
      if (get().messages.some(m => m.message_id === messageId)) {
        set({
          chatScrollPolicy: { seq: ++chatScrollSeq, mode: 'highlight', targetId: messageId },
        });
        return;
      }
      await get().locateChatMessage(messageId, false);
    },

    async locateChatMessage(messageId, isQuote = false) {
      const conv = get().activeConversation;
      if (!conv) return;
      const binding = requireBinding();
      const captured = sourceEpoch;
      const reqSeq = ++chatRequestSeq;
      const convId = conv.id;
      const snapshot: ChatReadingSnapshot = {
        conversationId: convId,
        query: get().chatQuery,
        dateFrom: get().chatDateFrom,
        dateTo: get().chatDateTo,
        messages: [...get().messages],
        messageTotal: get().messageTotal,
        nextCursor: get().messagesNextCursor,
        prevCursor: get().messagesPrevCursor,
        label: isQuote ? '引用回复位置' : get().chatQuery ? `查找「${get().chatQuery}」` : '先前阅读位置',
      };
      set({ messagesLoading: true, error: null });
      try {
        const loc = await rpc<{ status?: string; message_id?: string | null }>('chat.locate', {
          ...binding,
          cache_revision: get().chatRevision,
          conversation_id: convId,
          ...(isQuote ? { source_message_id: messageId } : { message_id: messageId }),
        });
        if (captured !== sourceEpoch || reqSeq !== chatRequestSeq || get().activeConversation?.id !== convId) return;
        if ((isQuote && loc.status !== 'available') || !loc.message_id) {
          throw new ApiFailure({ code: 'locate_missing', message: '目标原消息不在当前会话缓存中。' });
        }
        const anchor = loc.message_id;
        const cacheRevision = get().chatRevision;
        const page = await rpc<MessagePage>('chat.messages', {
          ...binding,
          cache_revision: cacheRevision,
          conversation_id: convId,
          anchor_id: anchor,
          direction: 'forward',
          limit: 70,
        });
        if (captured !== sourceEpoch || reqSeq !== chatRequestSeq || get().activeConversation?.id !== convId) return;
        let combined = page.items;
        let prevCursor = page.previous_cursor || null;
        if (prevCursor) {
          try {
            const olderPage = await rpc<MessagePage>('chat.messages', {
              ...binding,
              cache_revision: cacheRevision,
              conversation_id: convId,
              cursor: prevCursor,
              direction: 'backward',
              limit: 20,
            });
            if (captured !== sourceEpoch || reqSeq !== chatRequestSeq || get().activeConversation?.id !== convId) return;
            const seen = new Set(page.items.map(m => m.message_id));
            combined = [...olderPage.items.filter(m => !seen.has(m.message_id)), ...page.items];
            prevCursor = olderPage.previous_cursor || null;
          } catch {
            // 预取前文失败不影响目标定位
          }
        }
        set(s => ({
          chatQuery: '',
          chatDateFrom: '',
          chatDateTo: '',
          messages: combined,
          messageTotal: page.total,
          messagesNextCursor: page.next_cursor,
          messagesPrevCursor: prevCursor,
          chatReturnStack: [...s.chatReturnStack.slice(-7), snapshot],
          chatScrollPolicy: { seq: ++chatScrollSeq, mode: 'highlight', targetId: anchor },
          messagesLoading: false,
        }));
      } catch (err) {
        if (captured === sourceEpoch && reqSeq === chatRequestSeq) {
          set({ messagesLoading: false, error: toBackendError(err) });
        }
      }
    },

    returnToPreviousChatPosition() {
      const stack = get().chatReturnStack;
      const top = stack.at(-1);
      if (!top || top.conversationId !== get().activeConversation?.id) return;
      set({
        chatQuery: top.query,
        chatDateFrom: top.dateFrom,
        chatDateTo: top.dateTo,
        messages: top.messages,
        messageTotal: top.messageTotal,
        messagesNextCursor: top.nextCursor,
        messagesPrevCursor: top.prevCursor,
        chatReturnStack: stack.slice(0, -1),
        chatScrollPolicy: { seq: ++chatScrollSeq, mode: 'top' },
      });
    },

    rememberChatScrollTop(conversationId, scrollTop) {
      const revision = get().chatRevision;
      if (!revision || !conversationId || !Number.isFinite(scrollTop)) return;
      const convKey = readCache.chatConvKey(revision, conversationId);
      chatScrollPositions.set(convKey, Math.max(0, Math.round(scrollTop)));
      if (chatScrollPositions.size > 48) {
        const oldest = chatScrollPositions.keys().next().value;
        if (oldest) chatScrollPositions.delete(oldest);
      }
    },

    async expandChatRecord(messageId) {
      const conv = get().activeConversation;
      if (!conv) return null;
      const binding = requireBinding();
      const revision = get().chatRevision;
      const recordKey = revision ? readCache.chatRecordKey(revision, conv.id, messageId) : '';
      if (recordKey) {
        const cached = readCache.chatRecords.get(recordKey);
        if (cached !== undefined) return cached;
      }
      try {
        let offset = 0;
        let text = '';
        while (true) {
          const chunk = await rpc<{ offset: number; text: string; next_offset: number | null }>('chat.record', {
            ...binding,
            cache_revision: revision,
            conversation_id: conv.id,
            message_id: messageId,
            field: 'content_text',
            offset,
            limit: 8192,
          });
          text += chunk.text;
          if (chunk.next_offset === null || text.length > 512 * 1024) break;
          offset = chunk.next_offset;
        }
        if (recordKey) {
          readCache.chatRecords.set(recordKey, text);
        }
        return text;
      } catch (err) {
        set({ error: toBackendError(err) });
        return null;
      }
    },

    async openChatMediaFile(messageId) {
      const conv = get().activeConversation;
      if (!conv) return;
      const binding = requireBinding();
      try {
        const deadline = Date.now() + 25000;
        let result = await rpc<MediaOpenResult>('chat.media.open', {
          ...binding,
          cache_revision: get().chatRevision,
          conversation_id: conv.id,
          message_id: messageId,
        });
        while (result.status === 'loading' && Date.now() < deadline) {
          await new Promise(resolve => setTimeout(resolve, 250));
          result = await rpc<MediaOpenResult>('chat.media.open', {
            ...binding,
            cache_revision: get().chatRevision,
            conversation_id: conv.id,
            message_id: messageId,
          });
        }
        if (result.status !== 'available' || !result.path) {
          throw new ApiFailure({
            code: result.error_code || 'media_open_failed',
            message: result.reason || '本机未找到可直接打开的媒体文件，可尝试导出后查看。',
          });
        }
        const opened = await openLocalPath(result.path);
        if (!opened) {
          try {
            await navigator.clipboard.writeText(result.path);
            get().showToast('浏览器预览无法拉起系统程序，已复制本机文件路径');
          } catch {
            get().showToast(`本机文件已就绪：${result.path}`);
          }
        }
      } catch (err) {
        set({ error: toBackendError(err) });
      }
    },

    toggleBatchMode(next) {
      set(s => ({ batchMode: next ?? !s.batchMode }));
    },

    toggleSelect(item) {
      set(s => {
        const next = { ...s.selectedMap };
        if (next[item.id]) delete next[item.id];
        else next[item.id] = item;
        return { selectedMap: next };
      });
    },

    selectAllVisible() {
      set(s => {
        const next = { ...s.selectedMap };
        for (const item of s.items) next[item.id] = item;
        return { selectedMap: next };
      });
    },

    clearSelection() {
      set({ selectedMap: {} });
    },

    setExportFormats(exportFormats) {
      set({ exportFormats: exportFormats.length ? exportFormats : ['html'] });
    },

    setExportRecordScope(exportRecordScope) {
      set({ exportRecordScope });
    },

    setExportDateRange(exportDateFrom, exportDateTo) {
      set({ exportDateFrom, exportDateTo });
    },

    async saveSettings(patch) {
      try {
        const status = get().status;
        const updated = await rpc<Settings>('set_settings', {
          ...patch,
          ...(status?.connected ? { account_id: status.account_id, source_generation: status.source_generation } : {}),
        });
        set({ settings: updated, error: null });
        get().showToast('偏好设置已保存');
        return true;
      } catch (err) {
        set({ error: toBackendError(err) });
        return false;
      }
    },

    async startExport(scope, outputOverride) {
      try {
        const binding = requireBinding();
        const {
          domain,
          currentItemId,
          selectedMap,
          settings,
          exportFormats,
          exportRecordScope,
          exportDateFrom,
          exportDateTo,
          chatRevision,
        } = get();

        const output = (outputOverride ?? settings.output).trim();
        const selectedIds = scope === 'current'
          ? (currentItemId ? [currentItemId] : [])
          : scope === 'selected'
            ? Object.keys(selectedMap)
            : [];

        if (scope !== 'all' && selectedIds.length === 0) {
          throw new ApiFailure({ code: 'empty_selection', message: '请先选择至少一个导出目标。' });
        }

        // 若后台恰好在执行一个只读预览准备任务，先静默停止再启动导出，避免导出按钮报 busy
        const prepDecision = await preemptOldReadJobIfPossible(null, get().activeJob, () => false);
        if (prepDecision === 'blocked_export') {
          throw new ApiFailure({ code: 'busy', message: '当前已有导出或连接任务正在运行，请等待完成或先停止。' });
        }

        let job: Job;
        if (domain === 'chat') {
          const params: Record<string, unknown> = {
            ...binding,
            cache_revision: chatRevision,
            scope,
            formats: exportFormats,
            record_scope: exportRecordScope,
            output,
          };
          if (scope !== 'all') params.selected_ids = selectedIds;
          if (exportRecordScope === 'range') {
            if (exportDateFrom) params.date_from = exportDateFrom;
            if (exportDateTo) params.date_to = exportDateTo;
          }
          job = await rpc<Job>('chat.export', params);
        } else {
          job = await rpc<Job>('start_job', {
            ...binding,
            domain: 'moments',
            action: 'export',
            scope,
            selected_ids: selectedIds,
            output,
            format: 'html',
            watch: settings.watch,
            analysis: settings.analysis,
          });
        }

        set({ activeJob: job, islandDismissed: false, error: null });
        void waitForJobTerminal(job);
        return true;
      } catch (err) {
        set({ error: toBackendError(err) });
        return false;
      }
    },

    async cancelActiveJob() {
      const job = get().activeJob;
      if (!job) return;
      try {
        const updated = await rpc<Job>('cancel', { job_id: job.id });
        set({ activeJob: isTerminalJob(updated) ? null : updated });
      } catch (err) {
        set({ error: toBackendError(err) });
      }
    },

    dismissIsland() {
      set({ islandDismissed: true });
    },

    clearError() {
      set({ error: null });
    },

    openLightbox(items, index = 0) {
      if (!items.length) return;
      set({ lightbox: { items, index: Math.max(0, Math.min(index, items.length - 1)) } });
    },

    setLightboxIndex(index) {
      set(s => (s.lightbox ? { lightbox: { ...s.lightbox, index } } : s));
    },

    closeLightbox() {
      set({ lightbox: null });
    },
  };
});
