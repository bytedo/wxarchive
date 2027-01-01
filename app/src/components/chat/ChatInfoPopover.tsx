/**
 * 会话详情与成员信息 Popover：
 * - 点击聊天顶栏的会话信息按钮，展示会话起止时间、精确消息数、群聊/单聊成员头像与昵称；
 * - 按需调用 `chat.conversation`，未展开时不产生任何额外请求。
 */
import { useState } from 'react';
import * as Popover from '@radix-ui/react-popover';
import { CalendarRange, Check, Info, Loader2, Users } from 'lucide-react';
import { buildBinaryMediaUrl } from '@/lib/api';
import { cn, formatDateTime } from '@/lib/utils';
import { useArchiveStore } from '@/store/useArchiveStore';
import { ArchiveAvatar } from '@/components/ui/ArchiveAvatar';

export function ChatInfoPopover() {
  const status = useArchiveStore(s => s.status);
  const conversation = useArchiveStore(s => s.activeConversation);
  const cacheRevision = useArchiveStore(s => s.chatRevision);
  const detail = useArchiveStore(s => s.conversationDetail);
  const loading = useArchiveStore(s => s.conversationDetailLoading);
  const selfSenderByAccount = useArchiveStore(s => s.selfSenderByAccount);
  const loadDetail = useArchiveStore(s => s.loadConversationDetail);
  const setChatSelfSender = useArchiveStore(s => s.setChatSelfSender);

  const [open, setOpen] = useState(false);

  if (!conversation) return null;

  const accountId = status?.account_id || '';
  const generation = status?.source_generation || 0;
  const selfUsername = accountId ? selfSenderByAccount[accountId] || '' : '';
  const participants = detail?.participants || [];

  return (
    <Popover.Root
      open={open}
      onOpenChange={next => {
        setOpen(next);
        if (next && !detail) void loadDetail();
      }}
    >
      <Popover.Trigger asChild>
        <button
          type="button"
          title="会话信息与成员"
          aria-label="会话信息与成员"
          className="inline-flex h-8 w-8 items-center justify-center rounded-lg text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)] transition-colors cursor-pointer"
        >
          <Info className="h-4 w-4" />
        </button>
      </Popover.Trigger>
      <Popover.Portal>
        <Popover.Content
          align="end"
          sideOffset={6}
          className="z-40 w-[300px] rounded-2xl border border-[var(--border-subtle)] bg-[var(--bg-elevated)] p-4 shadow-[var(--shadow-float)] select-none"
        >
          <div className="border-b border-[var(--border-hairline)] pb-3">
            <div className="truncate text-[14.5px] font-semibold text-[var(--text-primary)]">
              {conversation.title}
            </div>
            <div className="mt-1 flex items-center gap-1.5 text-[12px] text-[var(--text-tertiary)]">
              <span>{conversation.is_group ? '群聊会话' : '单聊会话'}</span>
              <span>·</span>
              <span className="tabular-nums">{conversation.message_count ?? 0} 条记录</span>
            </div>
          </div>

          <div className="mt-3 flex items-start gap-2 rounded-xl bg-[var(--bg-subtle)] px-3 py-2.5 text-[12px]">
            <CalendarRange className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[var(--text-tertiary)]" />
            <div className="min-w-0 flex-1 space-y-0.5 text-[var(--text-secondary)] tabular-nums">
              <div>首条：{formatDateTime(conversation.first_time)}</div>
              <div>末条：{formatDateTime(conversation.last_time)}</div>
            </div>
          </div>

          <div className="mt-3.5">
            <div className="mb-2 flex items-center justify-between text-[12px] font-medium text-[var(--text-secondary)]">
              <span className="inline-flex items-center gap-1.5">
                <Users className="h-3.5 w-3.5" />
                <span>参与成员</span>
              </span>
              {detail && (
                <span className="text-[11.5px] text-[var(--text-tertiary)] tabular-nums">
                  {detail.participants_total} 人
                </span>
              )}
            </div>

            {loading && !detail ? (
              <div className="flex items-center justify-center py-6 text-xs text-[var(--text-tertiary)]">
                <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin text-[var(--accent)]" />
                读取成员列表…
              </div>
            ) : participants.length === 0 ? (
              <div className="py-4 text-center text-xs text-[var(--text-tertiary)]">暂无缓存成员资料</div>
            ) : (
              <div className="max-h-[210px] space-y-1 overflow-y-auto pr-0.5">
                {participants.map(person => {
                  const avatarUrl =
                    cacheRevision && person.source_username
                      ? buildBinaryMediaUrl('chat-avatar', {
                          account_id: accountId,
                          source_generation: generation,
                          cache_revision: cacheRevision,
                          conversation_id: conversation.id,
                          source_username: person.source_username,
                        })
                      : '';
                  const isSelf = !!selfUsername && selfUsername === person.source_username;
                  return (
                    <div
                      key={person.source_username}
                      className="group flex items-center gap-2.5 rounded-lg px-2 py-1.5 hover:bg-[var(--bg-hover)] transition-colors"
                    >
                      <ArchiveAvatar src={avatarUrl} title={person.display_name} size="xs" />
                      <div className="min-w-0 flex-1">
                        <div className="truncate text-[12.5px] font-medium text-[var(--text-primary)]">
                          {person.display_name}
                        </div>
                        {person.nickname && person.nickname !== person.display_name && (
                          <div className="truncate text-[11px] text-[var(--text-tertiary)]">
                            昵称：{person.nickname}
                          </div>
                        )}
                      </div>
                      <button
                        type="button"
                        onClick={() =>
                          setChatSelfSender(isSelf ? null : person.source_username, person.display_name)
                        }
                        title={isSelf ? '点击取消本人标记' : '设为本人（消息靠右显示）'}
                        className={cn(
                          'shrink-0 inline-flex items-center gap-1 rounded-md px-2 py-0.5 text-[11px] font-medium transition-all cursor-pointer',
                          isSelf
                            ? 'bg-[var(--accent-soft)] text-[var(--accent)]'
                            : 'text-[var(--text-tertiary)] opacity-0 group-hover:opacity-100 hover:bg-[var(--bg-subtle)] hover:text-[var(--text-primary)]',
                        )}
                      >
                        {isSelf && <Check className="h-3 w-3" />}
                        <span>{isSelf ? '本人' : '设为本人'}</span>
                      </button>
                    </div>
                  );
                })}
              </div>
            )}
          </div>
        </Popover.Content>
      </Popover.Portal>
    </Popover.Root>
  );
}
