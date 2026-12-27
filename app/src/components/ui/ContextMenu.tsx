/**
 * 苹果原生毛玻璃右键上下文菜单（自动视口防溢出 + 弹簧淡入）：
 * 取代浏览器默认的右键菜单，赋予桌面软件细腻原生手感。
 */
import { useEffect, type ReactNode } from 'react';
import { AnimatePresence, motion } from 'motion/react';
import { cn } from '@/lib/utils';

export interface ContextMenuItem {
  id: string;
  label: string;
  icon?: ReactNode;
  danger?: boolean;
  dividerBefore?: boolean;
  onSelect: () => void;
}

export interface ContextMenuState {
  x: number;
  y: number;
  items: ContextMenuItem[];
}

export function ContextMenu({
  menu,
  onClose,
}: {
  menu: ContextMenuState | null;
  onClose: () => void;
}) {
  useEffect(() => {
    if (!menu) return;
    const close = () => onClose();
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    window.addEventListener('click', close);
    window.addEventListener('contextmenu', close);
    window.addEventListener('scroll', close, true);
    window.addEventListener('keydown', onKey);
    return () => {
      window.removeEventListener('click', close);
      window.removeEventListener('contextmenu', close);
      window.removeEventListener('scroll', close, true);
      window.removeEventListener('keydown', onKey);
    };
  }, [menu, onClose]);

  const menuWidth = 188;
  const menuHeight = (menu?.items.length || 0) * 34 + 16;
  const left = menu ? Math.min(menu.x, Math.max(8, window.innerWidth - menuWidth - 8)) : 0;
  const top = menu ? Math.min(menu.y, Math.max(8, window.innerHeight - menuHeight - 8)) : 0;

  return (
    <AnimatePresence>
      {menu && (
        <motion.div
          key={`${menu.x}-${menu.y}`}
          role="menu"
          initial={{ opacity: 0, scale: 0.95 }}
          animate={{ opacity: 1, scale: 1 }}
          exit={{ opacity: 0, scale: 0.96 }}
          transition={{ duration: 0.12, ease: [0.22, 1, 0.36, 1] }}
          style={{ left, top, width: menuWidth }}
          onClick={e => e.stopPropagation()}
          className="apple-glass fixed z-[80] rounded-xl border border-[var(--border-subtle)] p-1.5 shadow-[var(--shadow-float)] select-none"
        >
          {menu.items.map(item => (
            <div key={item.id}>
              {item.dividerBefore && <div className="my-1 h-[0.5px] bg-[var(--border-hairline)]" />}
              <button
                type="button"
                role="menuitem"
                onClick={() => {
                  onClose();
                  item.onSelect();
                }}
                className={cn(
                  'flex w-full items-center gap-2.5 rounded-lg px-2.5 py-1.5 text-left text-[13px] transition-colors cursor-pointer',
                  item.danger
                    ? 'text-[#ff3b30] hover:bg-[#ff3b30]/12'
                    : 'text-[var(--text-primary)] hover:bg-[var(--accent)] hover:text-white',
                )}
              >
                {item.icon && <span className="shrink-0 opacity-80">{item.icon}</span>}
                <span className="truncate">{item.label}</span>
              </button>
            </div>
          ))}
        </motion.div>
      )}
    </AnimatePresence>
  );
}
