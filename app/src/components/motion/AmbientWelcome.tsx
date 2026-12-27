/**
 * 极简未连接欢迎页：
 * 纯净原生桌面窗口风格，无极光渐变、无光标发光层、无营销话术，聚焦账号发现与一键连接。
 */
import { motion } from 'motion/react';
import { ArrowRight, Check, Loader2, RefreshCw } from 'lucide-react';
import { useArchiveStore } from '@/store/useArchiveStore';

export function AmbientWelcome() {
  const accounts = useArchiveStore(s => s.accounts);
  const processes = useArchiveStore(s => s.processes);
  const accountId = useArchiveStore(s => s.accountId);
  const pid = useArchiveStore(s => s.pid);
  const discovering = useArchiveStore(s => s.discovering);
  const activeJob = useArchiveStore(s => s.activeJob);
  const demo = useArchiveStore(s => s.description?.demo ?? false);
  const discover = useArchiveStore(s => s.discover);
  const selectAccount = useArchiveStore(s => s.selectAccount);
  const setPid = useArchiveStore(s => s.setPid);
  const connect = useArchiveStore(s => s.connect);

  return (
    <div className="flex h-full w-full flex-col items-center justify-center bg-[var(--bg-canvas)] px-8">
      <motion.div
        initial={{ opacity: 0, y: 8 }}
        animate={{ opacity: 1, y: 0 }}
        transition={{ duration: 0.28, ease: [0.22, 1, 0.36, 1] }}
        className="flex w-full max-w-[420px] flex-col items-center text-center"
      >
        <div className="mb-4 flex h-12 w-12 items-center justify-center rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-elevated)]">
          <img src="/app-mark.svg" alt="微信归档" className="h-8 w-8" />
        </div>

        <h1 className="text-[22px] font-semibold tracking-tight text-[var(--text-primary)]">
          微信归档
        </h1>
        <p className="mt-1.5 text-[13.5px] leading-relaxed text-[var(--text-secondary)]">
          本机阅读、检索与离线保存朋友圈及聊天记录
        </p>

        {/* 简洁来源选择卡片 */}
        <div className="mt-7 w-full rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-elevated)] p-4 text-left">
          <div className="flex flex-col gap-3.5">
            <div className="flex items-center justify-between">
              <span className="text-[12.5px] font-medium text-[var(--text-secondary)]">
                {demo ? '演示数据源' : '本机账号'}
              </span>
              <button
                type="button"
                onClick={() => void discover()}
                disabled={discovering}
                className="inline-flex items-center gap-1.5 rounded-lg px-2 py-1 text-[12px] font-medium text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)] transition-colors cursor-pointer"
              >
                <RefreshCw className={`h-3 w-3 ${discovering ? 'animate-spin' : ''}`} />
                <span>{accounts.length ? '重新发现' : '发现账号'}</span>
              </button>
            </div>

            {accounts.length === 0 ? (
              <div className="rounded-lg bg-[var(--bg-subtle)] px-3.5 py-4 text-center">
                <p className="text-[12.5px] text-[var(--text-secondary)]">
                  请先在电脑上登录微信，再点击「发现账号」。
                </p>
              </div>
            ) : (
              <div className="flex flex-col gap-1.5">
                {accounts.map(account => {
                  const selected = account.id === accountId;
                  return (
                    <button
                      key={account.id}
                      type="button"
                      onClick={() => void selectAccount(account.id)}
                      className={`flex items-center justify-between rounded-lg px-3 py-2.5 text-left transition-colors cursor-pointer border ${
                        selected
                          ? 'border-[var(--text-primary)] bg-[var(--bg-subtle)]'
                          : 'border-transparent bg-[var(--bg-subtle)]/60 hover:bg-[var(--bg-hover)]'
                      }`}
                    >
                      <div className="min-w-0">
                        <div className="truncate text-[13.5px] font-medium text-[var(--text-primary)]">
                          {account.title}
                        </div>
                        <div className="truncate text-[12px] text-[var(--text-tertiary)]">
                          {account.subtitle || (account.demo ? '合成演示数据' : '本机缓存')}
                        </div>
                      </div>
                      {selected && (
                        <span className="ml-2 flex h-4.5 w-4.5 shrink-0 items-center justify-center rounded-full bg-[var(--text-primary)] text-[var(--bg-canvas)]">
                          <Check className="h-3 w-3 stroke-[2.5]" />
                        </span>
                      )}
                    </button>
                  );
                })}

                {processes.length > 1 && (
                  <div className="mt-1 flex items-center justify-between gap-2 text-xs text-[var(--text-secondary)]">
                    <span>微信进程</span>
                    <select
                      value={pid}
                      onChange={e => setPid(Number(e.target.value))}
                      className="rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-canvas)] px-2.5 py-1 text-xs text-[var(--text-primary)] outline-none"
                    >
                      {processes.map(proc => (
                        <option key={proc.pid} value={proc.pid}>
                          PID {proc.pid} · {proc.version || proc.title}
                        </option>
                      ))}
                    </select>
                  </div>
                )}
              </div>
            )}

            <button
              type="button"
              disabled={!accountId || !!activeJob}
              onClick={() => void connect()}
              className="mt-0.5 flex h-9.5 w-full items-center justify-center gap-2 rounded-lg bg-[var(--text-primary)] text-[13.5px] font-medium text-[var(--bg-canvas)] transition-opacity hover:opacity-90 disabled:opacity-40 cursor-pointer"
            >
              {activeJob ? (
                <>
                  <Loader2 className="h-4 w-4 animate-spin" />
                  <span>正在连接…</span>
                </>
              ) : (
                <>
                  <span>进入归档工作台</span>
                  <ArrowRight className="h-4 w-4" />
                </>
              )}
            </button>
          </div>
        </div>

        <p className="mt-4 text-[12px] text-[var(--text-tertiary)]">
          仅在本机处理，不联网上传数据
        </p>
      </motion.div>
    </div>
  );
}
