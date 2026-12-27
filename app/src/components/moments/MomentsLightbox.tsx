/**
 * Apple Photos 风格全屏沉浸式原图灯箱：
 * - 点开瞬间优先使用已缓存缩略图 0ms 呈现，后台静默拉取高清原图并无缝切换；
 * - 支持键盘左右切换、Esc 关闭、滚轮与双击最高 400% 缩放、放大拖拽、原动态回跳与底部轻缩略条。
 */
import { useEffect, useRef, useState } from 'react';
import { AnimatePresence, motion } from 'motion/react';
import { ChevronLeft, ChevronRight, Loader2, LocateFixed, RotateCcw, X, ZoomIn, ZoomOut } from 'lucide-react';
import { useArchiveStore } from '@/store/useArchiveStore';

export function MomentsLightbox({
  onLocatePost,
}: {
  onLocatePost?: (postId: string) => void;
}) {
  const lightbox = useArchiveStore(s => s.lightbox);
  const setLightboxIndex = useArchiveStore(s => s.setLightboxIndex);
  const closeLightbox = useArchiveStore(s => s.closeLightbox);
  const [scale, setScale] = useState(1);
  const [fullReadyUrl, setFullReadyUrl] = useState<string | null>(null);
  const [loadingFull, setLoadingFull] = useState(false);
  const overlayRef = useRef<HTMLDivElement>(null);

  const items = lightbox?.items || [];
  const index = lightbox?.index ?? 0;
  const current = items[index];

  useEffect(() => {
    setScale(1);
  }, [index, lightbox]);

  // 渐进加载原图：若存在独立缩略图地址，先零延迟展示缩略图，同时预加载原图就绪后瞬时替换
  useEffect(() => {
    if (!lightbox || !current) {
      setFullReadyUrl(null);
      setLoadingFull(false);
      return;
    }
    const targetUrl = current.url;
    if (!current.thumbUrl || current.thumbUrl === targetUrl) {
      setFullReadyUrl(targetUrl);
      setLoadingFull(false);
      return;
    }
    let cancelled = false;
    setLoadingFull(true);
    const probe = new Image();
    probe.decoding = 'async';
    probe.onload = () => {
      if (!cancelled) {
        setFullReadyUrl(targetUrl);
        setLoadingFull(false);
      }
    };
    probe.onerror = () => {
      if (!cancelled) {
        // 原图不可用时保留缩略图，不中断浏览
        setLoadingFull(false);
      }
    };
    probe.src = targetUrl;
    if (probe.complete && probe.naturalWidth > 0) {
      setFullReadyUrl(targetUrl);
      setLoadingFull(false);
    }
    return () => {
      cancelled = true;
    };
  }, [lightbox, current?.url, current?.thumbUrl]);

  useEffect(() => {
    if (!lightbox) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') closeLightbox();
      else if (event.key === 'ArrowLeft' && index > 0) setLightboxIndex(index - 1);
      else if (event.key === 'ArrowRight' && index < items.length - 1) setLightboxIndex(index + 1);
      else if (event.key === '+' || event.key === '=') setScale(s => Math.min(4, +(s + 0.25).toFixed(2)));
      else if (event.key === '-') setScale(s => Math.max(0.5, +(s - 0.25).toFixed(2)));
      else if (event.key === '0') setScale(1);
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [lightbox, index, items.length, closeLightbox, setLightboxIndex]);

  // 使用原生非 passive 滚轮监听，避免 Chromium 控制台 passive event listener 警告
  useEffect(() => {
    const el = overlayRef.current;
    if (!lightbox || !el) return;
    const onWheel = (event: WheelEvent) => {
      event.preventDefault();
      setScale(s => {
        const delta = event.deltaY < 0 ? 0.18 : -0.18;
        return Math.min(4, Math.max(0.6, +(s + delta).toFixed(2)));
      });
    };
    el.addEventListener('wheel', onWheel, { passive: false });
    return () => el.removeEventListener('wheel', onWheel);
  }, [lightbox]);

  const activeSrc = current
    ? (fullReadyUrl === current.url ? current.url : (current.thumbUrl || current.url))
    : '';

  return (
    <AnimatePresence>
      {lightbox && current && (
        <motion.div
          ref={overlayRef}
          key="archive-lightbox"
          initial={{ opacity: 0 }}
          animate={{ opacity: 1 }}
          exit={{ opacity: 0 }}
          transition={{ duration: 0.2 }}
          onClick={closeLightbox}
          className="fixed inset-0 z-[60] flex flex-col bg-black/88 backdrop-blur-2xl select-none"
        >
          {/* 顶部悬浮毛玻璃工具栏 */}
          <div
            onClick={e => e.stopPropagation()}
            className="flex items-center justify-between px-6 py-4 text-white/90"
          >
            <div className="min-w-0">
              <div className="flex items-center gap-2">
                <span className="truncate text-[14px] font-medium">{current.title}</span>
                {loadingFull && (
                  <span className="inline-flex shrink-0 items-center gap-1 rounded-full bg-white/12 px-2 py-0.5 text-[11px] text-white/80">
                    <Loader2 className="h-3 w-3 animate-spin" />
                    <span>加载原图</span>
                  </span>
                )}
              </div>
              {current.subtitle && (
                <div className="truncate text-[12px] text-white/55">{current.subtitle}</div>
              )}
            </div>
            <div className="flex items-center gap-1.5 rounded-full bg-white/10 px-2 py-1 backdrop-blur-md">
              {current.postId && onLocatePost && (
                <>
                  <button
                    type="button"
                    onClick={() => {
                      const target = current.postId!;
                      closeLightbox();
                      onLocatePost(target);
                    }}
                    className="inline-flex items-center gap-1 rounded-full px-2.5 py-1 text-xs font-medium text-white/90 hover:bg-white/15 transition-colors cursor-pointer"
                  >
                    <LocateFixed className="h-3.5 w-3.5" />
                    <span>查看原动态</span>
                  </button>
                  <div className="mx-0.5 h-4 w-[1px] bg-white/15" />
                </>
              )}
              <button
                type="button"
                aria-label="缩小"
                onClick={() => setScale(s => Math.max(0.5, +(s - 0.25).toFixed(2)))}
                className="rounded-full p-1.5 hover:bg-white/15 transition-colors cursor-pointer"
              >
                <ZoomOut className="h-4 w-4" />
              </button>
              <span className="min-w-[44px] text-center text-xs tabular-nums text-white/80">
                {Math.round(scale * 100)}%
              </span>
              <button
                type="button"
                aria-label="放大"
                onClick={() => setScale(s => Math.min(4, +(s + 0.25).toFixed(2)))}
                className="rounded-full p-1.5 hover:bg-white/15 transition-colors cursor-pointer"
              >
                <ZoomIn className="h-4 w-4" />
              </button>
              {scale !== 1 && (
                <button
                  type="button"
                  aria-label="重置缩放"
                  onClick={() => setScale(1)}
                  className="rounded-full p-1.5 hover:bg-white/15 transition-colors cursor-pointer"
                >
                  <RotateCcw className="h-3.5 w-3.5" />
                </button>
              )}
              <div className="mx-1 h-4 w-[1px] bg-white/15" />
              <button
                type="button"
                aria-label="关闭大图"
                onClick={closeLightbox}
                className="rounded-full p-1.5 hover:bg-white/15 transition-colors cursor-pointer"
              >
                <X className="h-4 w-4" />
              </button>
            </div>
          </div>

          {/* 中央大图区 */}
          <div className="relative flex flex-1 items-center justify-center overflow-hidden px-16 pb-6">
            {index > 0 && (
              <button
                type="button"
                aria-label="上一张"
                onClick={e => {
                  e.stopPropagation();
                  setLightboxIndex(index - 1);
                }}
                className="absolute left-5 z-10 flex h-11 w-11 items-center justify-center rounded-full bg-white/12 text-white backdrop-blur-md hover:bg-white/22 transition-colors cursor-pointer"
              >
                <ChevronLeft className="h-5 w-5" />
              </button>
            )}

            <motion.img
              key={current.url}
              src={activeSrc}
              alt={current.title}
              drag={scale > 1}
              dragMomentum={false}
              initial={{ opacity: 0, scale: 0.94, x: 0, y: 0 }}
              animate={scale <= 1 ? { opacity: 1, scale, x: 0, y: 0 } : { opacity: 1, scale }}
              exit={{ opacity: 0, scale: 0.96 }}
              transition={{ type: 'spring', stiffness: 360, damping: 32 }}
              onClick={e => e.stopPropagation()}
              onDoubleClick={e => {
                e.stopPropagation();
                setScale(s => (s > 1.05 ? 1 : 2.2));
              }}
              className="max-h-[78vh] max-w-[82vw] rounded-xl object-contain shadow-2xl cursor-grab active:cursor-grabbing"
            />

            {index < items.length - 1 && (
              <button
                type="button"
                aria-label="下一张"
                onClick={e => {
                  e.stopPropagation();
                  setLightboxIndex(index + 1);
                }}
                className="absolute right-5 z-10 flex h-11 w-11 items-center justify-center rounded-full bg-white/12 text-white backdrop-blur-md hover:bg-white/22 transition-colors cursor-pointer"
              >
                <ChevronRight className="h-5 w-5" />
              </button>
            )}
          </div>

          {/* 底部多图快速缩略栏（始终复用轻量缩略图，不提前并发拉取多张原图） */}
          {items.length > 1 && (
            <div
              onClick={e => e.stopPropagation()}
              className="flex items-center justify-center gap-2 pb-5"
            >
              <div className="flex items-center gap-1.5 rounded-2xl bg-white/10 p-1.5 backdrop-blur-md">
                {items.map((item, i) => (
                  <button
                    key={`${item.url}-${i}`}
                    type="button"
                    onClick={() => setLightboxIndex(i)}
                    className={`h-11 w-11 overflow-hidden rounded-lg transition-all cursor-pointer ${
                      i === index ? 'ring-2 ring-white scale-105 opacity-100' : 'opacity-55 hover:opacity-85'
                    }`}
                  >
                    <img src={item.thumbUrl || item.url} alt="" className="h-full w-full object-cover" />
                  </button>
                ))}
              </div>
              <span className="ml-2 text-xs tabular-nums text-white/65">
                {index + 1} / {items.length}
              </span>
            </div>
          )}
        </motion.div>
      )}
    </AnimatePresence>
  );
}
