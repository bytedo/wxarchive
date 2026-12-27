/**
 * Motion Primitives 风格：弹簧垂直滚动数字（用于动态数、消息数、任务进度计数）。
 */
import { useEffect, useId } from 'react';
import { motion, useSpring, useTransform, type MotionValue } from 'motion/react';
import { cn } from '@/lib/utils';

const SPRING_CONFIG = {
  stiffness: 320,
  damping: 30,
  mass: 0.4,
};

function Digit({ value, place }: { value: number; place: number }) {
  const digit = Math.floor(value / place) % 10;
  const animated = useSpring(digit, SPRING_CONFIG);

  useEffect(() => {
    animated.set(digit);
  }, [animated, digit]);

  return (
    <span className="relative inline-block w-[1ch] overflow-hidden tabular-nums leading-none h-[1.15em]">
      <span className="invisible">0</span>
      {Array.from({ length: 10 }, (_, idx) => (
        <DigitNumber key={idx} mv={animated} number={idx} />
      ))}
    </span>
  );
}

function DigitNumber({ mv, number }: { mv: MotionValue<number>; number: number }) {
  const id = useId();
  const y = useTransform(mv, latest => {
    const placeValue = latest % 10;
    let offset = (10 + number - placeValue) % 10;
    if (offset > 5) offset -= 10;
    return `${offset * 100}%`;
  });

  return (
    <motion.span
      style={{ y }}
      key={id}
      className="absolute inset-0 flex items-center justify-center"
    >
      {number}
    </motion.span>
  );
}

export function SlidingNumber({
  value,
  className,
}: {
  value: number;
  className?: string;
}) {
  const safe = Math.max(0, Math.floor(Number.isFinite(value) ? value : 0));
  const digits = safe.toString().length;
  const places = Array.from({ length: digits }, (_, i) => 10 ** (digits - i - 1));

  return (
    <span className={cn('inline-flex items-center tabular-nums', className)}>
      {places.map(place => (
        <Digit key={place} value={safe} place={place} />
      ))}
    </span>
  );
}
