import { clsx, type ClassValue } from 'clsx';
import { twMerge } from 'tailwind-merge';

/** 合并 Tailwind 类名并智能解决冲突。 */
export function cn(...inputs: ClassValue[]) {
  return twMerge(clsx(inputs));
}

/** 将 Unix 秒级时间戳格式化为易读中文时间（UTC+08）。 */
export function formatDateTime(timestamp: number | null | undefined): string {
  if (!timestamp || timestamp <= 0) return '时间未知';
  const date = new Date(timestamp * 1000);
  if (Number.isNaN(date.getTime())) return '时间未知';
  return new Intl.DateTimeFormat('zh-CN', {
    timeZone: 'Asia/Shanghai',
    year: 'numeric',
    month: 'numeric',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  }).format(date);
}

/** 列表卡片使用的紧凑相对/日期标签。 */
export function formatShortDate(timestamp: number | null | undefined): string {
  if (!timestamp || timestamp <= 0) return '';
  const date = new Date(timestamp * 1000);
  if (Number.isNaN(date.getTime())) return '';
  const now = new Date();
  const sameYear = date.getFullYear() === now.getFullYear();
  return new Intl.DateTimeFormat('zh-CN', {
    timeZone: 'Asia/Shanghai',
    ...(sameYear ? {} : { year: '2-digit' }),
    month: 'numeric',
    day: 'numeric',
  }).format(date);
}

/** 消息时间线按日分组标签。 */
export function formatDayHeading(timestamp: number | null | undefined): string {
  if (!timestamp || timestamp <= 0) return '时间未知';
  const date = new Date(timestamp * 1000);
  if (Number.isNaN(date.getTime())) return '时间未知';
  return new Intl.DateTimeFormat('zh-CN', {
    timeZone: 'Asia/Shanghai',
    year: 'numeric',
    month: 'long',
    day: 'numeric',
    weekday: 'short',
  }).format(date);
}

/** 仅输出时:分。 */
export function formatClock(timestamp: number | null | undefined): string {
  if (!timestamp || timestamp <= 0) return '';
  const date = new Date(timestamp * 1000);
  if (Number.isNaN(date.getTime())) return '';
  return new Intl.DateTimeFormat('zh-CN', {
    timeZone: 'Asia/Shanghai',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  }).format(date);
}

/** 按 UTC+08 输出 YYYY-MM-DD 日期字符串（与后端日历分区保持一致）。 */
export function formatIsoDate(timestamp: number | null | undefined): string {
  if (!timestamp || timestamp <= 0) return '';
  const date = new Date(timestamp * 1000);
  if (Number.isNaN(date.getTime())) return '';
  const parts = new Intl.DateTimeFormat('en-CA', {
    timeZone: 'Asia/Shanghai',
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
  }).formatToParts(date);
  const year = parts.find(p => p.type === 'year')?.value;
  const month = parts.find(p => p.type === 'month')?.value;
  const day = parts.find(p => p.type === 'day')?.value;
  return year && month && day ? `${year}-${month}-${day}` : '';
}

/** 提取头像降级单字。 */
export function avatarInitial(title: string | undefined): string {
  const clean = (title || '').replace(/^演示\s*·\s*/, '').trim();
  return clean.slice(0, 1) || '微';
}
