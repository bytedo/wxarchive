/**
 * Motion Primitives 风格：共享 layoutId 苹果分段胶囊切换器（Apple Segmented Control）。
 */
import type { ReactNode } from 'react';
import { motion } from 'motion/react';
import { cn } from '@/lib/utils';

export interface PillOption<T extends string> {
  value: T;
  label: string;
  icon?: ReactNode;
}

export function AnimatedPillTabs<T extends string>({
  layoutId,
  value,
  options,
  onChange,
  className,
  size = 'sm',
}: {
  layoutId: string;
  value: T;
  options: PillOption<T>[];
  onChange: (next: T) => void;
  className?: string;
  size?: 'xs' | 'sm';
}) {
  return (
    <div
      role="tablist"
      className={cn(
        'inline-flex items-center rounded-lg bg-[var(--bg-subtle)] p-[3px] border border-[var(--border-hairline)]',
        className,
      )}
    >
      {options.map(option => {
        const active = option.value === value;
        return (
          <button
            key={option.value}
            type="button"
            role="tab"
            aria-selected={active}
            onClick={() => onChange(option.value)}
            className={cn(
              'relative z-10 inline-flex items-center justify-center gap-1.5 rounded-[6px] font-medium transition-colors duration-150 select-none cursor-pointer',
              size === 'xs' ? 'px-2.5 py-1 text-xs' : 'px-3 py-1.5 text-[13px]',
              active ? 'text-[var(--text-primary)]' : 'text-[var(--text-secondary)] hover:text-[var(--text-primary)]',
            )}
          >
            {active && (
              <motion.span
                layoutId={layoutId}
                transition={{ type: 'spring', stiffness: 460, damping: 34 }}
                className="absolute inset-0 -z-10 rounded-[6px] bg-[var(--bg-elevated)] shadow-[var(--shadow-soft)]"
              />
            )}
            {option.icon}
            <span>{option.label}</span>
          </button>
        );
      })}
    </div>
  );
}
