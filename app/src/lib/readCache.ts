/**
 * 桌面端多级有界 LRU 内存缓存：
 * - 所有缓存键均强绑定账号连接代次（account_id + source_generation）与域版本号（revision），
 *   账号切换、重连或手动刷新时自动按域/全局失效，杜绝跨账号数据串扰；
 * - 覆盖目录列表、已准备相册/会话状态、聊天阅读现场快照、日历月份分布、会话详情、
 *   长消息展开正文、朋友圈动态快照、月份统计与概览页快照，彻底消除切页/切会话时的重复读取。
 */
import type {
  ArchiveItem,
  ChatConversation,
  ChatConversationDetail,
  ChatDatesPage,
  ChatMediaFilterKind,
  ChatMediaListPage,
  ChatMessage,
  MomentsAlbum,
  MomentsMonthsPage,
  MomentsPost,
} from '@/types/archive';

export class LruCache<T> {
  private readonly entries = new Map<string, T>();
  private readonly maxEntries: number;

  constructor(maxEntries: number) {
    this.maxEntries = Math.max(1, maxEntries);
  }

  get(key: string): T | undefined {
    const value = this.entries.get(key);
    if (value === undefined) return undefined;
    // 命中后刷新 LRU 顺序
    this.entries.delete(key);
    this.entries.set(key, value);
    return value;
  }

  set(key: string, value: T): void {
    if (this.entries.has(key)) {
      this.entries.delete(key);
    }
    this.entries.set(key, value);
    while (this.entries.size > this.maxEntries) {
      const oldest = this.entries.keys().next().value;
      if (oldest === undefined) break;
      this.entries.delete(oldest);
    }
  }

  has(key: string): boolean {
    return this.entries.has(key);
  }

  delete(key: string): void {
    this.entries.delete(key);
  }

  deleteByPrefix(prefix: string): void {
    for (const key of Array.from(this.entries.keys())) {
      if (key.startsWith(prefix)) this.entries.delete(key);
    }
  }

  clear(): void {
    this.entries.clear();
  }
}

export interface ListCacheEntry {
  items: ArchiveItem[];
  total: number;
  nextOffset: number | null;
  revision: string;
}

export interface ChatReadingReturnSnapshot {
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

export interface ChatSessionSnapshot {
  conversation: ChatConversation;
  messages: ChatMessage[];
  messageTotal: number;
  nextCursor: string | null;
  prevCursor: string | null;
  query: string;
  dateFrom: string;
  dateTo: string;
  returnStack: ChatReadingReturnSnapshot[];
  /** 最近一次离开该会话时的滚动位置（像素） */
  scrollTop: number | null;
}

export interface MomentsAlbumSnapshot {
  album: MomentsAlbum;
  posts: MomentsPost[];
  total: number;
  nextCursor: string | null;
  prevCursor: string | null;
  query: string;
  dateFrom: string;
  dateTo: string;
  anchorPostId: string | null;
}

export interface OverviewSnapshotCache {
  key: string;
  momentsAlbums: ArchiveItem[];
  momentsTotal: number;
  momentsRevision: string;
  chatConversations: ChatConversation[];
  chatTotal: number;
  chatRevision: string;
  featuredAlbum: ArchiveItem | null;
  featuredMonths: MomentsMonthsPage | null;
}

/** 单个会话/相册快照的最大缓存条数（超出则避免破坏游标一致性且控制内存上限） */
export const MAX_CACHED_CHAT_MESSAGES = 480;
export const MAX_CACHED_MOMENTS_POSTS = 160;

class ArchiveReadCache {
  private bindingScope = '';

  // 域目录列表缓存
  readonly momentsLists = new LruCache<ListCacheEntry>(16);
  readonly chatLists = new LruCache<ListCacheEntry>(24);

  // 已准备状态缓存（避免对同一 revision 下已索引相册/会话重复调用 prepare_* RPC）
  readonly preparedAlbums = new Map<string, MomentsAlbum>();
  readonly preparedConversations = new Map<string, ChatConversation>();

  // 阅读现场快照缓存（来回切换会话/相册瞬时恢复，零重复读取）
  readonly chatSessions = new LruCache<ChatSessionSnapshot>(24);
  readonly momentsAlbums = new LruCache<MomentsAlbumSnapshot>(16);

  // 辅助元数据缓存（日历月份分布、会话详情、长消息全文、聊天图片视频画廊、朋友圈月份导航）
  readonly chatDates = new LruCache<ChatDatesPage>(128);
  readonly chatDetails = new LruCache<ChatConversationDetail>(64);
  readonly chatRecords = new LruCache<string>(64);
  readonly chatMediaLists = new LruCache<ChatMediaListPage>(48);
  readonly momentsMonths = new LruCache<MomentsMonthsPage>(32);

  // 数据概览页快照缓存
  overview: OverviewSnapshotCache | null = null;

  /** 确保当前缓存归属于指定账号与连接代次；若切换账号或重连则自动清空全部缓存。 */
  syncScope(accountId: string, sourceGeneration: number): void {
    const scope = `${accountId}#${sourceGeneration}`;
    if (scope !== this.bindingScope) {
      this.clearAll();
      this.bindingScope = scope;
    }
  }

  /** 清空朋友圈域的全部缓存（手动点击刷新时调用）。 */
  clearMoments(): void {
    this.momentsLists.clear();
    this.preparedAlbums.clear();
    this.momentsAlbums.clear();
    this.momentsMonths.clear();
    this.overview = null;
  }

  /** 清空聊天域的全部缓存（手动点击刷新时调用）。 */
  clearChat(): void {
    this.chatLists.clear();
    this.preparedConversations.clear();
    this.chatSessions.clear();
    this.chatDates.clear();
    this.chatDetails.clear();
    this.chatRecords.clear();
    this.chatMediaLists.clear();
    this.overview = null;
  }

  /** 清空全部缓存（切换账号、重连或断开连接时调用）。 */
  clearAll(): void {
    this.clearMoments();
    this.clearChat();
    this.bindingScope = '';
  }

  /** 构造聊天列表缓存键。 */
  chatListKey(revision: string, kind: string, order: string, query: string): string {
    return `${revision}|${kind}|${order}|${query}`;
  }

  /** 构造朋友圈列表缓存键。 */
  momentsListKey(revision: string, query: string): string {
    return `${revision}|${query}`;
  }

  /** 构造会话维度缓存键。 */
  chatConvKey(revision: string, conversationId: string): string {
    return `${revision}|${conversationId}`;
  }

  /** 构造聊天日历月份缓存键。 */
  chatDatesKey(revision: string, conversationId: string, month?: string): string {
    return `${revision}|${conversationId}|${month || '__latest__'}`;
  }

  /** 构造聊天长消息正文缓存键。 */
  chatRecordKey(revision: string, conversationId: string, messageId: string): string {
    return `${revision}|${conversationId}|${messageId}`;
  }

  /** 构造聊天图片与视频画廊缓存键。 */
  chatMediaListKey(revision: string, conversationId: string, kind: ChatMediaFilterKind): string {
    return `${revision}|${conversationId}|${kind}`;
  }

  /** 构造朋友圈相册维度缓存键。 */
  momentsAlbumKey(revision: string, albumId: string): string {
    return `${revision}|${albumId}`;
  }
}

export const readCache = new ArchiveReadCache();
