/**
 * 微信风格交互式聊天日历定位 Popover：
 * - 调用后端 `chat.dates` 获取真实有记录的月份与每日消息数；
 * - 点击任意有记录的日期直接定位跳转至当天首条消息（保持完整连续时间线，支持自由上下翻动前后日期）；
 * - 自动联动当前视口阅读到的日期，打开即聚焦所在月份并标亮当前日期。
 */
import { useMemo, useState } from 'react';
import * as Popover from '@radix-ui/react-popover';
import { Calendar, ChevronLeft, ChevronRight, Loader2 } from 'lucide-react';
import { cn } from '@/lib/utils';
import { useArchiveStore } from '@/store/useArchiveStore';

const WEEKDAYS = ['一', '二', '三', '四', '五', '六', '日'];

export function ChatCalendarPopover({
  currentDate,
  open: controlledOpen,
  onOpenChange: onControlledOpenChange,
}: {
  currentDate?: string;
  open?: boolean;
  onOpenChange?: (next: boolean) => void;
}) {
  const chatDates = useArchiveStore(s => s.chatDates);
  const loading = useArchiveStore(s => s.chatDatesLoading);
  const hasMoreNewer = useArchiveStore(s => Boolean(s.messagesNextCursor));
  const dateFrom = useArchiveStore(s => s.chatDateFrom);
  const dateTo = useArchiveStore(s => s.chatDateTo);
  const loadChatDates = useArchiveStore(s => s.loadChatDates);
  const jumpToChatDate = useArchiveStore(s => s.jumpToChatDate);
  const jumpToChatLatest = useArchiveStore(s => s.jumpToChatLatest);

  const [internalOpen, setInternalOpen] = useState(false);
  const open = controlledOpen !== undefined ? controlledOpen : internalOpen;
  const setOpen = (next: boolean) => {
    if (onControlledOpenChange) onControlledOpenChange(next);
    else setInternalOpen(next);
  };

  // 所有有消息的年月列表（升序，方便左右跳跃）
  const availableMonths = useMemo(() => {
    if (!chatDates?.months_by_year) return [];
    const result: string[] = [];
    const years = Object.keys(chatDates.months_by_year).sort();
    for (const year of years) {
      const months = [...chatDates.months_by_year[year]].sort((a, b) => a - b);
      for (const m of months) {
        result.push(`${year}-${String(m).padStart(2, '0')}`);
      }
    }
    return result;
  }, [chatDates]);

  const activeMonth = chatDates?.month || '';
  const monthIdx = availableMonths.indexOf(activeMonth);
  const prevMonth = monthIdx > 0 ? availableMonths[monthIdx - 1] : null;
  const nextMonth = monthIdx >= 0 && monthIdx < availableMonths.length - 1 ? availableMonths[monthIdx + 1] : null;

  const dayCounts = useMemo(() => {
    const map = new Map<string, number>();
    for (const item of chatDates?.items || []) {
      map.set(item.date, item.message_count);
    }
    return map;
  }, [chatDates]);

  // 构造当前展示月的日历单元格（周一为每周第一天）
  const calendarCells = useMemo(() => {
    if (!/^\d{4}-\d{2}$/.test(activeMonth)) return [];
    const [year, month] = activeMonth.split('-').map(Number);
    const firstWeekday = (new Date(year, month - 1, 1).getDay() + 6) % 7;
    const daysInMonth = new Date(year, month, 0).getDate();
    const cells: ({ day: number; iso: string; count: number } | null)[] = [];
    for (let i = 0; i < firstWeekday; i += 1) cells.push(null);
    for (let day = 1; day <= daysInMonth; day += 1) {
      const iso = `${activeMonth}-${String(day).padStart(2, '0')}`;
      cells.push({ day, iso, count: dayCounts.get(iso) || 0 });
    }
    return cells;
  }, [activeMonth, dayCounts]);

  const hasDateFilter = !!(dateFrom || dateTo);
  const currentMonth = currentDate && /^\d{4}-\d{2}/.test(currentDate) ? currentDate.slice(0, 7) : '';

  return (
    <Popover.Root
      open={open}
      onOpenChange={next => {
        setOpen(next);
        if (next) {
          // 打开日历时优先切到当前正在阅读的月份，若无则加载最新有记录月份
          if (!chatDates) {
            void loadChatDates(currentMonth || undefined);
          } else if (currentMonth && currentMonth !== activeMonth && availableMonths.includes(currentMonth)) {
            void loadChatDates(currentMonth);
          }
        }
      }}
    >
      <Popover.Trigger asChild>
        <button
          type="button"
          title="按日期定位聊天记录（定位后可自由上下翻阅前后对话）"
          className={cn(
            'inline-flex h-8 items-center gap-1.5 rounded-lg px-2.5 text-[13px] font-medium transition-colors cursor-pointer',
            open || hasDateFilter
              ? 'bg-[var(--accent-soft)] text-[var(--accent)]'
              : 'text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)]',
          )}
        >
          <Calendar className="h-3.5 w-3.5" />
          <span>日历</span>
        </button>
      </Popover.Trigger>
      <Popover.Portal>
        <Popover.Content
          align="end"
          sideOffset={6}
          className="z-40 w-[296px] rounded-2xl border border-[var(--border-subtle)] bg-[var(--bg-elevated)] p-3.5 shadow-[var(--shadow-float)] select-none"
        >
          {/* 月份切换头 */}
          <div className="mb-3 flex items-center justify-between">
            <button
              type="button"
              aria-label="上一个有记录的月"
              disabled={!prevMonth || loading}
              onClick={() => prevMonth && void loadChatDates(prevMonth)}
              className="flex h-7 w-7 items-center justify-center rounded-lg text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] disabled:opacity-30 cursor-pointer"
            >
              <ChevronLeft className="h-4 w-4" />
            </button>

            <div className="flex items-center gap-1.5">
              {availableMonths.length > 1 ? (
                <select
                  aria-label="选择年月"
                  value={activeMonth}
                  onChange={e => void loadChatDates(e.target.value)}
                  className="rounded-lg bg-transparent px-1.5 py-0.5 text-[13.5px] font-semibold text-[var(--text-primary)] outline-none hover:bg-[var(--bg-hover)] cursor-pointer tabular-nums"
                >
                  {availableMonths.map(ym => (
                    <option key={ym} value={ym} className="bg-[var(--bg-elevated)] text-[var(--text-primary)]">
                      {ym.replace('-', ' 年 ')} 月
                    </option>
                  ))}
                </select>
              ) : (
                <span className="text-[13.5px] font-semibold text-[var(--text-primary)] tabular-nums">
                  {activeMonth ? `${activeMonth.replace('-', ' 年 ')} 月` : '按日期定位'}
                </span>
              )}
              {loading && <Loader2 className="h-3.5 w-3.5 animate-spin text-[var(--accent)]" />}
            </div>

            <button
              type="button"
              aria-label="下一个有记录的月"
              disabled={!nextMonth || loading}
              onClick={() => nextMonth && void loadChatDates(nextMonth)}
              className="flex h-7 w-7 items-center justify-center rounded-lg text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] disabled:opacity-30 cursor-pointer"
            >
              <ChevronRight className="h-4 w-4" />
            </button>
          </div>

          {/* 星期标头 */}
          <div className="mb-1.5 grid grid-cols-7 text-center text-[11px] font-medium text-[var(--text-tertiary)]">
            {WEEKDAYS.map(day => (
              <span key={day}>{day}</span>
            ))}
          </div>

          {/* 日历网格 */}
          {!chatDates && loading ? (
            <div className="flex h-[180px] items-center justify-center text-xs text-[var(--text-tertiary)]">
              <Loader2 className="mr-1.5 h-4 w-4 animate-spin text-[var(--accent)]" />
              读取日期分布…
            </div>
          ) : calendarCells.length === 0 ? (
            <div className="flex h-[140px] items-center justify-center text-xs text-[var(--text-tertiary)]">
              当前会话暂无可按日期定位的记录
            </div>
          ) : (
            <div className="grid grid-cols-7 gap-1">
              {calendarCells.map((cell, idx) => {
                if (!cell) return <span key={`pad-${idx}`} />;
                const isViewing = !!currentDate && currentDate === cell.iso;
                const active = cell.count > 0;
                return (
                  <button
                    key={cell.iso}
                    type="button"
                    disabled={!active}
                    title={active ? `跳转至 ${cell.iso}（${cell.count} 条消息）` : `${cell.iso} · 无记录`}
                    onClick={() => {
                      setOpen(false);
                      void jumpToChatDate(cell.iso);
                    }}
                    className={cn(
                      'relative flex h-8 flex-col items-center justify-center rounded-lg text-[12.5px] tabular-nums transition-colors',
                      isViewing
                        ? 'bg-[var(--accent)] font-semibold text-white cursor-pointer'
                        : active
                          ? 'font-medium text-[var(--text-primary)] hover:bg-[var(--bg-hover)] cursor-pointer'
                          : 'text-[var(--text-tertiary)]/40 cursor-default',
                    )}
                  >
                    <span>{cell.day}</span>
                    {active && !isViewing && (
                      <span className="absolute bottom-1 h-1 w-1 rounded-full bg-[var(--accent)]" />
                    )}
                  </button>
                );
              })}
            </div>
          )}

          {/* 底部范围摘要与回最新入口 */}
          <div className="mt-3 flex items-center justify-between gap-2 border-t border-[var(--border-hairline)] pt-2.5 text-[11.5px] text-[var(--text-tertiary)]">
            <span className="truncate tabular-nums">
              {chatDates?.first_date && chatDates?.last_date
                ? `${chatDates.first_date} ~ ${chatDates.last_date}`
                : '点击日期跳转，可上下翻阅'}
            </span>
            {(hasMoreNewer || hasDateFilter) && (
              <button
                type="button"
                onClick={() => {
                  setOpen(false);
                  void jumpToChatLatest();
                }}
                className="shrink-0 font-medium text-[var(--accent)] hover:underline cursor-pointer"
              >
                回到最新
              </button>
            )}
          </div>
        </Popover.Content>
      </Popover.Portal>
    </Popover.Root>
  );
}
