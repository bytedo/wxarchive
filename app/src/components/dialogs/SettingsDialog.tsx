/**
 * 苹果系统偏好设置风格弹窗：外观主题、减弱动效开关、默认保存目录与分析页开关。
 */
import { useEffect, useState } from 'react';
import * as Switch from '@radix-ui/react-switch';
import { FolderOpen, Loader2, Monitor, Moon, RefreshCw, RotateCcw, Sparkles, Sun } from 'lucide-react';
import { pickDirectory } from '@/lib/api';
import { useArchiveStore } from '@/store/useArchiveStore';
import type { ThemeMode } from '@/types/archive';
import { AnimatedPillTabs } from '@/components/motion/AnimatedPillTabs';
import { AnimatedDialog } from '@/components/ui/AnimatedDialog';

function AppleSwitch({
  checked,
  onCheckedChange,
  label,
  hint,
}: {
  checked: boolean;
  onCheckedChange: (checked: boolean) => void;
  label: string;
  hint: string;
}) {
  return (
    <div className="flex items-center justify-between gap-4 py-1">
      <div>
        <div className="text-[13.5px] font-medium text-[var(--text-primary)]">{label}</div>
        <div className="text-[12px] text-[var(--text-tertiary)]">{hint}</div>
      </div>
      <Switch.Root
        checked={checked}
        onCheckedChange={onCheckedChange}
        className="relative h-6 w-10 shrink-0 rounded-full bg-[var(--border-subtle)] transition-colors data-[state=checked]:bg-[var(--online)] cursor-pointer"
      >
        <Switch.Thumb className="block h-5 w-5 translate-x-0.5 rounded-full bg-white shadow-sm transition-transform data-[state=checked]:translate-x-[18px]" />
      </Switch.Root>
    </div>
  );
}

