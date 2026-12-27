/**
 * 合并转发聊天记录多层嵌套阅读弹窗：
 * - 完整解析 `chat_content.py` 的 `forward` 结构（sender / time / content_text / 递归嵌套 forward）；
 * - 支持层层下钻查看嵌套合并转发，并通过顶部面包屑随时回退上一层。
 */
import { useEffect, useState } from 'react';
import { ChevronLeft, ChevronRight, ExternalLink, FileText, Layers, Link2, MapPin } from 'lucide-react';
import { openExternalUrl } from '@/lib/api';
import { AnimatedDialog } from '@/components/ui/AnimatedDialog';

export interface ForwardChildItem {
  sender?: string;
  time?: string;
  content_text?: string;
  type?: number;
  content_fields?: Record<string, unknown>;
}

export interface ForwardLayer {
  title: string;
  total?: number | null;
  notice?: string;
  items: ForwardChildItem[];
}

export function ForwardMessageDialog({
  root,
  onClose,
}: {
  root: ForwardLayer | null;
  onClose: () => void;
}) {
  const [stack, setStack] = useState<ForwardLayer[]>([]);

  useEffect(() => {
    setStack(root ? [root] : []);
  }, [root]);

  const current = stack.at(-1) || null;
  const depth = stack.length;

  function drillInto(child: ForwardChildItem) {
    const cf = child.content_fields || {};
    if (cf.kind !== 'forward') return;
    const nestedItems = Array.isArray(cf.items) ? (cf.items as ForwardChildItem[]) : [];
    setStack(prev => [
      ...prev,
      {
        title: typeof cf.title === 'string' && cf.title ? cf.title : '嵌套聊天记录',
        total: typeof cf.total === 'number' ? cf.total : nestedItems.length,
        notice: typeof cf.notice === 'string' ? cf.notice : undefined,
        items: nestedItems,
      },
    ]);
  }

  return (
    <AnimatedDialog
      open={!!root}
      onOpenChange={open => {
        if (!open) onClose();
      }}
      title={current?.title || '合并转发记录'}
      description={
        current
          ? `共 ${current.total ?? current.items.length} 条记录${depth > 1 ? ` · 第 ${depth} 层嵌套` : ''}`
          : undefined
      }
      className="max-w-[560px]"
    >
      {current && (
        <div className="flex flex-col gap-3">
          {depth > 1 && (
            <button
              type="button"
              onClick={() => setStack(prev => prev.slice(0, -1))}
              className="inline-flex items-center gap-1 self-start rounded-lg bg-[var(--bg-subtle)] px-2.5 py-1 text-[12px] font-medium text-[var(--accent)] hover:bg-[var(--bg-hover)] cursor-pointer"
            >
              <ChevronLeft className="h-3.5 w-3.5" />
              <span>返回上一层（{stack[depth - 2]?.title}）</span>
            </button>
          )}

          {current.notice && (
            <div className="rounded-xl bg-[var(--bg-subtle)] px-3 py-2 text-[12px] text-[var(--text-secondary)]">
              {current.notice}
            </div>
          )}

          <div className="max-h-[420px] space-y-2.5 overflow-y-auto pr-1">
            {current.items.length === 0 ? (
              <div className="py-10 text-center text-[13px] text-[var(--text-tertiary)]">
                消息中未附带可读取的转发明细。
              </div>
            ) : (
              current.items.map((item, idx) => {
                const cf = (item.content_fields || {}) as Record<string, unknown>;
                const kind = typeof cf.kind === 'string' ? cf.kind : 'text';
                const url = typeof cf.url === 'string' ? cf.url : '';
                const isNestedForward = kind === 'forward';
                const locationLabel =
                  kind === 'location' && typeof cf.location === 'object' && cf.location
                    ? String((cf.location as Record<string, unknown>).label || '')
                    : '';

                return (
                  <div
                    key={idx}
                    className="rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-sidebar)] px-3.5 py-2.5"
                  >
                    <div className="mb-1 flex items-center justify-between gap-2 text-[11.5px] text-[var(--text-tertiary)]">
                      <span className="font-medium text-[var(--text-secondary)]">
                        {item.sender || '聊天成员'}
                      </span>
                      {item.time && <time className="tabular-nums">{item.time}</time>}
                    </div>

                    {isNestedForward ? (
                      <button
                        type="button"
                        onClick={() => drillInto(item)}
                        className="mt-1 flex w-full items-center justify-between gap-2 rounded-lg bg-[var(--bg-elevated)] px-3 py-2 text-left border border-[var(--border-hairline)] hover:bg-[var(--bg-hover)] transition-colors cursor-pointer"
                      >
                        <div className="flex items-center gap-2 min-w-0">
                          <Layers className="h-4 w-4 shrink-0 text-[var(--accent)]" />
                          <span className="truncate text-[13px] font-medium text-[var(--text-primary)]">
                            {typeof cf.title === 'string' && cf.title ? cf.title : '嵌套聊天记录'}
                          </span>
                        </div>
                        <ChevronRight className="h-4 w-4 shrink-0 text-[var(--text-tertiary)]" />
                      </button>
                    ) : kind === 'link' || kind === 'mini_program' ? (
                      <button
                        type="button"
                        disabled={!url}
                        onClick={() => url && void openExternalUrl(url)}
                        className="mt-1 flex w-full items-center gap-2 rounded-lg bg-[var(--bg-elevated)] px-3 py-2 text-left border border-[var(--border-hairline)] hover:bg-[var(--bg-hover)] disabled:cursor-default cursor-pointer"
                      >
                        <Link2 className="h-3.5 w-3.5 shrink-0 text-[var(--accent)]" />
                        <span className="flex-1 truncate text-[13px] text-[var(--text-primary)]">
                          {item.content_text || (typeof cf.title === 'string' ? cf.title : '[链接]')}
                        </span>
                        {url && <ExternalLink className="h-3.5 w-3.5 shrink-0 text-[var(--text-tertiary)]" />}
                      </button>
                    ) : kind === 'file' ? (
                      <div className="mt-1 flex items-center gap-2 text-[13px] text-[var(--text-primary)]">
                        <FileText className="h-4 w-4 shrink-0 text-[var(--accent)]" />
                        <span className="truncate">{item.content_text || '[文件]'}</span>
                      </div>
                    ) : kind === 'location' ? (
                      <div className="mt-1 flex items-center gap-1.5 text-[13px] text-[var(--text-primary)]">
                        <MapPin className="h-4 w-4 shrink-0 text-[#ff3b30]/80" />
                        <span>{locationLabel || item.content_text || '[位置]'}</span>
                      </div>
                    ) : (
                      <div className="whitespace-pre-wrap break-words text-[13.5px] leading-relaxed text-[var(--text-primary)]">
                        {item.content_text || ''}
                      </div>
                    )}
                  </div>
                );
              })
            )}
          </div>
        </div>
      )}
    </AnimatedDialog>
  );
}
