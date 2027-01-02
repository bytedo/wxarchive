/**
 * 发现 GitHub 新版本时的右下角极简推送浮卡：
 * - 静默检测到可用新版本或热更新就绪时温和浮现，不阻塞用户当前阅读；
 * - 支持一键打开更新详情/刷新生效，或点击关闭稍后提醒。
 */
import { AnimatePresence, motion } from 'motion/react';
import { RefreshCw, Sparkles, X, Zap } from 'lucide-react';
import { useArchiveStore } from '@/store/useArchiveStore';

export function UpdateToastCard() {
  const updateStatus = useArchiveStore(s => s.updateStatus);
  const dialogOpen = useArchiveStore(s => s.updateDialogOpen);
  const dismissedVersion = useArchiveStore(s => s.updateBannerDismissedVersion);
  const setUpdateDialogOpen = useArchiveStore(s => s.setUpdateDialogOpen);
  const dismissUpdateBanner = useArchiveStore(s => s.dismissUpdateBanner);
  const installAndRestartUpdate = useArchiveStore(s => s.installAndRestartUpdate);

  const state = updateStatus?.state;
  const targetVersion = updateStatus?.latest?.version || updateStatus?.staged_version || '';
  const visible = Boolean(
    updateStatus
      && !dialogOpen
      && targetVersion
      && dismissedVersion !== targetVersion
      && (
        (updateStatus.has_update && state === 'available')
        || state === 'ready_reload'
        || state === 'ready_restart'
      ),
  );

  const isReady = state === 'ready_reload' || state === 'ready_restart';
  const isHotUi = updateStatus?.update_mode === 'hot_ui' || state === 'ready_reload';

  return (
    <AnimatePresence>
      {visible && (
        <motion.div
          initial={{ opacity: 0, y: 16, scale: 0.96 }}
          animate={{ opacity: 1, y: 0, scale: 1 }}
          exit={{ opacity: 0, y: 12, scale: 0.96 }}
          transition={{ type: 'spring', stiffness: 420, damping: 32 }}
          className="apple-glass fixed right-5 bottom-5 z-40 flex w-[312px] items-start gap-3 rounded-2xl border border-[var(--border-subtle)] p-3.5 shadow-[var(--shadow-float)]"
        >
          <span className="mt-0.5 flex h-8 w-8 shrink-0 items-center justify-center rounded-xl bg-[var(--accent-soft)] text-[var(--accent)]">
            {isHotUi ? <Zap className="h-4 w-4" /> : <Sparkles className="h-4 w-4" />}
          </span>

          <div className="min-w-0 flex-1">
            <div className="flex items-center justify-between gap-2">
              <span className="truncate text-[13px] font-semibold text-[var(--text-primary)]">
                {isReady ? `新版本 v${targetVersion} 已就绪` : `发现新版本 v${targetVersion}`}
              </span>
              <button
                type="button"
                aria-label="稍后提醒"
                onClick={dismissUpdateBanner}
                className="flex h-5 w-5 items-center justify-center rounded-md text-[var(--text-tertiary)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)] cursor-pointer"
              >
                <X className="h-3.5 w-3.5" />
              </button>
            </div>
            <p className="mt-0.5 text-[12px] leading-[1.45] text-[var(--text-secondary)]">
              {state === 'ready_reload'
                ? '前端热更新已校验完成，点击即可原地刷新生效。'
                : state === 'ready_restart'
                  ? '新版完整包已准备好，重启即可完成升级。'
                  : isHotUi
                    ? '支持秒级热更新，无需重启软件。'
                    : 'GitHub 已发布新版，支持应用内一键升级。'}
            </p>
            <div className="mt-2.5 flex items-center gap-2">
              {isReady ? (
                <button
                  type="button"
                  onClick={() => void installAndRestartUpdate()}
                  className="inline-flex h-7 items-center gap-1 rounded-lg bg-[var(--accent)] px-2.5 text-[12px] font-medium text-white hover:opacity-90 cursor-pointer"
                >
                  <RefreshCw className="h-3 w-3" />
                  <span>{state === 'ready_reload' ? '立即刷新' : '安装并重启'}</span>
                </button>
              ) : (
                <button
                  type="button"
                  onClick={() => setUpdateDialogOpen(true)}
                  className="inline-flex h-7 items-center gap-1 rounded-lg bg-[var(--text-primary)] px-2.5 text-[12px] font-medium text-[var(--bg-canvas)] hover:opacity-90 cursor-pointer"
                >
                  <span>查看更新</span>
                </button>
              )}
              <button
                type="button"
                onClick={dismissUpdateBanner}
                className="h-7 rounded-lg px-2 text-[12px] text-[var(--text-tertiary)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)] cursor-pointer"
              >
                稍后
              </button>
            </div>
          </div>
        </motion.div>
      )}
    </AnimatePresence>
  );
}
