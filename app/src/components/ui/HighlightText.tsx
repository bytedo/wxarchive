/**
 * 安全纯文本搜索词高亮组件：
 * - 不使用 dangerouslySetInnerHTML，完全杜绝 XSS；
 * - 大小写不敏感匹配，采用 Apple Notes 温润淡琥珀高光胶囊。
 */
import { Fragment } from 'react';

export function HighlightText({
  text,
  query,
}: {
  text: string;
  query?: string;
}) {
  const needle = (query || '').trim();
  if (!needle || !text) return <>{text}</>;

  const lowerText = text.toLowerCase();
  const lowerNeedle = needle.toLowerCase();
  const parts: { value: string; match: boolean }[] = [];

  let cursor = 0;
  let index = lowerText.indexOf(lowerNeedle, cursor);
  while (index !== -1) {
    if (index > cursor) {
      parts.push({ value: text.slice(cursor, index), match: false });
    }
    parts.push({ value: text.slice(index, index + needle.length), match: true });
    cursor = index + needle.length;
    index = lowerText.indexOf(lowerNeedle, cursor);
  }
  if (cursor < text.length) {
    parts.push({ value: text.slice(cursor), match: false });
  }

  return (
    <>
      {parts.map((part, i) =>
        part.match ? (
          <mark
            key={i}
            className="rounded-[4px] bg-[#ffd60a]/40 dark:bg-[#ffd60a]/28 px-0.5 text-inherit"
          >
            {part.value}
          </mark>
        ) : (
          <Fragment key={i}>{part.value}</Fragment>
        ),
      )}
    </>
  );
}
