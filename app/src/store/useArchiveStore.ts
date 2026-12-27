/**
 * 细粒度 Zustand 业务状态管理（v2 增强版）：
 * - 完整覆盖朋友圈阅读位置记忆、双向锚点加载、月份导航与全文筛选；
 * - 完整覆盖聊天目录筛选/排序、交互式日历、定位上下文返回栈、长文分段展开与本机媒体打开；
 * - 完整支持批量多选与阅读核对分离、隐藏勾选统计与导出任务结果查看。
 */
import { create } from 'zustand';
import { ApiFailure, isTerminalJob, openLocalPath, rpc, subscribeBackendEvents } from '@/lib/api';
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
  WechatProcess,
} from '@/types/archive';

interface ChatReadingSnapshot {
  conversationId: string;
  query: string;
  dateFrom: string;
  dateTo: string;
  messages: ChatMessage[];
  messageTotal: number;
  nextCursor: string | null;
  prevCursor: string | null;
  label: string;
}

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
  sidebarWidth: number;
  commandOpen: boolean;
  resultDialogJob: Job | null;
  toastMessage: { id: number; text: string } | null;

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
  messagesNextCursor: string | null;
  messagesPrevCursor: string | null;
  chatQuery: string;
  chatDateFrom: string;
  chatDateTo: string;
  chatDates: ChatDatesPage | null;
  chatDatesLoading: boolean;
  conversationDetail: ChatConversationDetail | null;
  conversationDetailLoading: boolean;
  chatReturnStack: ChatReadingSnapshot[];
  chatScrollPolicy: { seq: number; mode: 'bottom' | 'top' | 'highlight'; targetId?: string };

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
  setSidebarWidth: (width: number) => void;
  setCommandOpen: (open: boolean) => void;
  openResultDialog: (job: Job | null) => void;
  showToast: (text: string) => void;
  bootstrap: () => Promise<() => void>;
  discover: () => Promise<void>;
  selectAccount: (accountId: string) => Promise<void>;
  setPid: (pid: number) => void;
  connect: () => Promise<void>;
  disconnect: () => Promise<void>;
  setDomain: (domain: ArchiveDomain) => Promise<void>;
  setChatKind: (kind: ChatListKind) => Promise<void>;
  setChatOrder: (order: ChatListOrder) => Promise<void>;
  refreshList: () => Promise<void>;
  searchList: (query: string) => Promise<void>;
  loadMoreList: () => Promise<void>;
  openItem: (id: string) => Promise<void>;

  // 朋友圈阅读操作
  applyMomentsFilters: (query: string, dateFrom: string, dateTo: string) => Promise<void>;
  loadMoreMoments: () => Promise<void>;
  loadPreviousMoments: () => Promise<void>;
  loadMomentsMonths: () => Promise<void>;
  rememberMomentsAnchor: (postId: string) => void;

  // 聊天阅读操作
  applyChatFilters: (query: string, dateFrom: string, dateTo: string) => Promise<void>;
  loadOlderMessages: () => Promise<number>;
  loadNewerMessages: () => Promise<void>;
  loadChatDates: (month?: string) => Promise<void>;
  loadConversationDetail: () => Promise<void>;
  locateChatMessage: (messageId: string, isQuote?: boolean) => Promise<void>;
  returnToPreviousChatPosition: () => void;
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
let sourceEpoch = 0;
let listRequestSeq = 0;
let momentsRequestSeq = 0;
let chatRequestSeq = 0;
let toastCounter = 0;
let anchorSeq = 0;
let chatScrollSeq = 0;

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
        useArchiveStore.setState(s => ({
          activeJob: isTerminalJob(latest) ? (s.activeJob?.id === latest.id ? null : s.activeJob) : latest,
          lastFinishedJob: isTerminalJob(latest) ? latest : s.lastFinishedJob,
        }));
        if (isTerminalJob(latest)) finish(latest);
      } catch (err) {
        if (!done) {
          done = true;
          if (pollTimer) clearInterval(pollTimer);
          reject(err);
        }
      }
    }, 2000);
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

