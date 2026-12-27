/**
 * 原生二进制头像与低饱和中性单字印章占位组件：
 * - 有本地缓存头像时直接走原生二进制流；
 * - 无头像时采用 5 组极克制莫兰迪中性石色单字印章，杜绝高饱和彩虹色块与人形剪影。
 */
import { useEffect, useState } from 'react';
import { avatarInitial, cn } from '@/lib/utils';

const AVATAR_PALETTE = [
  'bg-[#E8EAEF] text-[#49505B] dark:bg-[#282B32] dark:text-[#C2C7D0]',
  'bg-[#EFECE7] text-[#5A534B] dark:bg-[#2E2B28] dark:text-[#CBC4BC]',
  'bg-[#E6ECF2] text-[#445566] dark:bg-[#252C34] dark:text-[#BDCAD8]',
  'bg-[#ECECED] text-[#505358] dark:bg-[#2A2B2E] dark:text-[#C4C6CC]',
  'bg-[#EFEBF0] text-[#564D5A] dark:bg-[#2D2930] dark:text-[#C9C1CE]',
];

function toneFor(seed: string): string {
  let hash = 0;
  for (let i = 0; i < seed.length; i += 1) {
    hash = (hash * 31 + seed.charCodeAt(i)) | 0;
  }
  return AVATAR_PALETTE[Math.abs(hash) % AVATAR_PALETTE.length];
}

export function ArchiveAvatar({
  src,
  title,
  size = 'md',
  shape = 'rounded',
  className,
}: {
  src?: string | null;
  title: string;
  size?: 'xs' | 'sm' | 'md' | 'lg';
  shape?: 'rounded' | 'circle';
  className?: string;
}) {
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    setFailed(false);
  }, [src]);

  const sizeClass = {
    xs: 'h-6 w-6 text-[11px]',
    sm: 'h-8 w-8 text-[12px]',
    md: 'h-10 w-10 text-[14px]',
    lg: 'h-12 w-12 text-[16px]',
  }[size];

  const radiusClass = shape === 'circle' ? 'rounded-full' : 'rounded-[9px]';

  return (
    <div
      className={cn(
        'relative shrink-0 overflow-hidden flex items-center justify-center font-medium select-none border border-[var(--border-hairline)]',
        sizeClass,
        radiusClass,
        (!src || failed) && toneFor(title || 'wx'),
        className,
      )}
    >
      {src && !failed ? (
        <img
          src={src}
          alt={title}
          loading="lazy"
          decoding="async"
          onError={() => setFailed(true)}
          className="h-full w-full object-cover"
        />
      ) : (
        <span aria-hidden="true">{avatarInitial(title)}</span>
      )}
    </div>
  );
}
