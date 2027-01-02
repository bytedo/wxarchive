/**
 * 新版本更新内容提示与双通道更新弹窗：
 * - 启动自动检测到新版本（基于仓库 CHANGELOG.md）或用户手动检查时弹出；
 * - 将 CHANGELOG.md 中的分组标题、加粗要点与行内代码安全渲染为结构化 React 视图（零 HTML 注入）；
 * - 支持一键秒级前端热更新、完整便携包自动替换重启、下载进度反馈、稍后提醒与一键恢复内置界面。
 */
import type { ReactNode } from 'react';
import {
  CheckCircle2,
  Download,
  ExternalLink,
  Loader2,
  Package,
  RefreshCw,
  RotateCcw,
  Sparkles,
  Zap,
} from 'lucide-react';
import { openExternalUrl } from '@/lib/api';
import { useArchiveStore } from '@/store/useArchiveStore';
import { AnimatedDialog } from '@/components/ui/AnimatedDialog';

function formatBytes(bytes: number | null | undefined): string {
  if (!bytes || bytes <= 0) return '';
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

/** 将行内 **加粗** 与 `代码` 片段安全拆分为纯 React 节点，杜绝 XSS。 */
function renderInlineTokens(text: string): ReactNode[] {
  const parts = text.split(/(\*\*[^*]+\*\*|`[^`]+`)/g);
  return parts.map((segment, idx) => {
    if (segment.startsWith('**') && segment.endsWith('**') && segment.length > 4) {
      return (
        <strong key={idx} className="font-semibold text-[var(--text-primary)]">
          {segment.slice(2, -2)}
        </strong>
      );
    }
    if (segment.startsWith('`') && segment.endsWith('`') && segment.length > 2) {
      return (
        <code
          key={idx}
          className="mx-0.5 rounded bg-[var(--bg-subtle)] px-1 py-0.5 font-mono text-[11.5px] text-[var(--text-primary)]"
        >
          {segment.slice(1, -1)}
        </code>
      );
    }
    return segment;
  });
}

/** 将仓库 CHANGELOG.md 的版本更新正文渲染为清晰的分组列表。 */
function ChangelogNotesView({ notes }: { notes: string }) {
  const lines = notes.split(/\r?\n/);
  const blocks: ReactNode[] = [];
  let listItems: string[] = [];

  const flushList = (keyPrefix: number) => {
    if (!listItems.length) return;
    blocks.push(
      <ul key={`ul-${keyPrefix}`} className="space-y-1.5 pl-4 text-[12.5px] leading-[1.6] text-[var(--text-secondary)] list-disc">
        {listItems.map((item, i) => (
          <li key={i}>{renderInlineTokens(item)}</li>
        ))}
      </ul>,
    );
    listItems = [];
  };

  lines.forEach((raw, idx) => {
    const line = raw.trim();
    if (!line) {
      flushList(idx);
      return;
    }
    if (line.startsWith('### ')) {
      flushList(idx);
      blocks.push(
        <h4 key={`h-${idx}`} className="pt-2 first:pt-0 text-[12.5px] font-semibold text-[var(--text-primary)]">
          {line.slice(4).trim()}
        </h4>,
      );
      return;
    }
    if (line.startsWith('- ') || line.startsWith('* ')) {
      listItems.push(line.slice(2).trim());
      return;
    }
    flushList(idx);
    blocks.push(
      <p key={`p-${idx}`} className="text-[12.5px] leading-[1.6] text-[var(--text-secondary)]">
        {renderInlineTokens(line)}
      </p>,
    );
  });
  flushList(lines.length);

  return <div className="space-y-2">{blocks}</div>;
}

export function UpdateDialog() {
  const open = useArchiveStore(s => s.updateDialogOpen);
  const setOpen = useArchiveStore(s => s.setUpdateDialogOpen);
  const updateStatus = useArchiveStore(s => s.updateStatus);
  const checkForUpdates = useArchiveStore(s => s.checkForUpdates);
  const applyUpdate = useArchiveStore(s => s.applyUpdate);
  const installAndRestartUpdate = useArchiveStore(s => s.installAndRestartUpdate);
  const cancelUpdateDownload = useArchiveStore(s => s.cancelUpdateDownload);
  const rollbackHotUi = useArchiveStore(s => s.rollbackHotUi);
  const dismissUpdateBanner = useArchiveStore(s => s.dismissUpdateBanner);

  const latest = updateStatus?.latest;
  const state = updateStatus?.state || 'idle';
  const mode = updateStatus?.update_mode || 'none';
  const isBusy = state === 'checking' || state === 'downloading' || state === 'verifying';
  const isHotUi = mode === 'hot_ui';
  const assetSize = isHotUi ? latest?.hot_ui?.size : latest?.full_package?.size;
  const pct = Math.max(0, Math.min(100, Math.round((updateStatus?.progress || 0) * 100)));

  const dialogTitle = updateStatus?.has_update && latest
    ? `发现新版本 v${latest.version}`
    : '软件更新';
  const dialogDesc = updateStatus?.has_update && latest
    ? `${latest.published_at ? `发布日期 ${latest.published_at} · ` : ''}更新日志同步自仓库 CHANGELOG.md`
    : '每次启动自动检查仓库 CHANGELOG.md 版本更新，支持秒级前端热更新与完整包升级。';

  return (
    <AnimatedDialog
      open={open}
      onOpenChange={next => {
        if (!next && updateStatus?.has_update) {
          dismissUpdateBanner();
        }
        setOpen(next);
      }}
      title={dialogTitle}
      description={dialogDesc}
    >
      <div className="flex flex-col gap-4">
        {/* 版本摘要卡片 */}
        <div className="rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-subtle)] p-4">
          <div className="flex items-center justify-between gap-3">
            <div>
              <div className="text-[12px] text-[var(--text-tertiary)]">当前版本</div>
              <div className="mt-0.5 flex items-center gap-2">
                <span className="text-[16px] font-semibold text-[var(--text-primary)] tabular-nums">
                  v{updateStatus?.effective_version || '—'}
                </span>
                {updateStatus?.hot_ui_active && (
                  <span className="rounded-md bg-[var(--accent-soft)] px-1.5 py-0.5 text-[11px] font-medium text-[var(--accent)]">
                    热更界面（核心 v{updateStatus.core_version}）
                  </span>
                )}
              </div>
            </div>

            {updateStatus?.has_update && latest ? (
              <div className="text-right">
                <div className="text-[12px] text-[var(--text-tertiary)]">最新版本</div>
                <div className="mt-0.5 flex items-center justify-end gap-1.5">
                  <Sparkles className="h-3.5 w-3.5 text-[var(--accent)]" />
                  <span className="text-[16px] font-semibold text-[var(--accent)] tabular-nums">
                    v{latest.version}
                  </span>
                </div>
              </div>
            ) : (
              <span className="inline-flex items-center gap-1 rounded-full bg-[var(--bg-elevated)] px-2.5 py-1 text-[12px] font-medium text-[var(--text-secondary)]">
                <CheckCircle2 className="h-3.5 w-3.5 text-[var(--online)]" />
                <span>{state === 'checking' ? '检测中' : '已是最新'}</span>
              </span>
            )}
          </div>

          {/* 更新通道标识 */}
          {updateStatus?.has_update && latest && (
            <div className="mt-3 flex flex-wrap items-center gap-2 border-t border-[var(--border-hairline)] pt-3 text-[12px]">
              {isHotUi ? (
                <span className="inline-flex items-center gap-1 rounded-md bg-[var(--accent-soft)] px-2 py-0.5 font-medium text-[var(--accent)]">
                  <Zap className="h-3 w-3" />
                  <span>秒级前端热更新 · 无需重启</span>
                </span>
              ) : (
                <span className="inline-flex items-center gap-1 rounded-md bg-[var(--bg-elevated)] px-2 py-0.5 font-medium text-[var(--text-secondary)]">
                  <Package className="h-3 w-3" />
                  <span>{updateStatus.can_self_replace ? '完整便携包升级 · 自动替换重启' : '完整便携包升级'}</span>
                </span>
              )}
              {assetSize ? (
                <span className="text-[var(--text-tertiary)] tabular-nums">约 {formatBytes(assetSize)}</span>
              ) : null}
              <span className="text-[var(--text-tertiary)]">· SHA-256 校验</span>
            </div>
          )}
        </div>

        {/* 结构化更新内容（来自仓库 CHANGELOG.md） */}
        {latest?.notes && (
          <div>
            <div className="mb-1.5 flex items-center justify-between text-[12.5px] font-medium text-[var(--text-secondary)]">
              <span>更新内容（{latest.tag}）</span>
              <span className="text-[11px] font-normal text-[var(--text-tertiary)]">CHANGELOG.md</span>
            </div>
            <div className="max-h-[220px] overflow-y-auto rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-canvas)] p-3.5">
              <ChangelogNotesView notes={latest.notes} />
            </div>
          </div>
        )}

        {/* 下载与校验进度 */}
        {(state === 'downloading' || state === 'verifying') && (
          <div className="rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-canvas)] p-3.5">
            <div className="flex items-center justify-between text-[12.5px]">
              <span className="inline-flex items-center gap-1.5 font-medium text-[var(--text-primary)]">
                <Loader2 className="h-3.5 w-3.5 animate-spin text-[var(--accent)]" />
                <span>{updateStatus?.message || '正在下载更新…'}</span>
              </span>
              <span className="text-[var(--text-tertiary)] tabular-nums">{pct}%</span>
            </div>
            <div className="mt-2 h-1.5 w-full overflow-hidden rounded-full bg-[var(--bg-subtle)]">
              <div
                className="h-full rounded-full bg-[var(--accent)] transition-all duration-200"
                style={{ width: `${Math.max(4, pct)}%` }}
              />
            </div>
          </div>
        )}

        {/* 状态/错误提示 */}
        {state !== 'downloading' && state !== 'verifying' && updateStatus?.message && (
          <div
            className={
              state === 'error'
                ? 'rounded-xl border border-[#ff3b30]/25 bg-[#ff3b30]/8 px-3.5 py-2.5 text-[12.5px] text-[#ff3b30]'
                : 'rounded-xl bg-[var(--bg-subtle)] px-3.5 py-2.5 text-[12.5px] text-[var(--text-secondary)]'
            }
          >
            {updateStatus.message}
          </div>
        )}

        {/* 底部操作区 */}
        <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={() => void openExternalUrl(latest?.release_url || updateStatus?.releases_url || 'https://github.com/bytedo/wxarchive/releases')}
              className="inline-flex h-9 items-center gap-1.5 rounded-xl px-3 text-[12.5px] font-medium text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)] cursor-pointer"
            >
              <ExternalLink className="h-3.5 w-3.5" />
              <span>GitHub 发布页</span>
            </button>

            {updateStatus?.hot_ui_active && !isBusy && (
              <button
                type="button"
                onClick={() => void rollbackHotUi()}
                className="inline-flex h-9 items-center gap-1.5 rounded-xl px-3 text-[12.5px] font-medium text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)] cursor-pointer"
              >
                <RotateCcw className="h-3.5 w-3.5" />
                <span>恢复内置界面</span>
              </button>
            )}
          </div>

          <div className="flex items-center gap-2">
            {updateStatus?.has_update && state !== 'downloading' && state !== 'verifying' && (
              <button
                type="button"
                onClick={() => {
                  dismissUpdateBanner();
                  setOpen(false);
                }}
                className="h-9 rounded-xl px-3.5 text-[13px] font-medium text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] cursor-pointer"
              >
                稍后提醒
              </button>
            )}

            {state === 'downloading' ? (
              <button
                type="button"
                onClick={() => void cancelUpdateDownload()}
                className="h-9 rounded-xl border border-[var(--border-subtle)] px-4 text-[13px] font-medium text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] cursor-pointer"
              >
                取消下载
              </button>
            ) : state === 'ready_reload' ? (
              <button
                type="button"
                onClick={() => void installAndRestartUpdate()}
                className="inline-flex h-9 items-center gap-1.5 rounded-xl bg-[var(--accent)] px-4 text-[13px] font-medium text-white hover:opacity-90 cursor-pointer"
              >
                <RefreshCw className="h-3.5 w-3.5" />
                <span>立即刷新生效</span>
              </button>
            ) : state === 'ready_restart' ? (
              <button
                type="button"
                onClick={() => void installAndRestartUpdate()}
                className="inline-flex h-9 items-center gap-1.5 rounded-xl bg-[var(--accent)] px-4 text-[13px] font-medium text-white hover:opacity-90 cursor-pointer"
              >
                <RefreshCw className="h-3.5 w-3.5" />
                <span>{updateStatus?.can_self_replace ? '立即安装并重启' : '打开升级包目录'}</span>
              </button>
            ) : updateStatus?.has_update ? (
              <button
                type="button"
                disabled={isBusy}
                onClick={() => void applyUpdate()}
                className="inline-flex h-9 items-center gap-1.5 rounded-xl bg-[var(--text-primary)] px-4 text-[13px] font-medium text-[var(--bg-canvas)] hover:opacity-90 disabled:opacity-50 cursor-pointer"
              >
                {isHotUi ? <Zap className="h-3.5 w-3.5" /> : <Download className="h-3.5 w-3.5" />}
                <span>{isHotUi ? '立即热更新' : mode === 'manual' ? '前往下载' : '下载并升级'}</span>
              </button>
            ) : (
              <button
                type="button"
                disabled={isBusy}
                onClick={() => void checkForUpdates(true, false)}
                className="inline-flex h-9 items-center gap-1.5 rounded-xl bg-[var(--text-primary)] px-4 text-[13px] font-medium text-[var(--bg-canvas)] hover:opacity-90 disabled:opacity-50 cursor-pointer"
              >
                {state === 'checking' ? (
                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                ) : (
                  <RefreshCw className="h-3.5 w-3.5" />
                )}
                <span>重新检查</span>
              </button>
            )}
          </div>
        </div>
      </div>
    </AnimatedDialog>
  );
}
