/**
 * 全局 React 错误边界：
 * 彻底杜绝任何未捕获组件异常导致“静默白屏”，提供清晰的中文错误摘要、堆栈复制与一键安全恢复。
 */
import { Component, type ErrorInfo, type ReactNode } from 'react';
import { AlertTriangle, Copy, RotateCcw } from 'lucide-react';

interface State {
  error: Error | null;
  componentStack: string;
  copied: boolean;
}

export class ErrorBoundary extends Component<{ children: ReactNode }, State> {
  state: State = { error: null, componentStack: '', copied: false };

  static getDerivedStateFromError(error: Error): Partial<State> {
    return { error };
  }

  componentDidCatch(error: Error, info: ErrorInfo) {
    console.error('[ErrorBoundary]', error, info.componentStack);
    this.setState({ error, componentStack: info.componentStack || '' });
  }

  render() {
    const { error, componentStack, copied } = this.state;
    if (!error) return this.props.children;

    const detail = `${error.name}: ${error.message}\n${error.stack || ''}\n${componentStack}`.trim();

    return (
      <div className="flex h-full w-full items-center justify-center bg-[var(--bg-canvas)] p-6 text-[var(--text-primary)]">
        <div className="w-full max-w-[540px] rounded-2xl border border-[var(--border-subtle)] bg-[var(--bg-elevated)] p-6 shadow-[var(--shadow-float)]">
          <div className="flex items-center gap-2.5 text-[#ff3b30]">
            <AlertTriangle className="h-5 w-5 shrink-0" />
            <h1 className="text-[17px] font-semibold">界面渲染遇到意外异常</h1>
          </div>
          <p className="mt-2 text-[13px] text-[var(--text-secondary)]">
            已自动拦截本次异常避免纯白屏，你的本机数据与缓存均安全无损。请复制下方诊断信息反馈修复，或点击重新加载恢复界面。
          </p>

          <pre className="mt-4 max-h-[220px] overflow-auto rounded-xl bg-[var(--bg-subtle)] p-3 text-[11.5px] leading-relaxed text-[var(--text-secondary)] whitespace-pre-wrap break-all select-text">
            {detail}
          </pre>

          <div className="mt-5 flex items-center justify-end gap-2">
            <button
              type="button"
              onClick={() => {
                void navigator.clipboard?.writeText(detail).then(() => {
                  this.setState({ copied: true });
                  setTimeout(() => this.setState({ copied: false }), 1600);
                });
              }}
              className="inline-flex h-9 items-center gap-1.5 rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-subtle)] px-3.5 text-[13px] font-medium hover:bg-[var(--bg-hover)] cursor-pointer"
            >
              <Copy className="h-3.5 w-3.5" />
              <span>{copied ? '已复制诊断信息' : '复制诊断信息'}</span>
            </button>
            <button
              type="button"
              onClick={() => window.location.reload()}
              className="inline-flex h-9 items-center gap-1.5 rounded-xl bg-[var(--text-primary)] px-4 text-[13px] font-medium text-[var(--bg-canvas)] hover:opacity-90 cursor-pointer"
            >
              <RotateCcw className="h-3.5 w-3.5" />
              <span>重新加载界面</span>
            </button>
          </div>
        </div>
      </div>
    );
  }
}
