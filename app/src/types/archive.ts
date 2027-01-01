export type ArchiveDomain = 'moments' | 'chat';
export type ArchiveScope = 'current' | 'selected' | 'all';
export type ExportFormat = 'html' | 'json' | 'jsonl' | 'txt' | 'csv' | 'markdown';
export type RecordScope = 'all' | 'range';
export type JobState = 'queued' | 'running' | 'succeeded' | 'partial' | 'failed' | 'cancelled';
export type ThemeMode = 'light' | 'dark' | 'system';

export interface BackendError {
  code: string;
  message: string;
}

export type Envelope<T> =
  | { ok: true; value: T }
  | { ok: false; error: BackendError };

export interface Settings {
  output: string;
  watch: boolean;
  analysis: boolean;
}

export interface SourceBinding {
  account_id: string;
  source_generation: number;
}

export interface CacheBinding extends SourceBinding {
  cache_revision: string;
}

export interface ConversationBinding extends CacheBinding {
  conversation_id: string;
}

export interface MomentsBinding extends SourceBinding {
  preview_revision: string;
  album_id: string;
}

export interface Account {
  id: string;
  title: string;
  subtitle: string;
  counts?: { domains?: number };
  domains: ArchiveDomain[];
  demo: boolean;
}

export interface WechatProcess {
  pid: number;
  title: string;
  version: string;
  hook_supported: boolean;
}

export interface Description {
  protocol_version: number;
  version: string;
  demo: boolean;
  settings: Settings;
  default_output: string;
  features: {
    chat_reader?: {
      formats: ExportFormat[];
      on_demand: boolean;
      [key: string]: unknown;
    };
    moments_reader?: {
      version: number;
      on_demand: boolean;
      catalog_avatars?: boolean;
      search?: boolean;
      date_range?: boolean;
      months?: boolean;
      anchor_navigation?: boolean;
      [key: string]: unknown;
    };
  };
}

export interface Discovery {
  items: Account[];
  processes: WechatProcess[];
  selected_account_id: string;
  process_error?: BackendError | null;
  demo: boolean;
}

export interface ChatCacheStatus extends SourceBinding {
  ready: boolean;
  cache_revision: string | null;
  preparing: boolean;
  counts?: Record<string, number>;
}

export interface BackendStatus extends SourceBinding {
  connected: boolean;
  busy: boolean;
  pid: number;
  demo: boolean;
  account?: Account | null;
  settings: Settings;
  chat_cache: ChatCacheStatus;
  active_job?: Job | null;
}

export interface AvatarRef {
  status: string;
  asset_id?: string | null;
  reason?: string;
}

export interface ArchiveItem {
  id: string;
  title: string;
  subtitle?: string;
  counts?: Record<string, number>;
  message_count?: number;
  counts_exact?: boolean;
  avatar?: AvatarRef | string;
  moments_avatar?: AvatarRef;
  avatar_asset_id?: string | null;
  kind?: string;
  timestamp?: number;
  username?: string;
  is_group?: boolean;
  first_time?: number | null;
  last_time?: number | null;
  preview?: string;
  demo?: boolean;
}

export interface ChatConversation extends ArchiveItem {
  username: string;
  is_group: boolean;
  message_count: number;
  first_time: number | null;
  last_time: number | null;
  preview?: string;
  prepared?: boolean;
  records_ready?: boolean;
  counts_exact?: boolean;
  avatar?: AvatarRef;
}

export interface ChatRecord {
  sender_username: string;
  time: number;
  base_type: number;
  kind: string;
  summary: string;
  content: string;
  content_text?: string;
  content_format?: string;
  content_fields?: Record<string, unknown>;
  parse_status?: string;
  server_id?: string;
}

export interface ChatMessage {
  message_id: string;
  record_index: number;
  record: ChatRecord;
  sender_display_name: string;
  avatar: AvatarRef;
  direction: 'incoming' | 'outgoing' | 'system' | 'unknown';
  content_truncated?: boolean;
}

export interface MessagePage extends ConversationBinding {
  items: ChatMessage[];
  total: number;
  message_count: number;
  date: string | null;
  date_from: string | null;
  date_to: string | null;
  next_cursor: string | null;
  previous_cursor?: string | null;
}

export interface ChatDatesPage extends ConversationBinding {
  month: string;
  items: { date: string; message_count: number }[];
  months_by_year: Record<string, number[]>;
  months_complete: boolean;
  first_date: string | null;
  last_date: string | null;
  unknown_time_count: number;
  message_count: number;
}

export interface MediaOpenResult extends ConversationBinding {
  message_id: string;
  kind: string;
  status: 'loading' | 'available' | 'missing' | 'unsupported' | 'error' | 'cancelled';
  queued?: boolean;
  path?: string;
  reason?: string;
  error_code?: string;
}

export type ChatListKind = 'all' | 'direct' | 'group';
export type ChatListOrder = 'recent' | 'count' | 'name';

export interface MomentsAlbum {
  id: string;
  username: string;
  title: string;
  post_count: number;
  media_count: number;
  first_time: number | null;
  last_time: number | null;
  read_at: string;
  avatar: AvatarRef;
  avatar_asset_id?: string | null;
}