export const useArchiveStore = create<ArchiveState>((set, get) => {
  function requireBinding() {
    const status = get().status;
    if (!status?.connected) throw new ApiFailure({ code: 'not_connected', message: '请先连接微信账号。' });
    return { account_id: status.account_id, source_generation: status.source_generation };
  }

  async function loadCurrentDomainList(query = get().listQuery, offset = 0, append = false) {
    const captured = sourceEpoch;
    const reqSeq = ++listRequestSeq;
    const status = get().status;
    if (!status?.connected) return;
    const binding = { account_id: status.account_id, source_generation: status.source_generation };
    const domain = get().domain;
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
          const readJob = await rpc<Job>('start_job', { ...binding, domain: 'moments', action: 'read' });
          set({ activeJob: readJob, islandDismissed: false });
          const finished = await waitForJobTerminal(readJob);
          if (captured !== sourceEpoch || reqSeq !== listRequestSeq) return;
          if (finished.state === 'failed') {
            throw new ApiFailure(finished.error || { code: 'read_failed', message: '读取朋友圈目录失败。' });
          }
          listing = await rpc('list', { ...binding, domain: 'moments', offset: 0, limit: 120, query });
        }
        if (captured !== sourceEpoch || reqSeq !== listRequestSeq || get().domain !== 'moments') return;
        const merged = append ? [...get().items, ...listing.items] : listing.items;
        const nextRevision = listing.preview_revision || get().momentsRevision;
        set({
          items: merged,
          total: listing.total,
          listLoaded: true,
          listLoading: false,
          nextOffset: merged.length < listing.total ? merged.length : null,
          momentsRevision: nextRevision,
        });
        if (!append && !get().currentItemId && merged.length > 0) {
          const rememberedId = get().lastAlbumId;
          const targetId = rememberedId && merged.some(i => i.id === rememberedId) ? rememberedId : merged[0].id;
          void get().openItem(targetId);
        }
      } else {
        let chatStatus = await rpc<BackendStatus['chat_cache']>('chat.status', binding);
        if (!chatStatus.ready || !chatStatus.cache_revision) {
          const prepJob = await rpc<Job>('chat.prepare_cache', { ...binding, load_mode: 'on_demand' });
          set({ activeJob: prepJob, islandDismissed: false });
          const finished = await waitForJobTerminal(prepJob);
          if (captured !== sourceEpoch || reqSeq !== listRequestSeq) return;
          if (finished.state === 'failed') {
            throw new ApiFailure(finished.error || { code: 'chat_prepare_failed', message: '准备聊天目录失败。' });
          }
          chatStatus = await rpc<BackendStatus['chat_cache']>('chat.status', binding);
        }
        if (captured !== sourceEpoch || reqSeq !== listRequestSeq || get().domain !== 'chat') return;
        const revision = chatStatus.cache_revision || '';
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
        if (captured !== sourceEpoch || reqSeq !== listRequestSeq || get().domain !== 'chat') return;
        const merged = append ? [...get().items, ...page.items] : page.items;
        set({
          chatRevision: revision,
          items: merged,
          total: page.total,
          listLoaded: true,
          listLoading: false,
          nextOffset: page.next_offset,
        });
        if (!append && !get().currentItemId && merged.length > 0) {
          const rememberedId = get().lastConversationId;
          const targetId = rememberedId && merged.some(i => i.id === rememberedId) ? rememberedId : merged[0].id;
          void get().openItem(targetId);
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
    sidebarWidth: loadSavedSidebarWidth(),
    commandOpen: false,
    resultDialogJob: null,
    toastMessage: null,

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
    messagesNextCursor: null,
    messagesPrevCursor: null,
    chatQuery: '',
    chatDateFrom: '',
    chatDateTo: '',
    chatDates: null,
    chatDatesLoading: false,
    conversationDetail: null,
    conversationDetailLoading: false,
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
          const job = packet.data;
          const terminal = isTerminalJob(job);
          set(s => ({
            activeJob: terminal ? (s.activeJob?.id === job.id ? null : s.activeJob) : job,
            lastFinishedJob: terminal ? job : s.lastFinishedJob,
            islandDismissed: terminal ? false : s.islandDismissed,
          }));
          notifyJobWaiters(job);
        }
      });

      try {
        const [description, status] = await Promise.all([
          rpc<Description>('describe'),
          rpc<BackendStatus>('status'),
        ]);
        set({
          ready: true,
          initializing: false,
          description,
          status,
          accountId: status.account_id || '',
          pid: status.pid || 0,
          settings: status.settings || description.settings,
          activeJob: status.active_job && !isTerminalJob(status.active_job) ? status.active_job : null,
        });

        if (status.connected) {
          await loadCurrentDomainList('', 0, false);
        } else if (description.demo) {
          await get().discover();
        }
      } catch (err) {
        set({ ready: false, initializing: false, error: toBackendError(err) });
      }
      return unsubscribe;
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
          chatReturnStack: [],
          lightbox: null,
          resultDialogJob: null,
        });
      } catch (err) {
        set({ error: toBackendError(err) });
      }
    },

    async setDomain(domain) {
      if (domain === get().domain) return;
      set({
        domain,
        items: [],
        total: 0,
        listQuery: '',
        listLoaded: false,
        nextOffset: null,
        currentItemId: null,
        batchMode: false,
        selectedMap: {},
        error: null,
      });
      if (get().status?.connected) {
        await loadCurrentDomainList('', 0, false);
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
      if (get().domain === 'moments') {
        momentsMemory.clear();
        const readJob = await rpc<Job>('start_job', { ...binding, domain: 'moments', action: 'read' });
        set({ activeJob: readJob, islandDismissed: false });
        await waitForJobTerminal(readJob);
      } else {
        const prepJob = await rpc<Job>('chat.prepare_cache', { ...binding, load_mode: 'on_demand' });
        set({ activeJob: prepJob, islandDismissed: false });
        await waitForJobTerminal(prepJob);
      }
      await loadCurrentDomainList(get().listQuery, 0, false);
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
      set({ currentItemId: id, error: null });

      if (domain === 'moments') {
        const reqSeq = ++momentsRequestSeq;
        const saved = momentsMemory.get(id);
        set({
          lastAlbumId: id,
          momentsLoading: true,
          momentsError: null,
          momentsMonths: null,
        });
        try {
          const prep = await rpc<{
            ready: boolean;
            preview_revision: string;
            album: MomentsAlbum;
            job: Job | null;
          }>('moments.prepare_album', { ...binding, album_id: id });
          if (prep.job) {
            set({ activeJob: prep.job, islandDismissed: false });
            await waitForJobTerminal(prep.job);
          }
          if (captured !== sourceEpoch || reqSeq !== momentsRequestSeq || get().currentItemId !== id) return;
          const revision = prep.preview_revision || get().momentsRevision;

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

          if (captured !== sourceEpoch || reqSeq !== momentsRequestSeq || get().currentItemId !== id) return;
          set({
            momentsRevision: revision,
            momentsAlbum: prep.album,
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
          if (captured === sourceEpoch && reqSeq === momentsRequestSeq && get().currentItemId === id) {
            set({ momentsLoading: false, momentsError: toBackendError(err) });
          }
        }
      } else {
        const reqSeq = ++chatRequestSeq;
        set({
          lastConversationId: id,
          messagesLoading: true,
          chatQuery: '',
          chatDateFrom: '',
          chatDateTo: '',
          chatDates: null,
          conversationDetail: null,
          chatReturnStack: [],
        });
        try {
          const cacheRevision = get().chatRevision;
          const prep = await rpc<{
            ready: boolean;
            conversation: ChatConversation;
            job: Job | null;
          }>('chat.prepare_conversation', {
            ...binding,
            cache_revision: cacheRevision,
            conversation_id: id,
          });
          if (prep.job) {
            set({ activeJob: prep.job, islandDismissed: false });
            await waitForJobTerminal(prep.job);
          }
          if (captured !== sourceEpoch || reqSeq !== chatRequestSeq || get().currentItemId !== id) return;
          const page = await rpc<MessagePage>('chat.messages', {
            ...binding,
            cache_revision: cacheRevision,
            conversation_id: id,
            limit: 80,
            direction: 'backward',
          });
          if (captured !== sourceEpoch || reqSeq !== chatRequestSeq || get().currentItemId !== id) return;
          set({
            activeConversation: prep.conversation,
            messages: page.items,
            messageTotal: page.total,
            messagesNextCursor: page.next_cursor,
            messagesPrevCursor: page.previous_cursor || null,
            chatScrollPolicy: { seq: ++chatScrollSeq, mode: 'bottom' },
            messagesLoading: false,
          });
        } catch (err) {
          if (captured === sourceEpoch && reqSeq === chatRequestSeq && get().currentItemId === id) {
            set({ messagesLoading: false, error: toBackendError(err) });
          }
        }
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
      try {
        const months = await rpc<MomentsMonthsPage>('moments.months', {
          ...binding,
          preview_revision: get().momentsRevision,
          album_id: albumId,
        });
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
      set({ messagesLoading: true, error: null });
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

    async loadOlderMessages() {
      const { activeConversation, messagesPrevCursor, messagesLoading, chatRevision, chatDateFrom, chatDateTo } = get();
      if (!activeConversation || !messagesPrevCursor || messagesLoading) return 0;
      const binding = requireBinding();
      const captured = sourceEpoch;
      const reqSeq = chatRequestSeq;
      const convId = activeConversation.id;
      set({ messagesLoading: true });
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
        set(s => ({
          messages: [...page.items, ...s.messages],
          messagesPrevCursor: page.previous_cursor || null,
          messagesLoading: false,
        }));
        return page.items.length;
      } catch (err) {
        if (captured === sourceEpoch && reqSeq === chatRequestSeq) {
          set({ messagesLoading: false, error: toBackendError(err) });
        }
        return 0;
      }
    },

    async loadNewerMessages() {
      const { activeConversation, messagesNextCursor, messagesLoading, chatRevision, chatQuery, chatDateFrom, chatDateTo } = get();
      if (!activeConversation || !messagesNextCursor || messagesLoading) return;
      const binding = requireBinding();
      const captured = sourceEpoch;
      const reqSeq = chatRequestSeq;
      const convId = activeConversation.id;
      set({ messagesLoading: true });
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
        if (captured !== sourceEpoch || reqSeq !== chatRequestSeq || get().activeConversation?.id !== convId) return;
        set(s => ({
          messages: [...s.messages, ...page.items],
          messagesNextCursor: page.next_cursor,
          messagesLoading: false,
        }));
      } catch (err) {
        if (captured === sourceEpoch && reqSeq === chatRequestSeq) {
          set({ messagesLoading: false, error: toBackendError(err) });
        }
      }
    },

    async loadChatDates(month) {
      const conv = get().activeConversation;
      if (!conv) return;
      const binding = requireBinding();
      set({ chatDatesLoading: true });
      try {
        const dates = await rpc<ChatDatesPage>('chat.dates', {
          ...binding,
          cache_revision: get().chatRevision,
          conversation_id: conv.id,
          ...(month ? { month } : {}),
        });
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
      set({ conversationDetailLoading: true });
      try {
        const detail = await rpc<ChatConversationDetail>('chat.conversation', {
          ...binding,
          cache_revision: get().chatRevision,
          conversation_id: conv.id,
          offset: 0,
          limit: 60,
        });
        if (get().activeConversation?.id === conv.id) {
          set({ conversationDetail: detail, conversationDetailLoading: false });
        }
      } catch {
        set({ conversationDetailLoading: false });
      }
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
        const page = await rpc<MessagePage>('chat.messages', {
          ...binding,
          cache_revision: get().chatRevision,
          conversation_id: convId,
          anchor_id: anchor,
          direction: 'forward',
          limit: 80,
        });
        if (captured !== sourceEpoch || reqSeq !== chatRequestSeq || get().activeConversation?.id !== convId) return;
        set(s => ({
          chatQuery: '',
          chatDateFrom: '',
          chatDateTo: '',
          messages: page.items,
          messageTotal: page.total,
          messagesNextCursor: page.next_cursor,
          messagesPrevCursor: page.previous_cursor || null,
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

    async expandChatRecord(messageId) {
      const conv = get().activeConversation;
      if (!conv) return null;
      const binding = requireBinding();
      try {
        let offset = 0;
        let text = '';
        while (true) {
          const chunk = await rpc<{ offset: number; text: string; next_offset: number | null }>('chat.record', {
            ...binding,
            cache_revision: get().chatRevision,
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
