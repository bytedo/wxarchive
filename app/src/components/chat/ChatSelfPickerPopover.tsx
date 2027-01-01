/**
 * 聊天记录「本人视角」选择 Popover：
 * - 允许用户从当前会话成员（自动合并当前消息流发送者与会话参与者）中选择“哪位是用户本人”；
 * - 选中后该发送者的消息将靠右以微信绿气泡样式展示，其余成员靠左展示，实现清晰左右对话区分；
 * - 选择结果按账号持久化保存到本地，同账号下的所有单聊/群聊自动生效，并支持一键取消恢复默认。
 */
import { useMemo, useState } from 'react';
import * as Popover from '@radix-ui/react-popover';
import { Check, Loader2, RotateCcw, Search, UserCheck, UserRound } from 'lucide-react';
import { buildBinaryMediaUrl } from '@/lib/api';
import { cn } from '@/lib/utils';
import { useArchiveStore } from '@/store/useArchiveStore';
import { ArchiveAvatar } from '@/components/ui/ArchiveAvatar';

interface CandidateSender {
  username: string;
  displayName: string;
  secondaryName?: string;
  recentCount: number;
}

export function ChatSelfPickerPopover() {
  const status = useArchiveStore(s => s.status);
  const conversation = useArchiveStore(s => s.activeConversation);
  const cacheRevision = useArchiveStore(s => s.chatRevision);
  const messages = useArchiveStore(s => s.messages);
  const detail = useArchiveStore(s => s.conversationDetail);
  const detailLoading = useArchiveStore(s => s.conversationDetailLoading);
  const selfSenderByAccount = useArchiveStore(s => s.selfSenderByAccount);
  const loadDetail = useArchiveStore(s => s.loadConversationDetail);
  const setChatSelfSender = useArchiveStore(s => s.setChatSelfSender);

  const [open, setOpen] = useState(false);
  const [filter, setFilter] = useState('');

  const accountId = status?.account_id || '';
  const generation = status?.source_generation || 0;
  const selfUsername = accountId ? selfSenderByAccount[accountId] || '' : '';

  // 合并当前已加载消息中的发送者与会话详情参与者，按当前页发言条数降序排列
  const candidates = useMemo<CandidateSender[]>(() => {
    const map = new Map<string, CandidateSender>();

    for (const msg of messages) {
      if (!msg?.record || msg.direction === 'system') continue;
      const username = msg.record.sender_username;
      if (!username) continue;
      const existing = map.get(username);
      if (existing) {
        existing.recentCount += 1;
      } else {
        map.set(username, {
          username,
          displayName: msg.sender_display_name || username,
          recentCount: 1,
        });
      }
    }

    for (const person of detail?.participants || []) {
      const username = person.source_username;
      if (!username) continue;
      const existing = map.get(username);
      const secondary =
        person.nickname && person.nickname !== person.display_name
          ? person.nickname
          : undefined;
      if (existing) {
        if (!existing.displayName || existing.displayName === username) {
          existing.displayName = person.display_name || username;
        }
        if (secondary && !existing.secondaryName) {
          existing.secondaryName = secondary;
        }
      } else {
        map.set(username, {
          username,
          displayName: person.display_name || username,
          secondaryName: person.nickname && person.nickname !== person.display_name ? person.nickname : undefined,
          recentCount: 0,
        });
      }
    }

    return Array.from(map.values()).sort((a, b) => {
      if (a.username === selfUsername) return -1;
      if (b.username === selfUsername) return 1;
      if (b.recentCount !== a.recentCount) return b.recentCount - a.recentCount;
      return a.displayName.localeCompare(b.displayName, 'zh-Hans-CN');
    });
  }, [messages, detail?.participants, selfUsername]);

  const filteredCandidates = useMemo(() => {
    const q = filter.trim().toLowerCase();
    if (!q) return candidates;
    return candidates.filter(
      item =>
        item.displayName.toLowerCase().includes(q)
        || (item.secondaryName && item.secondaryName.toLowerCase().includes(q)),
    );
  }, [candidates, filter]);

  const activeSelfDisplay = useMemo(() => {
    if (!selfUsername) return '';
    return candidates.find(c => c.username === selfUsername)?.displayName || '';
  }, [candidates, selfUsername]);

  if (!conversation) return null;

  return (
    <Popover.Root
      open={open}
      onOpenChange={next => {
        setOpen(next);
        if (next) {
          setFilter('');
          if (!detail) void loadDetail();
        }
      }}
    >
      <Popover.Trigger asChild>
        <button
          type="button"
          title={
            selfUsername
              ? `当前本人视角：${activeSelfDisplay || '已指定'}（靠右展示，点击切换）`
              : '指定哪位成员是用户本人，将其消息靠右展示'
          }
          className={cn(
            'inline-flex h-8 items-center gap-1.5 rounded-lg px-2.5 text-[13px] font-medium transition-colors cursor-pointer',
            open || selfUsername
              ? 'bg-[var(--accent-soft)] text-[var(--accent)]'
              : 'text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)]',
          )}
        >
          {selfUsername ? <UserCheck className="h-3.5 w-3.5" /> : <UserRound className="h-3.5 w-3.5" />}
          <span className="max-w-[78px] truncate">
            {selfUsername ? activeSelfDisplay || '已设本人' : '本人'}
          </span>
        </button>
      </Popover.Trigger>
      <Popover.Portal>
        <Popover.Content
          align="end"
          sideOffset={6}
          className="z-40 w-[304px] rounded-2xl border border-[var(--border-subtle)] bg-[var(--bg-elevated)] p-3.5 shadow-[var(--shadow-float)] select-none"
        >
          <div className="border-b border-[var(--border-hairline)] pb-2.5">
            <div className="flex items-center justify-between gap-2">
              <span className="text-[13.5px] font-semibold text-[var(--text-primary)]">选择本人视角</span>
              {detailLoading && !detail && <Loader2 className="h-3.5 w-3.5 animate-spin text-[var(--accent)]" />}
            </div>
            <p className="mt-1 text-[11.5px] leading-[1.45] text-[var(--text-tertiary)]">
              选定后该成员的消息将显示在右侧，其余在左侧，同账号全部会话通用。
            </p>
          </div>

          {candidates.length > 6 && (
            <div className="relative mt-2.5">
              <Search className="pointer-events-none absolute top-1/2 left-2.5 h-3.5 w-3.5 -translate-y-1/2 text-[var(--text-tertiary)]" />
              <input
                type="text"
                value={filter}
                onChange={e => setFilter(e.target.value)}
                placeholder="筛选会话成员…"
                className="h-8 w-full rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-canvas)] pl-8 pr-2.5 text-[12.5px] text-[var(--text-primary)] placeholder:text-[var(--text-tertiary)] outline-none focus:border-[var(--accent)]"
              />
            </div>
          )}

          <div className="mt-2.5 max-h-[240px] space-y-1 overflow-y-auto pr-0.5">
            {filteredCandidates.length === 0 ? (
              <div className="py-6 text-center text-[12px] text-[var(--text-tertiary)]">
                {detailLoading ? '正在加载会话成员…' : filter ? '未找到匹配成员' : '当前会话暂无可选发送者'}
              </div>
            ) : (
              filteredCandidates.map(item => {
                const selected = item.username === selfUsername;
                const avatarUrl =
                  cacheRevision && item.username
                    ? buildBinaryMediaUrl('chat-avatar', {
                        account_id: accountId,
                        source_generation: generation,
                        cache_revision: cacheRevision,
                        conversation_id: conversation.id,
                        source_username: item.username,
                      })
                    : '';
                return (
                  <button
                    key={item.username}
                    type="button"
                    onClick={() => {
                      if (selected) {
                        setChatSelfSender(null);
                      } else {
                        setChatSelfSender(item.username, item.displayName);
                      }
                      setOpen(false);
                    }}
                    className={cn(
                      'flex w-full items-center gap-2.5 rounded-xl px-2.5 py-2 text-left transition-colors cursor-pointer',
                      selected ? 'bg-[var(--accent-soft)]' : 'hover:bg-[var(--bg-hover)]',
                    )}
                  >
                    <ArchiveAvatar src={avatarUrl} title={item.displayName} size="xs" />
                    <div className="min-w-0 flex-1">
                      <div className="flex items-center gap-1.5">
                        <span className="truncate text-[13px] font-medium text-[var(--text-primary)]">
                          {item.displayName}
                        </span>
                        {selected && (
                          <span className="shrink-0 rounded bg-[var(--accent)]/15 px-1.5 py-0.5 text-[10px] font-medium text-[var(--accent)]">
                            靠右
                          </span>
                        )}
                      </div>
                      <div className="truncate text-[11px] text-[var(--text-tertiary)] tabular-nums">
                        {item.secondaryName ? `昵称：${item.secondaryName}` : null}
                        {item.secondaryName && item.recentCount > 0 ? ' · ' : null}
                        {item.recentCount > 0 ? `当前页 ${item.recentCount} 条` : !item.secondaryName ? '会话成员' : null}
                      </div>
                    </div>
                    {selected && <Check className="h-4 w-4 shrink-0 text-[var(--accent)]" />}
                  </button>
                );
              })
            )}
          </div>

          {selfUsername && (
            <div className="mt-2.5 border-t border-[var(--border-hairline)] pt-2.5">
              <button
                type="button"
                onClick={() => {
                  setChatSelfSender(null);
                  setOpen(false);
                }}
                className="flex w-full items-center justify-center gap-1.5 rounded-lg py-1.5 text-[12px] font-medium text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)] transition-colors cursor-pointer"
              >
                <RotateCcw className="h-3.5 w-3.5" />
                <span>取消本人指定（恢复默认）</span>
              </button>
            </div>
          )}
        </Popover.Content>
      </Popover.Portal>
    </Popover.Root>
  );
}