export interface MomentsInteraction {
  username: string;
  nickname: string;
  content: string;
  to_username: string;
  to_nickname: string;
  create_time: number;
}

export interface MomentsMediaItem {
  index: number;
  type: 'image' | 'video';
  status: string;
  asset_id: string | null;
  width: number | null;
  height: number | null;
  reason: string;
  can_load_remote: boolean;
}

export interface MomentsPost {
  post_id: string;
  record_index: number;
  author: string;
  username: string;
  timestamp: number;
  text: string;
  text_truncated: boolean;
  text_total_chars: number;
  kind: number;
  is_private: boolean;
  link_title: string;
  shared_link: string;
  media: MomentsMediaItem[];
  media_total: number;
  likes: MomentsInteraction[];
  likes_total: number;
  likes_truncated: boolean;
  comments: MomentsInteraction[];
  comments_total: number;
  comments_truncated: boolean;
}

export interface MomentsPostsPage extends MomentsBinding {
  items: MomentsPost[];
  total: number;
  next_cursor: string | null;
  previous_cursor?: string | null;
  post_count?: number;
  query?: string;
  date_from?: string | null;
  date_to?: string | null;
}

export interface MomentsMonthsPage extends MomentsBinding {
  items: { month: string; post_count: number }[];
  months_complete: boolean;
  post_count: number;
  unknown_time_count: number;
  first_date: string | null;
  last_date: string | null;
}

export interface ExportResult {
  summary?: string;
  output?: string;
  output_root?: string;
  html_path?: string;
  json_path?: string;
  groups?: { title?: string; display_name?: string; path: string; message_count?: number }[];
  warnings?: BackendError[];
  partial?: boolean;
}

export interface Job extends SourceBinding {
  id: string;
  kind: string;
  domain: string;
  state: JobState;
  phase: string;
  message: string;
  completed: number;
  total: number;
  progress: number;
  cancelable?: boolean;
  can_cancel?: boolean;
  cancel_requested?: boolean;
  plan?: Record<string, unknown>;
  result?: ExportResult | null;
  error?: BackendError | null;
  progress_detail?: {
    stage: string;
    detail: string;
    unit: string;
    completed: number;
    total: number | null;
    elapsed_seconds?: number;
    rate_per_second?: number | null;
    eta_seconds?: number | null;
  };
}

export interface LightboxItem {
  /** 大图/原图地址（灯箱加载后无缝呈现完整清晰度） */
  url: string;
  /** 可选已缓存缩略图地址（用于零等待首帧占位与底部预览条） */
  thumbUrl?: string;
  title: string;
  subtitle?: string;
  isVideoCover?: boolean;
  postId?: string;
}

export interface ChatParticipant {
  source_username: string;
  display_name: string;
  nickname?: string;
  remark?: string;
  alias?: string;
  avatar?: AvatarRef;
}

export interface ChatConversationDetail {
  conversation: ChatConversation;
  participants: ChatParticipant[];
  participants_total: number;
}

export type ChatMediaFilterKind = 'all' | 'image' | 'video';

export interface ChatMediaGalleryItem {
  message_id: string;
  record_index: number;
  media_kind: 'image' | 'video';
  base_type: number;
  time: number;
  date: string | null;
  sender_username: string;
  sender_display_name: string;
  duration_ms: number;
  summary: string;
}

export interface ChatMediaListPage {
  conversation_id: string;
  kind: ChatMediaFilterKind;
  items: ChatMediaGalleryItem[];
  total: number;
  image_count: number;
  video_count: number;
  offset: number;
  next_offset: number | null;
}

export interface UpdateAssetInfo {
  filename: string;
  url: string;
  sha256: string;
  size: number;
  ui_version?: string;
  min_backend_version?: string;
}

export interface UpdateReleaseManifest {
  schema_version: number;
  version: string;
  tag: string;
  published_at: string;
  release_url: string;
  min_backend_version: string;
  protocol_version: number;
  notes: string;
  hot_ui?: UpdateAssetInfo | null;
  full_package?: UpdateAssetInfo | null;
}

export type UpdateState =
  | 'idle'
  | 'checking'
  | 'available'
  | 'up_to_date'
  | 'downloading'
  | 'verifying'
  | 'ready_reload'
  | 'ready_restart'
  | 'error';

export type UpdateMode = 'none' | 'hot_ui' | 'full_package' | 'manual';

export interface UpdateStatus {
  app_name: string;
  repo: string;
  core_version: string;
  ui_version: string;
  effective_version: string;
  hot_ui_active: boolean;
  can_hot_ui: boolean;
  can_self_replace: boolean;
  state: UpdateState;
  message: string;
  progress: number;
  downloaded_bytes: number;
  total_bytes: number | null;
  has_update: boolean;
  update_mode: UpdateMode;
  last_checked_at: string;
  latest?: UpdateReleaseManifest | null;
  staged_version: string;
  error?: BackendError | null;
  releases_url: string;
  demo: boolean;
}