export function SettingsDialog({
  open,
  onOpenChange,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  const theme = useArchiveStore(s => s.theme);
  const reducedMotion = useArchiveStore(s => s.reducedMotion);
  const autoLoadRemoteThumbs = useArchiveStore(s => s.autoLoadRemoteThumbs);
  const autoCheckUpdates = useArchiveStore(s => s.autoCheckUpdates);
  const updateStatus = useArchiveStore(s => s.updateStatus);
  const appVersion = useArchiveStore(s => s.description?.version);
  const settings = useArchiveStore(s => s.settings);
  const setTheme = useArchiveStore(s => s.setTheme);
  const setReducedMotion = useArchiveStore(s => s.setReducedMotion);
  const setAutoLoadRemoteThumbs = useArchiveStore(s => s.setAutoLoadRemoteThumbs);
  const setAutoCheckUpdates = useArchiveStore(s => s.setAutoCheckUpdates);
  const checkForUpdates = useArchiveStore(s => s.checkForUpdates);
  const setUpdateDialogOpen = useArchiveStore(s => s.setUpdateDialogOpen);
  const rollbackHotUi = useArchiveStore(s => s.rollbackHotUi);
  const saveSettings = useArchiveStore(s => s.saveSettings);

  const [output, setOutput] = useState(settings.output);
  const checkingUpdate = updateStatus?.state === 'checking';
  const hasUpdate = Boolean(updateStatus?.has_update || updateStatus?.state === 'ready_reload' || updateStatus?.state === 'ready_restart');

  useEffect(() => {
    if (open) {
      setOutput(settings.output);
    }
  }, [open, settings.output]);

  return (
    <AnimatedDialog
      open={open}
      onOpenChange={onOpenChange}
      title="偏好设置"
      description="自定义外观主题、动画舒适度与本机归档保存位置。"
    >
      <div className="flex flex-col gap-5">
        <div className="flex items-center justify-between">
          <span className="text-[13.5px] font-medium text-[var(--text-primary)]">界面外观</span>
          <AnimatedPillTabs<ThemeMode>
            layoutId="settings-theme-pill"
            size="xs"
            value={theme}
            onChange={setTheme}
            options={[
              { value: 'light', label: '浅色', icon: <Sun className="h-3.5 w-3.5" /> },
              { value: 'dark', label: '深色', icon: <Moon className="h-3.5 w-3.5" /> },
              { value: 'system', label: '自动', icon: <Monitor className="h-3.5 w-3.5" /> },
            ]}
          />
        </div>

        <AppleSwitch
          checked={autoLoadRemoteThumbs}
          onCheckedChange={setAutoLoadRemoteThumbs}
          label="自动加载朋友圈缩略图"
          hint="开启后滚动到视口内自动加载未缓存的云端缩略图；关闭则仅使用本机缓存"
        />

        <AppleSwitch
          checked={reducedMotion}
          onCheckedChange={setReducedMotion}
          label="减弱过渡动效"
          hint="开启后关闭弹簧与微交互动画，获得更静谧的阅读体验"
        />

        <AppleSwitch
          checked={autoCheckUpdates}
          onCheckedChange={setAutoCheckUpdates}
          label="启动时自动检查更新"
          hint="每次启动自动检测仓库 CHANGELOG.md 新版本并弹出更新内容提示"
        />

        <div>
          <div className="mb-1.5 text-[13px] font-medium text-[var(--text-primary)]">软件版本与热更新</div>
          <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-subtle)] px-3.5 py-2.5">
            <div className="min-w-0">
              <div className="flex items-center gap-2 text-[13px] font-medium text-[var(--text-primary)] tabular-nums">
                <span>微信归档 v{updateStatus?.effective_version || appVersion || '2.1.0'}</span>
                {updateStatus?.hot_ui_active && (
                  <span className="rounded bg-[var(--accent-soft)] px-1.5 py-0.5 text-[10.5px] font-medium text-[var(--accent)]">
                    热更界面
                  </span>
                )}
              </div>
              <div className="mt-0.5 text-[11.5px] text-[var(--text-tertiary)]">
                {updateStatus?.message || '与 GitHub Release 自动同步版本更新'}
              </div>
            </div>

            <div className="flex items-center gap-1.5">
              {updateStatus?.hot_ui_active && (
                <button
                  type="button"
                  onClick={() => void rollbackHotUi()}
                  className="inline-flex h-8 items-center gap-1 rounded-lg px-2.5 text-[12px] font-medium text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)] cursor-pointer"
                >
                  <RotateCcw className="h-3.5 w-3.5" />
                  <span>恢复内置</span>
                </button>
              )}
              <button
                type="button"
                disabled={checkingUpdate}
                onClick={() => {
                  if (hasUpdate) {
                    onOpenChange(false);
                    setUpdateDialogOpen(true);
                  } else {
                    void checkForUpdates(true, false);
                  }
                }}
                className={
                  hasUpdate
                    ? 'inline-flex h-8 items-center gap-1.5 rounded-lg bg-[var(--accent)] px-3 text-[12px] font-medium text-white hover:opacity-90 cursor-pointer'
                    : 'inline-flex h-8 items-center gap-1.5 rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-elevated)] px-3 text-[12px] font-medium text-[var(--text-primary)] hover:bg-[var(--bg-hover)] disabled:opacity-50 cursor-pointer'
                }
              >
                {checkingUpdate ? (
                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                ) : hasUpdate ? (
                  <Sparkles className="h-3.5 w-3.5" />
                ) : (
                  <RefreshCw className="h-3.5 w-3.5" />
                )}
                <span>
                  {checkingUpdate
                    ? '检查中…'
                    : hasUpdate
                      ? `更新至 v${updateStatus?.latest?.version || updateStatus?.staged_version}`
                      : '检查更新'}
                </span>
              </button>
            </div>
          </div>
        </div>

        <div>
          <div className="mb-1.5 text-[13px] font-medium text-[var(--text-primary)]">默认导出目录</div>
          <div className="flex gap-2">
            <input
              type="text"
              value={output}
              onChange={e => setOutput(e.target.value)}
              className="h-9 flex-1 rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-canvas)] px-3 text-[13px] outline-none focus:border-[var(--accent)]"
            />
            <button
              type="button"
              onClick={async () => {
                const picked = await pickDirectory(output);
                if (picked) setOutput(picked);
              }}
              className="inline-flex h-9 items-center gap-1.5 rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-subtle)] px-3 text-[12.5px] font-medium hover:bg-[var(--bg-hover)] cursor-pointer"
            >
              <FolderOpen className="h-3.5 w-3.5" />
              <span>选择</span>
            </button>
          </div>
        </div>

        <div className="flex justify-end gap-2 pt-1">
          <button
            type="button"
            onClick={() => onOpenChange(false)}
            className="h-9 rounded-xl px-4 text-[13px] font-medium text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] cursor-pointer"
          >
            关闭
          </button>
          <button
            type="button"
            onClick={async () => {
              const ok = await saveSettings({ output: output.trim() });
              if (ok) onOpenChange(false);
            }}
            className="h-9 rounded-xl bg-[var(--text-primary)] px-5 text-[13px] font-medium text-[var(--bg-canvas)] hover:opacity-90 cursor-pointer"
          >
            保存设置
          </button>
        </div>
      </div>
    </AnimatedDialog>
  );
}
