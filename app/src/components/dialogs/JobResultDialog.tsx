/**
 * 任务与多项目导出结果详情弹窗：
 * - 清晰区分总保存摘要、每个成功分组（名称、消息/动态数、独立目录打开或复制路径）与媒体完整性提示；
 * - 浏览器预览模式自动降级为复制路径并弹出轻提示，Tauri 模式直接拉起系统文件管理器。
 */
import { AlertTriangle, CheckCircle2, Copy, FolderOpen, XCircle } from 'lucide-react';
import { openLocalPath } from '@/lib/api';
import { useArchiveStore } from '@/store/useArchiveStore';
import { AnimatedDialog } from '@/components/ui/AnimatedDialog';

export function JobResultDialog() {
  const job = useArchiveStore(s => s.resultDialogJob);
  const openResultDialog = useArchiveStore(s => s.openResultDialog);
  const showToast = useArchiveStore(s => s.showToast);

  const result = job?.result;
  const groups = result?.groups || [];
  const warnings = result?.warnings || [];
  const rootPath = result?.html_path || result?.output_root || result?.output || '';

  async function openOrCopy(targetPath: string) {
    if (!targetPath) return;
    const opened = await openLocalPath(targetPath);
    if (!opened) {
      try {
        await navigator.clipboard.writeText(targetPath);
        showToast('已复制归档路径到剪贴板');
      } catch {
        showToast(targetPath);
      }
    }
  }

  async function copyPath(targetPath: string) {
    try {
      await navigator.clipboard.writeText(targetPath);
      showToast('已复制路径');
    } catch {
      showToast('复制失败');
    }
  }

  const stateLabel =
    job?.state === 'succeeded'
      ? '归档已完成'
      : job?.state === 'partial'
        ? '部分完成'
        : job?.state === 'cancelled'
          ? '任务已停止'
          : '任务未完成';

  return (
    <AnimatedDialog
      open={!!job}
      onOpenChange={next => {
        if (!next) openResultDialog(null);
      }}
      title={stateLabel}
      description={result?.summary || job?.error?.message || job?.message || ''}
      className="max-w-[540px]"
    >
      {job && (
        <div className="flex flex-col gap-4">
          {/* 顶层状态与主目录入口 */}
          <div className="flex items-center justify-between gap-3 rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-subtle)] px-3.5 py-3">
            <div className="flex min-w-0 items-center gap-2.5">
              {job.state === 'failed' ? (
                <XCircle className="h-5 w-5 shrink-0 text-[#ff3b30]" />
              ) : job.state === 'partial' ? (
                <AlertTriangle className="h-5 w-5 shrink-0 text-[#ff9f0a]" />
              ) : (
                <CheckCircle2 className="h-5 w-5 shrink-0 text-[var(--online)]" />
              )}
              <div className="min-w-0">
                <div className="truncate text-[13px] font-medium text-[var(--text-primary)]">
                  {rootPath ? '保存路径' : stateLabel}
                </div>
                {rootPath && (
                  <div className="truncate text-[11.5px] text-[var(--text-tertiary)]" title={rootPath}>
                    {rootPath}
                  </div>
                )}
              </div>
            </div>

            {rootPath && (
              <div className="flex shrink-0 items-center gap-1">
                <button
                  type="button"
                  title="复制路径"
                  onClick={() => void copyPath(rootPath)}
                  className="flex h-8 w-8 items-center justify-center rounded-lg text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)] cursor-pointer"
                >
                  <Copy className="h-3.5 w-3.5" />
                </button>
                <button
                  type="button"
                  onClick={() => void openOrCopy(rootPath)}
                  className="inline-flex h-8 items-center gap-1.5 rounded-lg bg-[var(--text-primary)] px-3 text-[12.5px] font-medium text-[var(--bg-canvas)] hover:opacity-90 cursor-pointer"
                >
                  <FolderOpen className="h-3.5 w-3.5" />
                  <span>打开位置</span>
                </button>
              </div>
            )}
          </div>

          {/* 分组导出清单 */}
          {groups.length > 0 && (
            <div>
              <div className="mb-2 text-[12px] font-medium text-[var(--text-secondary)]">
                已保存项目（{groups.length}）
              </div>
              <div className="max-h-[220px] overflow-y-auto rounded-xl border border-[var(--border-hairline)] divide-y divide-[var(--border-hairline)]">
                {groups.map((group, idx) => {
                  const name = group.display_name || group.title || `项目 ${idx + 1}`;
                  return (
                    <div key={`${group.path}-${idx}`} className="flex items-center justify-between gap-3 px-3.5 py-2.5">
                      <div className="min-w-0">
                        <div className="flex items-center gap-2">
                          <span className="truncate text-[13px] font-medium text-[var(--text-primary)]">{name}</span>
                          {typeof group.message_count === 'number' && (
                            <span className="shrink-0 text-[11.5px] text-[var(--text-tertiary)] tabular-nums">
                              {group.message_count} 条
                            </span>
                          )}
                        </div>
                        <div className="truncate text-[11px] text-[var(--text-tertiary)]" title={group.path}>
                          {group.path}
                        </div>
                      </div>
                      <button
                        type="button"
                        onClick={() => void openOrCopy(group.path)}
                        className="shrink-0 rounded-lg bg-[var(--bg-subtle)] px-2.5 py-1 text-[12px] font-medium text-[var(--text-primary)] hover:bg-[var(--bg-hover)] cursor-pointer"
                      >
                        打开
                      </button>
                    </div>
                  );
                })}
              </div>
            </div>
          )}

          {/* 媒体缺失或部分提示（与任务失败分开展示） */}
          {warnings.length > 0 && (
            <div className="rounded-xl border border-[#ff9f0a]/30 bg-[#ff9f0a]/8 px-3.5 py-2.5 text-[12.5px]">
              <div className="mb-1 flex items-center gap-1.5 font-medium text-[#b26a00] dark:text-[#ffd60a]">
                <AlertTriangle className="h-3.5 w-3.5" />
                <span>资源完整性说明（{warnings.length}）</span>
              </div>
              <ul className="space-y-1 pl-5 list-disc text-[var(--text-secondary)]">
                {warnings.slice(0, 6).map((w, i) => (
                  <li key={`${w.code}-${i}`}>{w.message}</li>
                ))}
              </ul>
            </div>
          )}

          <div className="flex justify-end">
            <button
              type="button"
              onClick={() => openResultDialog(null)}
              className="h-9 rounded-xl bg-[var(--bg-subtle)] px-4 text-[13px] font-medium text-[var(--text-primary)] hover:bg-[var(--bg-hover)] cursor-pointer"
            >
              完成
            </button>
          </div>
        </div>
      )}
    </AnimatedDialog>
  );
}
