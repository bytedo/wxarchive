/**
 * 极简导出确认弹窗：
 * - Apple Segmented Control 切换导出范围（当前 / 已勾选 / 全部）；
 * - 聊天支持六格式胶囊多选与独立日期区间；
 * - 保存路径可一键调用系统原生文件夹选择。
 */
import { useEffect, useState } from 'react';
import { FolderOpen } from 'lucide-react';
import { pickDirectory } from '@/lib/api';
import { cn } from '@/lib/utils';
import { useArchiveStore } from '@/store/useArchiveStore';
import type { ArchiveScope, ExportFormat, RecordScope } from '@/types/archive';
import { AnimatedPillTabs } from '@/components/motion/AnimatedPillTabs';
import { AnimatedDialog } from '@/components/ui/AnimatedDialog';

const ALL_FORMATS: { id: ExportFormat; label: string }[] = [
  { id: 'html', label: '离线网页 (HTML)' },
  { id: 'json', label: 'JSON 原始结构' },
  { id: 'jsonl', label: 'JSONL 流式' },
  { id: 'markdown', label: 'Markdown' },
  { id: 'csv', label: 'CSV 表格' },
  { id: 'txt', label: '纯文本 TXT' },
];

export function ExportDialog({
  open,
  initialScope = 'current',
  onOpenChange,
}: {
  open: boolean;
  initialScope?: ArchiveScope;
  onOpenChange: (open: boolean) => void;
}) {
  const domain = useArchiveStore(s => s.domain);
  const currentItemId = useArchiveStore(s => s.currentItemId);
  const items = useArchiveStore(s => s.items);
  const selectedMap = useArchiveStore(s => s.selectedMap);
  const settings = useArchiveStore(s => s.settings);
  const exportFormats = useArchiveStore(s => s.exportFormats);
  const exportRecordScope = useArchiveStore(s => s.exportRecordScope);
  const exportDateFrom = useArchiveStore(s => s.exportDateFrom);
  const exportDateTo = useArchiveStore(s => s.exportDateTo);
  const chatDateFrom = useArchiveStore(s => s.chatDateFrom);
  const chatDateTo = useArchiveStore(s => s.chatDateTo);

  const setExportFormats = useArchiveStore(s => s.setExportFormats);
  const setExportRecordScope = useArchiveStore(s => s.setExportRecordScope);
  const setExportDateRange = useArchiveStore(s => s.setExportDateRange);
  const saveSettings = useArchiveStore(s => s.saveSettings);
  const startExport = useArchiveStore(s => s.startExport);

  const [scope, setScope] = useState<ArchiveScope>(initialScope);
  const [outputDraft, setOutputDraft] = useState(settings.output);
  const [submitting, setSubmitting] = useState(false);

  useEffect(() => {
    if (open) {
      setScope(initialScope);
      setOutputDraft(settings.output);
    }
  }, [open, initialScope, settings.output]);

  const currentItem = items.find(i => i.id === currentItemId);
  const selectedEntries = Object.values(selectedMap);
  const selectedCount = selectedEntries.length;
  const isChat = domain === 'chat';

  function toggleFormat(fmt: ExportFormat) {
    if (exportFormats.includes(fmt)) {
      if (exportFormats.length > 1) setExportFormats(exportFormats.filter(f => f !== fmt));
    } else {
      setExportFormats([...exportFormats, fmt]);
    }
  }

  async function handleStart() {
    setSubmitting(true);
    try {
      const trimmed = outputDraft.trim();
      if (trimmed && trimmed !== settings.output) {
        await saveSettings({ output: trimmed });
      }
      const ok = await startExport(scope, trimmed || settings.output);
      if (ok) onOpenChange(false);
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <AnimatedDialog
      open={open}
      onOpenChange={onOpenChange}
      title={isChat ? '保存聊天归档' : '保存朋友圈相册'}
      description="导出范围完全独立于当前阅读筛选，绝不会因当前搜索而遗漏记录。"
    >
      <div className="flex flex-col gap-4">
        {/* 导出范围分段切换 */}
        <div>
          <div className="mb-1.5 text-[12.5px] font-medium text-[var(--text-secondary)]">导出对象</div>
          <AnimatedPillTabs<ArchiveScope>
            layoutId="export-scope-pill"
            value={scope}
            onChange={setScope}
            className="w-full grid grid-cols-3"
            options={[
              { value: 'current', label: '当前打开' },
              { value: 'selected', label: `已勾选 (${selectedCount})` },
              { value: 'all', label: isChat ? '全部会话' : '全部相册' },
            ]}
          />
          <p className="mt-1.5 text-[12px] text-[var(--text-tertiary)]">
            {scope === 'current'
              ? currentItem
                ? `将导出「${currentItem.title}」`
                : '当前未选中项目'
              : scope === 'selected'
                ? selectedCount > 0
                  ? `将导出已勾选的 ${selectedCount} 个项目`
                  : '请先在左侧开启批量模式并勾选项目'
                : `将完整导出当前账号下的全部${isChat ? '聊天会话' : '朋友圈相册'}`}
          </p>
          {scope === 'selected' && selectedCount > 0 && (
            <div className="mt-2 flex flex-wrap gap-1">
              {selectedEntries.slice(0, 6).map(entry => (
                <span
                  key={entry.id}
                  className="max-w-[140px] truncate rounded-md bg-[var(--bg-subtle)] px-2 py-0.5 text-[11.5px] text-[var(--text-secondary)]"
                >
                  {entry.title}
                </span>
              ))}
              {selectedCount > 6 && (
                <span className="rounded-md bg-[var(--bg-subtle)] px-2 py-0.5 text-[11.5px] text-[var(--text-tertiary)]">
                  等 {selectedCount} 项
                </span>
              )}
            </div>
          )}
        </div>

        {/* 聊天导出格式与记录时间范围 */}
        {isChat && (
          <>
            <div>
              <div className="mb-1.5 text-[12.5px] font-medium text-[var(--text-secondary)]">导出格式</div>
              <div className="flex flex-wrap gap-1.5">
                {ALL_FORMATS.map(item => {
                  const active = exportFormats.includes(item.id);
                  return (
                    <button
                      key={item.id}
                      type="button"
                      onClick={() => toggleFormat(item.id)}
                      className={cn(
                        'rounded-lg border px-2.5 py-1.5 text-[12.5px] font-medium transition-colors cursor-pointer',
                        active
                          ? 'border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent)]'
                          : 'border-[var(--border-subtle)] bg-[var(--bg-subtle)] text-[var(--text-secondary)] hover:text-[var(--text-primary)]',
                      )}
                    >
                      {item.label}
                    </button>
                  );
                })}
              </div>
            </div>

            <div>
              <div className="mb-1.5 flex items-center justify-between">
                <span className="text-[12.5px] font-medium text-[var(--text-secondary)]">时间范围</span>
                <AnimatedPillTabs<RecordScope>
                  layoutId="export-record-scope-pill"
                  size="xs"
                  value={exportRecordScope}
                  onChange={setExportRecordScope}
                  options={[
                    { value: 'all', label: '全部记录' },
                    { value: 'range', label: '指定日期' },
                  ]}
                />
              </div>
              {exportRecordScope === 'range' && (
                <div className="mt-2 flex flex-col gap-1.5">
                  <div className="flex items-center gap-2">
                    <input
                      type="date"
                      value={exportDateFrom}
                      onChange={e => setExportDateRange(e.target.value, exportDateTo)}
                      className="h-8 flex-1 rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-canvas)] px-2.5 text-[12.5px]"
                    />
                    <span className="text-xs text-[var(--text-tertiary)]">至</span>
                    <input
                      type="date"
                      value={exportDateTo}
                      onChange={e => setExportDateRange(exportDateFrom, e.target.value)}
                      className="h-8 flex-1 rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-canvas)] px-2.5 text-[12.5px]"
                    />
                  </div>
                  {(chatDateFrom || chatDateTo) && (
                    <button
                      type="button"
                      onClick={() => setExportDateRange(chatDateFrom, chatDateTo)}
                      className="self-start text-[11.5px] font-medium text-[var(--accent)] hover:underline cursor-pointer"
                    >
                      使用当前阅读日期（{chatDateFrom || '不限'} ~ {chatDateTo || '不限'}）
                    </button>
                  )}
                </div>
              )}
            </div>
          </>
        )}

        {/* 保存位置 */}
        <div>
          <div className="mb-1.5 text-[12.5px] font-medium text-[var(--text-secondary)]">保存位置</div>
          <div className="flex gap-2">
            <input
              type="text"
              value={outputDraft}
              onChange={e => setOutputDraft(e.target.value)}
              placeholder="输入或选择归档保存路径"
              className="h-9 flex-1 rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-canvas)] px-3 text-[13px] text-[var(--text-primary)] outline-none focus:border-[var(--accent)]"
            />
            <button
              type="button"
              onClick={async () => {
                const picked = await pickDirectory(outputDraft);
                if (picked) setOutputDraft(picked);
              }}
              className="inline-flex h-9 items-center gap-1.5 rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-subtle)] px-3 text-[12.5px] font-medium text-[var(--text-primary)] hover:bg-[var(--bg-hover)] cursor-pointer"
            >
              <FolderOpen className="h-3.5 w-3.5" />
              <span>浏览</span>
            </button>
          </div>
        </div>

        {/* 操作按钮 */}
        <div className="mt-2 flex items-center justify-end gap-2">
          <button
            type="button"
            onClick={() => onOpenChange(false)}
            className="h-9 rounded-xl px-4 text-[13px] font-medium text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] cursor-pointer"
          >
            取消
          </button>
          <button
            type="button"
            disabled={submitting || (scope === 'selected' && selectedCount === 0) || (scope === 'current' && !currentItem)}
            onClick={() => void handleStart()}
            className="h-9 rounded-xl bg-[var(--text-primary)] px-5 text-[13px] font-medium text-[var(--bg-canvas)] hover:opacity-90 disabled:opacity-40 cursor-pointer"
          >
            {submitting ? '正在提交…' : '开始归档'}
          </button>
        </div>
      </div>
    </AnimatedDialog>
  );
}
