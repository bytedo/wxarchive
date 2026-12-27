/**
 * Cult UI 风格：底部居中「灵动任务浮岛」（Dynamic Island）。
 * - 停靠底部居中，100% 避免遮挡顶栏标题与导航按钮；
 * - 无任务时完全静默隐藏，把画幅留给内容；
 * - 普通只读完成任务（如准备相册/读取会话）2.2 秒后自动优雅淡出，导出完成或错误常驻待确认。
 */
import { useEffect } from 'react';
import { AnimatePresence, motion } from 'motion/react';
import { AlertCircle, CheckCircle2, FolderOpen, Loader2, Square, X } from 'lucide-react';
import { openLocalPath } from '@/lib/api';
import { useArchiveStore } from '@/store/useArchiveStore';
import { SlidingNumber } from './SlidingNumber';

export function DynamicIsland() {
  const activeJob = useArchiveStore(s => s.activeJob);
  const lastFinishedJob = useArchiveStore(s => s.lastFinishedJob);
  const dismissed = useArchiveStore(s => s.islandDismissed);
  const error = useArchiveStore(s => s.error);
  const toastMessage = useArchiveStore(s => s.toastMessage);
  const cancelActiveJob = useArchiveStore(s => s.cancelActiveJob);
  const dismissIsland = useArchiveStore(s => s.dismissIsland);
  const clearError = useArchiveStore(s => s.clearError);
  const openResultDialog = useArchiveStore(s => s.openResultDialog);

  const visibleJob = activeJob || (!dismissed ? lastFinishedJob : null);
  const hasError = !!error && !activeJob;
  // 轻提示优先级高于已结束的旧任务条，不遮挡正在执行的活跃任务或错误提示
  const hasToast = !!toastMessage && !activeJob && !hasError;
  const open = !!visibleJob || hasError || hasToast;

  const targetPath = visibleJob?.result?.html_path
    || visibleJob?.result?.output_root
    || visibleJob?.result?.output
    || '';

  // 只读型常规完成任务自动 2.2 秒后收起，避免长期停留干扰阅读
  useEffect(() => {
    if (!activeJob && !dismissed && lastFinishedJob && lastFinishedJob.state === 'succeeded' && !targetPath) {
      const timer = setTimeout(() => dismissIsland(), 2200);
      return () => clearTimeout(timer);
    }
  }, [activeJob, dismissed, lastFinishedJob, targetPath, dismissIsland]);

  const percent = visibleJob
    ? Math.max(0, Math.min(100, Math.round((visibleJob.progress || 0) * 100)))
    : 0;

  return (
    <div className="pointer-events-none fixed bottom-5 left-1/2 z-50 -translate-x-1/2 no-drag">
      <AnimatePresence mode="wait">
        {open && (
          <motion.div
            key={hasError ? 'island-error' : hasToast ? `toast-${toastMessage?.id}` : visibleJob?.id || 'island-job'}
            layout
            initial={{ opacity: 0, y: 18, scale: 0.94 }}
            animate={{ opacity: 1, y: 0, scale: 1 }}
            exit={{ opacity: 0, y: 14, scale: 0.95 }}
            transition={{ type: 'spring', stiffness: 440, damping: 32 }}
            className="pointer-events-auto flex items-center gap-3 rounded-full bg-[#1d1d1f]/92 dark:bg-[#2c2c2e]/95 px-4 py-2 text-[13px] text-[#f5f5f7] shadow-[var(--shadow-island)] backdrop-blur-xl max-w-[540px]"
          >
            {hasToast ? (
              <>
                <CheckCircle2 className="h-4 w-4 shrink-0 text-[#58b884]" />
                <span className="truncate font-medium">{toastMessage?.text}</span>
              </>
            ) : hasError ? (
              <>
                <AlertCircle className="h-4 w-4 shrink-0 text-[#e56464]" />
                <span className="truncate">{error.message}</span>
                <button
                  type="button"
                  onClick={clearError}
                  aria-label="关闭提示"
                  className="ml-1 rounded-full p-1 text-white/60 hover:bg-white/10 hover:text-white transition-colors cursor-pointer"
                >
                  <X className="h-3.5 w-3.5" />
                </button>
              </>
            ) : activeJob ? (
              <>
                <Loader2 className="h-4 w-4 shrink-0 animate-spin text-[#68a8ee]" />
                <div className="flex min-w-0 flex-col gap-0.5">
                  <div className="flex items-center gap-2">
                    <span className="truncate font-medium">{activeJob.message || '正在处理本机归档…'}</span>
                    {activeJob.total > 0 && (
                      <span className="inline-flex items-center gap-0.5 text-xs text-white/65 tabular-nums">
                        <SlidingNumber value={activeJob.completed} />
                        <span>/</span>
                        <span>{activeJob.total}</span>
                      </span>
                    )}
                    {percent > 0 && (
                      <span className="inline-flex items-center text-xs text-white/80 tabular-nums">
                        <SlidingNumber value={percent} />%
                      </span>
                    )}
                  </div>
                  <div className="h-[3px] w-48 overflow-hidden rounded-full bg-white/15">
                    <motion.div
                      className="h-full rounded-full bg-white/85"
                      initial={false}
                      animate={{ width: `${Math.max(8, percent)}%` }}
                      transition={{ duration: 0.25, ease: 'easeOut' }}
                    />
                  </div>
                </div>
                {activeJob.cancelable !== false && (
                  <button
                    type="button"
                    onClick={() => void cancelActiveJob()}
                    className="ml-1 inline-flex items-center gap-1 rounded-full bg-white/10 px-2.5 py-1 text-xs text-white/90 hover:bg-white/20 transition-colors cursor-pointer"
                  >
                    <Square className="h-3 w-3 fill-current" />
                    <span>停止</span>
                  </button>
                )}
              </>
            ) : visibleJob ? (
              <>
                {visibleJob.state === 'failed' ? (
                  <AlertCircle className="h-4 w-4 shrink-0 text-[#e56464]" />
                ) : (
                  <CheckCircle2 className="h-4 w-4 shrink-0 text-[#58b884]" />
                )}
                <span className="truncate font-medium">
                  {visibleJob.result?.summary || visibleJob.error?.message || visibleJob.message || '操作已完成'}
                </span>
                {targetPath && (
                  <>
                    <button
                      type="button"
                      onClick={() => openResultDialog(visibleJob)}
                      className="inline-flex shrink-0 items-center gap-1 rounded-full bg-white/14 px-2.5 py-1 text-xs font-medium text-white hover:bg-white/24 transition-colors cursor-pointer"
                    >
                      <span>查看结果</span>
                    </button>
                    <button
                      type="button"
                      onClick={() => void openLocalPath(targetPath)}
                      className="inline-flex shrink-0 items-center gap-1 rounded-full bg-white/14 px-2.5 py-1 text-xs font-medium text-white hover:bg-white/24 transition-colors cursor-pointer"
                    >
                      <FolderOpen className="h-3.5 w-3.5" />
                      <span>打开</span>
                    </button>
                  </>
                )}
                <button
                  type="button"
                  onClick={dismissIsland}
                  aria-label="收起任务浮岛"
                  className="rounded-full p-1 text-white/60 hover:bg-white/10 hover:text-white transition-colors cursor-pointer"
                >
                  <X className="h-3.5 w-3.5" />
                </button>
              </>
            ) : null}
          </motion.div>
        )}
      </AnimatePresence>
    </div>
  );
}
