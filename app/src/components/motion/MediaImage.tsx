/**
 * 零 Base64 高速原生二进制图片组件：
 * - 结合 IntersectionObserver（上下 280px 预加载缓冲区）按视口懒加载，避免未滚到的图片抢占后台队列；
 * - 直接使用 `archive-media://` 或 `/api/binary/*` 原生 PNG 流，交由浏览器并发解码与强缓存；
 * - 仅在关闭自动加载或发生网络异常时展示手动「加载预览 / 重试」兜底入口。
 */
import { useEffect, useRef, useState } from 'react';
import { CloudDownload, ImageOff, Play, RotateCw } from 'lucide-react';
import { cn } from '@/lib/utils';

export function MediaImage({
  src,
  alt,
  className,
  imgClassName,
  isVideoCover = false,
  canLoadRemote = false,
  eager = false,
  onRequestRemote,
  onStatusChange,
  onClick,
}: {
  src: string;
  alt: string;
  className?: string;
  imgClassName?: string;
  isVideoCover?: boolean;
  canLoadRemote?: boolean;
  eager?: boolean;
  onRequestRemote?: () => void;
  onStatusChange?: (status: 'loading' | 'loaded' | 'error') => void;
  onClick?: () => void;
}) {
  const containerRef = useRef<HTMLDivElement>(null);
  const imgRef = useRef<HTMLImageElement>(null);
  const [inView, setInView] = useState(eager);
  const [status, setStatus] = useState<'loading' | 'loaded' | 'error'>(src ? 'loading' : 'error');
  const [retryKey, setRetryKey] = useState(0);

  // 视口进入检测：靠近屏幕上下 280px 内即自动触发加载，已进入后保持挂载不再卸载
  useEffect(() => {
    if (eager || inView) return;
    const node = containerRef.current;
    if (!node || typeof IntersectionObserver === 'undefined') {
      setInView(true);
      return;
    }
    const observer = new IntersectionObserver(
      entries => {
        if (entries.some(entry => entry.isIntersecting)) {
          setInView(true);
          observer.disconnect();
        }
      },
      { rootMargin: '280px 0px' },
    );
    observer.observe(node);
    return () => observer.disconnect();
  }, [eager, inView]);

  useEffect(() => {
    if (!src) {
      setStatus('error');
      onStatusChange?.('error');
      return;
    }
    if (!inView) {
      setStatus('loading');
      return;
    }
    // 若图片已命中浏览器内存缓存并同步就绪，避免重置回 loading 造成骨架闪烁或卡死
    const imgEl = imgRef.current;
    if (imgEl && imgEl.complete && imgEl.naturalWidth > 0) {
      setStatus('loaded');
      onStatusChange?.('loaded');
      return;
    }
    setStatus('loading');
    onStatusChange?.('loading');
  }, [src, retryKey, inView]);

  const effectiveSrc =
    inView && src ? (retryKey > 0 ? `${src}${src.includes('?') ? '&' : '?'}retry=1&_r=${retryKey}` : src) : '';

  return (
    <div
      ref={containerRef}
      className={cn(
        'group relative overflow-hidden bg-[var(--bg-subtle)] select-none',
        onClick && status === 'loaded' && 'cursor-zoom-in',
        className,
      )}
      onClick={() => {
        if (status === 'loaded' && onClick) onClick();
      }}
    >
      {status === 'loading' && (
        <div className="media-shimmer absolute inset-0" aria-hidden="true" />
      )}

      {effectiveSrc && status !== 'error' && (
        <img
          ref={imgRef}
          src={effectiveSrc}
          alt={alt}
          decoding="async"
          onLoad={() => {
            setStatus('loaded');
            onStatusChange?.('loaded');
          }}
          onError={() => {
            setStatus('error');
            onStatusChange?.('error');
          }}
          className={cn(
            'h-full w-full object-cover transition-[opacity,transform] duration-300 ease-out',
            status === 'loaded' ? 'opacity-100' : 'opacity-0',
            onClick && 'group-hover:scale-[1.025]',
            imgClassName,
          )}
        />
      )}

      {status === 'loaded' && isVideoCover && (
        <div className="pointer-events-none absolute inset-0 flex items-center justify-center bg-black/15">
          <span className="flex h-10 w-10 items-center justify-center rounded-full bg-black/55 text-white backdrop-blur-md shadow-md">
            <Play className="h-4 w-4 fill-current translate-x-[1px]" />
          </span>
        </div>
      )}

      {status === 'error' && (
        <div className="flex h-full w-full flex-col items-center justify-center gap-2 p-3 text-center text-[var(--text-tertiary)]">
          <ImageOff className="h-5 w-5 opacity-70" />
          <span className="text-[11px] leading-tight">
            {isVideoCover ? '视频封面未缓存' : '缩略图加载失败'}
          </span>
          <div className="flex items-center gap-1.5">
            {canLoadRemote && onRequestRemote ? (
              <button
                type="button"
                onClick={event => {
                  event.stopPropagation();
                  onRequestRemote();
                }}
                className="inline-flex items-center gap-1 rounded-full bg-[var(--bg-elevated)] px-2.5 py-1 text-[11px] font-medium text-[var(--text-primary)] shadow-[var(--shadow-soft)] hover:bg-[var(--bg-hover)] transition-colors cursor-pointer"
              >
                <CloudDownload className="h-3 w-3" />
                <span>加载预览</span>
              </button>
            ) : (
              <button
                type="button"
                onClick={event => {
                  event.stopPropagation();
                  setRetryKey(n => n + 1);
                }}
                className="inline-flex items-center gap-1 rounded-full bg-[var(--bg-elevated)] px-2.5 py-1 text-[11px] font-medium text-[var(--text-secondary)] shadow-[var(--shadow-soft)] hover:text-[var(--text-primary)] transition-colors cursor-pointer"
              >
                <RotateCw className="h-3 w-3" />
                <span>重试</span>
              </button>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
