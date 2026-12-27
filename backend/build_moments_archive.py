"""Build a self-contained browsing index for an existing Moments manifest.

Usage:
    python build_moments_archive.py path/to/manifest.json

This script reads local files only. It creates index.html and 朋友圈.md beside
the input manifest; it does not download, copy, or modify any media.
"""

from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
from pathlib import Path, PureWindowsPath
import re
import tempfile
from urllib.parse import quote, urlsplit

from _paths import web_asset_path
from asset_minify import minify_css, minify_js
from brand_assets import brand_logo, favicon_link
from version import APP_NAME


FAILED_STATUSES = {"failed", "missing", "unavailable", "not_saved", "skipped", "未保存", "失败"}
# 全部展示样式与交互脚本经词法级无损压缩后内联嵌入，零外链、免依赖、直接离线浏览。
TOKENS_STYLE = minify_css(web_asset_path("tokens.css").read_text(encoding="utf-8"))
MOMENTS_STYLE = minify_css(web_asset_path("moments.css").read_text(encoding="utf-8"))
SEARCH_SCRIPT = "<script>" + minify_js(web_asset_path("moments.js").read_text(encoding="utf-8")) + "</script>"
# 首帧同步主题脚本：避免系统深色模式下首帧白闪，并消除双份暗色 CSS 变量重复
THEME_BOOT_SCRIPT = (
    "<script>try{var t=localStorage.getItem('wechat-archive-moments-theme');"
    "if(t==='dark'||(!t&&matchMedia('(prefers-color-scheme: dark)').matches))"
    "document.documentElement.setAttribute('data-theme','dark');}catch(e){}</script>"
)


def string(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def esc(value: object) -> str:
    return html.escape(string(value), quote=True)


def md_inline(value: object) -> str:
    return re.sub(r"([\\`*_{}\[\]()#+.!|<>~-])", r"\\\1", string(value)).replace("\n", " ")


def md_body(value: object) -> str:
    return "\n".join(md_inline(line) for line in string(value).splitlines())


def local_media(path_value: object, archive_dir: Path) -> tuple[str, str]:
    """Return a quoted relative URL only for an existing file in the archive."""
    relative = string(path_value).replace("\\", "/").strip()
    if not relative:
        return "", "未提供本地文件路径"
    if relative.startswith("/") or PureWindowsPath(relative).drive:
        return "", "媒体路径必须相对于归档文件夹"
    try:
        remote_scheme = urlsplit(relative).scheme
    except ValueError:
        return "", "媒体路径格式不受支持"
    if remote_scheme:
        return "", "媒体尚未保存为本地文件"
    base = archive_dir.resolve()
    try:
        target = (base / relative).resolve()
    except (OSError, ValueError):
        return "", "媒体路径格式不受支持"
    if not target.is_relative_to(base):
        return "", "媒体路径超出归档文件夹"
    if not target.is_file():
        return "", "未找到本地媒体文件"
    return quote(target.relative_to(base).as_posix(), safe="/"), ""


def external_link(value: object) -> str:
    candidate = string(value).strip()
    try:
        parts = urlsplit(candidate)
    except ValueError:
        return ""
    return candidate if parts.scheme.lower() in {"http", "https"} and parts.netloc else ""


def post_date(post: dict) -> dt.datetime | None:
    """Parse dates once in Python so file browsers agree on month and order."""
    zone = dt.timezone(dt.timedelta(hours=8))
    value = string(post.get("datetime")).strip()
    try:
        parsed = dt.datetime.fromisoformat(value)
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=zone)
    except (ValueError, TypeError):
        pass
    timestamp = post.get("timestamp")
    if timestamp is None or isinstance(timestamp, bool):
        return None
    try:
        return dt.datetime.fromtimestamp(float(timestamp), zone)
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def prepare_posts(manifest: dict, archive_dir: Path) -> list[dict]:
    result = []
    for number, item in enumerate(manifest.get("posts") or [], 1):
        if not isinstance(item, dict):
            raise ValueError(f"posts[{number - 1}] 必须为对象")
        post = dict(item)
        post["number"] = number
        post["text"] = string(post.get("text"))
        post["raw"] = string(post.get("raw"))
        date = post_date(post)
        post["month"] = date.strftime("%Y-%m") if date else "undated"
        post["sort_time"] = date.timestamp() if date else ""
        post["is_private"] = string(post.get("is_private")).lower() in {"true", "1"}
        for field in ("comments", "likes"):
            entries = item.get(field) or []
            if not isinstance(entries, list) or any(not isinstance(entry, dict) for entry in entries):
                raise ValueError(f"第 {number} 条动态的 {field} 必须为对象列表")
            post[field] = entries
        post["media"] = []
        for media_number, entry in enumerate(item.get("media") or [], 1):
            if not isinstance(entry, dict):
                raise ValueError(f"第 {number} 条动态的 media[{media_number - 1}] 必须为对象")
            media = dict(entry)
            href, problem = local_media(media.get("path"), archive_dir)
            status = string(media.get("status")).strip()
            if status.lower() in FAILED_STATUSES:
                href = ""
                problem = problem or "此媒体被标记为未保存"
            media["href"] = href
            media["problem"] = problem
            media["label"] = "视频" if media.get("type") == "video" else "图片"
            media["number"] = media_number
            post["media"].append(media)
        result.append(post)
    return result


def media_explanation(media: dict) -> str:
    parts = [string(media.get("note")), string(media.get("problem"))]
    return "；".join(dict.fromkeys(part for part in parts if part))


def comment_speaker(comment: dict) -> str:
    nickname = string(comment.get("nickname")) or "未记录昵称"
    recipient = string(comment.get("to_nickname"))
    return f"{nickname} 回复 {recipient}" if recipient else nickname


def time_attribute(value: object) -> str:
    """Machine-readable datetime attribute when the stored text is a full timestamp."""
    text = string(value).strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", text):
        return f' datetime="{esc(text.replace(" ", "T", 1))}"'
    return ""


def avatar_text(post: dict) -> str:
    """Use a local initial instead of fetching a profile image."""
    value = string(post.get("author")) or string(post.get("username")) or "友"
    value = value.strip()
    return value[:1] if value else "友"


def _avatar_tone(seed: object) -> int:
    """按昵称或标识稳定映射 5 组低饱和莫兰迪中性石色，杜绝随机跳色。"""
    text = string(seed).strip() or "友"
    total = 0
    for ch in text:
        total = (total * 31 + ord(ch)) & 0x7FFFFFFF
    return total % 5


def avatar_markup(username, label, manifest, archive_dir, profile=False):
    entries = manifest.get('avatars') or {}
    entry = entries.get(string(username)) if isinstance(entries, dict) else None
    path = entry.get('path') if isinstance(entry, dict) else ''
    href, _ = local_media(path, archive_dir)
    tone = _avatar_tone(label or username)
    content = f'<img class="avatar-image" src="{esc(href)}" alt="" loading="lazy">' if href else esc(string(label)[:1] or '友')
    cls = "profile-avatar" if profile else "avatar"
    return f'<span class="{cls}" data-tone="{tone}" aria-hidden="true">{content}</span>'


def post_author(post: dict) -> str:
    return string(post.get("author")) or string(post.get("username")) or "未记录昵称"


def folded_body(body: str) -> str:
    """Render long text with a native details disclosure and no script dependency."""
    if len(body) <= 260 and body.count("\n") < 8:
        return f'<div class="post-text">{esc(body)}</div>'
    compact = "\n".join(body.splitlines()[:5])[:220].rstrip()
    if len(body) > len(compact):
        compact += "…"
    return (
        '<div class="post-body">'
        f'<div class="post-text post-excerpt">{esc(compact)}</div>'
        '<details class="post-expand"><summary><span class="when-closed">显示全文</span>'
        '<span class="when-open">收起全文</span></summary>'
        f'<div class="post-text post-text-full">{esc(body)}</div></details></div>'
    )


def render_share_card(post: dict) -> str:
    title = string(post.get("link_title")).strip()
    raw_link = string(post.get("shared_link")).strip()
    link = external_link(raw_link)
    if not title and not raw_link:
        return ""
    label = title or "分享链接"
    if link:
        host = urlsplit(link).netloc
        target = esc(link)
        return (
            f'<a class="share-card" href="{target}" target="_blank" rel="noopener noreferrer" '
            f'referrerpolicy="no-referrer" aria-label="分享链接：{esc(label)}">'
            '<span class="share-card-icon" aria-hidden="true">↗</span>'
            f'<span class="share-card-copy"><strong>{esc(label)}</strong><small>{esc(host)}</small></span>'
            '<span class="share-card-arrow" aria-hidden="true">›</span></a>'
        )
    return (
        f'<div class="share-card share-card-static" aria-label="分享链接：{esc(label)}">'
        '<span class="share-card-icon" aria-hidden="true">↗</span>'
        f'<span class="share-card-copy"><strong>{esc(label)}</strong><small>{"链接格式不受支持" if raw_link else "未提供链接"}</small></span>'
        '</div>'
    )


def parse_warning_lines(manifest: dict) -> list[str]:
    warnings = manifest.get('parse_warnings') or []
    if not isinstance(warnings, list):
        warnings = [warnings]
    return list(dict.fromkeys(string(warning) for warning in warnings if warning))


def render_interactions_html(post: dict) -> str:
    """渲染点赞与评论互动区：点赞超过 12 人、评论超过 3 条时使用离线 details 折叠。"""
    blocks = []
    if post["likes"]:
        like_names = [string(like.get("nickname")) or "未记录昵称" for like in post["likes"]]
        if len(like_names) > 12:
            head_names = "、".join(like_names[:12])
            tail_names = "、".join(like_names[12:])
            likes_markup = (
                f'<span class="likes-names">{esc(head_names)}</span>'
                f'<details class="likes-expand"><summary>'
                f'<span class="when-closed">等 {len(like_names)} 人</span>'
                f'<span class="when-open">收起</span></summary>'
                f'<span class="likes-names likes-rest">、{esc(tail_names)}</span></details>'
            )
        else:
            likes_markup = f'<span class="likes-names">{esc("、".join(like_names))}</span>'
        blocks.append(
            f'<div class="likes"><span class="interaction-icon" aria-hidden="true">♥</span>'
            f'<strong>可见点赞（{len(post["likes"])}）</strong><div class="likes-body">{likes_markup}</div></div>'
        )
    if post["comments"]:
        comments = []
        for comment in post["comments"]:
            created = string(comment.get("create_time_str"))
            timestamp = f'<time class="comment-time"{time_attribute(created)}>{esc(created)}</time>' if created else ""
            content = string(comment.get("content")) or "（内容未记录）"
            comments.append(
                f'<li><div class="comment-speaker"><strong>{esc(comment_speaker(comment))}</strong>{timestamp}</div>'
                f'<div class="comment-text">{esc(content)}</div></li>'
            )
        extra = ""
        if len(comments) > 3:
            extra = (
                '<details class="comments-expand"><summary>'
                f'<span class="when-closed">更多评论（{len(comments) - 3}）</span>'
                '<span class="when-open">收起评论</span></summary>'
                f'<ul>{"".join(comments[3:])}</ul></details>'
            )
        blocks.append(
            f'<div class="comments"><div class="comment-heading">可见评论（{len(comments)}）</div>'
            f'<ul>{"".join(comments[:3])}</ul>{extra}</div>'
        )
    return f'<section class="interactions">{"".join(blocks)}</section>' if blocks else ""


def icon(name: str) -> str:
    """生成离线内联极简线性 SVG 图标。"""
    paths = {
        "album": '<rect x="3" y="4" width="18" height="16" rx="3"/><path d="m3 15 5-5 5 5 3-3 5 5"/><circle cx="16" cy="8" r="1"/>',
        "search": '<circle cx="10.5" cy="10.5" r="6.5"/><path d="m16 16 4 4"/>',
        "close": '<path d="m6 6 12 12M6 18 18 6"/>',
        "arrow": '<path d="m9 5 7 7-7 7"/>',
        "left": '<path d="m15 5-7 7 7 7"/>',
        "list": '<path d="M8 6h12M8 12h12M8 18h12M4 6h.01M4 12h.01M4 18h.01"/>',
        "grid": '<rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="3" width="7" height="7" rx="1.5"/><rect x="3" y="14" width="7" height="7" rx="1.5"/><rect x="14" y="14" width="7" height="7" rx="1.5"/>',
        "sun": '<circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/>',
        "moon": '<path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/>',
        "print": '<path d="M6 9V3h12v6"/><path d="M6 18H4a2 2 0 0 1-2-2v-5a2 2 0 0 1 2-2h16a2 2 0 0 1 2 2v5a2 2 0 0 1-2 2h-2"/><rect x="6" y="14" width="12" height="7" rx="1"/>',
        "up": '<path d="m18 15-6-6-6 6"/>',
        "locate": '<circle cx="12" cy="12" r="3"/><path d="M12 2v3M12 19v3M2 12h3M19 12h3"/>',
        "download": '<path d="M12 3v12"/><path d="m7 10 5 5 5-5"/><path d="M5 20h14"/>',
    }
    return '<svg viewBox="0 0 24 24" aria-hidden="true">' + paths[name] + '</svg>'


def render_html(manifest: dict, archive_dir: Path) -> str:
    posts = prepare_posts(manifest, archive_dir)
    saved = [media for post in posts for media in post["media"] if media["href"]]
    missing_count = sum(not media["href"] for post in posts for media in post["media"])
    title = string(manifest.get("title")) or "朋友圈离线归档"
    cards = []
    for post in posts:
        media_blocks = []
        for media in post["media"]:
            label = f'{media["label"]} {media["number"]}'
            href = esc(media["href"])
            description = media_explanation(media)
            if href and media.get("type") == "video":
                content = f'<video class="media-content" controls preload="metadata" playsinline src="{href}"></video>'
            elif href:
                content = f'<a class="media-link" href="{href}" target="_blank" rel="noopener noreferrer" referrerpolicy="no-referrer"><img class="media-content" src="{href}" alt="{esc(label)}" loading="lazy"></a>'
            else:
                content = f'<div class="missing media-content" title="{esc(description)}">{esc(label)}未能保存<br>{esc(description)}</div>'
            caption = f'{esc(label)} · {esc(description)}' if description else esc(label)
            if href:
                caption += f' · <a href="{href}" download>保存文件</a>'
            media_blocks.append(f'<figure class="media-item">{content}<figcaption>{caption}</figcaption></figure>')
        body = post["text"] or post["raw"] or "（此条没有可见文字）"
        raw = ""
        if post["raw"] and post["raw"] != body:
            raw = f'<details><summary>查看原始记录</summary><pre>{esc(post["raw"])}</pre></details>'
        shared = render_share_card(post)
        metadata = post_author(post)
        private_tag = '<span class="private-tag">仅自己可见</span>' if post["is_private"] else ""
        media_count = len(media_blocks)
        grid_class = f' media-count-{min(media_count, 9)}' if media_count else ""
        media_grid = f'<div class="media-grid{grid_class}" data-count="{media_count}">{"".join(media_blocks)}</div>' if media_blocks else ""
        interactions = render_interactions_html(post)
        post_warnings = parse_warning_lines(post)
        warning_html = f'<p class="missing">记录处理提醒：{esc("；".join(post_warnings))}</p>' if post_warnings else ''
        anchor = f'#post-{post["number"]}'
        identity = (
            f'<div class="identity">{avatar_markup(post.get("username"), avatar_text(post), manifest, archive_dir)}'
            f'<div class="identity-copy"><strong class="post-author">{esc(metadata)}</strong>'
            f'<time class="post-time"{time_attribute(post.get("datetime"))}>{esc(post.get("datetime")) or "日期未记录"}</time></div></div>'
        )
        actions = (
            f'<div class="post-actions"><a class="number" href="{anchor}">#{post["number"]}</a>'
            f'<button class="post-more" type="button" data-anchor="{esc(anchor)}" aria-label="复制动态链接" title="复制本条动态链接">···</button></div>'
        )
        cards.append(
            f'<article id="post-{post["number"]}" class="post-card" data-month="{esc(post["month"])}" data-timestamp="{esc(post["sort_time"])}" data-image="{str(any(media.get("type") != "video" for media in post["media"])).lower()}" data-video="{str(any(media.get("type") == "video" for media in post["media"])).lower()}"><header class="post-head">{identity}{actions}</header>'
            f'<div class="post-metadata">{private_tag}</div>{folded_body(body)}{warning_html}{shared}{media_grid}{interactions}{raw}</article>'
        )
    note = string(manifest.get("completeness_note")) or "归档范围及完整性以 manifest.json 中记录的内容为准。"
    if manifest.get('avatar_note'):
        note += '\n\n' + string(manifest['avatar_note'])
    record_warnings = [warning for warning in parse_warning_lines(manifest) if warning not in note]
    if record_warnings:
        note += '\n\n记录处理提醒：\n' + '\n'.join(record_warnings)
    source = string(manifest.get("source"))
    captured = string(manifest.get("captured_at")) or "未记录"
    image_count = sum(media.get("type") != "video" for media in saved)
    video_count = sum(media.get("type") == "video" for media in saved)
    extra_href, _ = local_media(manifest.get("extra_archive_path"), archive_dir)
    extra_footer = f'<a href="{esc(extra_href)}">补充缓存记录{icon("arrow")}</a>' if extra_href else ""
    months = sorted({post["month"] for post in posts if post["month"] != "undated"}, reverse=True)
    month_options = '<option value="">全部月份</option>' + ''.join(
        f'<option value="{month}">{int(month[:4])}年{int(month[5:])}月</option>' for month in months
    )
    if any(post["month"] == "undated" for post in posts):
        month_options += '<option value="undated">日期未记录</option>'
    month_counts = {}
    for post in posts:
        month_counts[post["month"]] = month_counts.get(post["month"], 0) + 1
    timeline_items = [
        f'<li><button type="button" data-month="{esc(month)}"><span>{int(month[:4])}年{int(month[5:])}月</span>'
        f'<span class="timeline-count">{month_counts[month]}</span></button></li>'
        for month in months
    ]
    if months and month_counts.get("undated"):
        timeline_items.append(
            f'<li><button type="button" data-month="undated"><span>日期未记录</span>'
            f'<span class="timeline-count">{month_counts["undated"]}</span></button></li>'
        )
    timeline = (
        '<nav id="archive-timeline" class="timeline" aria-label="按月份跳转的时间轴"><div class="timeline-heading">时间轴</div>'
        f'<ul>{"".join(timeline_items)}</ul></nav>' if timeline_items else ''
    )
    disabled = '' if posts else ' disabled'
    return f'''<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="light dark"><title>{esc(title)}</title>
{favicon_link()}{THEME_BOOT_SCRIPT}
<style>{TOKENS_STYLE}{MOMENTS_STYLE}</style></head><body>
<header class="appbar"><div class="appbar-inner">
  <div class="wordmark">{brand_logo(size=24)}<span>{esc(APP_NAME)}</span><span class="quiet-status">朋友圈归档</span></div>
  <div class="appbar-actions">
    <button id="print-archive" class="icon-btn" type="button" title="打印或另存为 PDF" aria-label="打印或另存为 PDF">{icon("print")}<span class="btn-label">打印</span></button>
    <button id="theme-toggle" class="icon-btn" type="button" title="切换深浅外观" aria-label="切换深浅外观"><span class="theme-icon-sun">{icon("sun")}</span><span class="theme-icon-moon">{icon("moon")}</span></button>
  </div>
</div></header>
<div class="layout"><aside class="archive-header"><div class="profile-header">
<div class="profile-identity">{avatar_markup(manifest.get('profile_username') or (posts[0].get('username') if posts else ''), avatar_text(posts[0]) if posts else '友', manifest, archive_dir, profile=True)}<div class="profile-copy"><h1>{esc(title)}</h1>
<p class="profile-subtitle">{esc(source) or "本机缓存"}</p></div></div><p class="profile-meta">归档于 {esc(captured[:10])}</p>
<div class="summary"><span aria-label="{len(posts)} 条动态"><strong>{len(posts)}</strong><small>动态</small></span><span aria-label="{image_count} 张已保存图片"><strong>{image_count}</strong><small>照片</small></span><span aria-label="{video_count} 个已保存视频"><strong>{video_count}</strong><small>视频</small></span><span aria-label="{missing_count} 项媒体未保存"><strong class="{ 'warning' if missing_count else '' }">{missing_count}</strong><small>未保存</small></span></div>
<details class="archive-details"><summary>归档说明</summary><div class="note">{esc(note)}</div></details>
</div>
<nav class="side-links" aria-label="归档文件"><a href="朋友圈.md"><span>文字记录</span>{icon("arrow")}</a><a href="manifest.json"><span>归档清单</span>{icon("arrow")}</a>{extra_footer}</nav></aside>
<main><div class="feed-surface"><header class="feed-toolbar">
<div class="toolbar-primary">
  <div class="feed-title"><h2>相册动态</h2><span id="order-description">按归档顺序</span></div>
  <div class="toolbar-right">
    <div class="view-switch" role="group" aria-label="浏览视图">
      <button type="button" class="view-btn" data-view="timeline" aria-pressed="true">{icon("list")}<span>时间线</span></button>
      <button type="button" class="view-btn" data-view="gallery" aria-pressed="false">{icon("grid")}<span>照片墙</span></button>
    </div>
    <div class="search-box">{icon("search")}<label class="search-label" for="archive-search">搜索动态</label><input id="archive-search" type="search" placeholder="搜索正文、评论或日期" autocomplete="off"><button id="clear-search" class="clear-search" type="button" aria-label="清除搜索" hidden>{icon("close")}</button></div>
  </div>
</div>
<div class="filter-row">
  <div class="filters" role="group" aria-label="动态类型"><button type="button" class="filter" data-kind="all" aria-pressed="true">全部</button><button type="button" class="filter" data-kind="image" aria-pressed="false">图片</button><button type="button" class="filter" data-kind="video" aria-pressed="false">视频</button></div>
  <div class="browse-row">
    <div class="browse-control"><label class="visually-hidden" for="archive-month">月份</label><select id="archive-month" aria-controls="feed-list" aria-label="按月份筛选"{disabled}>{month_options}</select></div>
    <div class="browse-control"><label class="visually-hidden" for="archive-order">排序</label><select id="archive-order" aria-controls="feed-list" aria-label="排序方式"{disabled}><option value="archive">归档顺序</option><option value="newest">最新在前</option><option value="oldest">最早在前</option></select></div>
  </div>
  <div class="filter-status"><p id="search-result" role="status" aria-live="polite">{len(posts)} 条动态</p><button id="reset-filters" type="button" class="reset-filters" title="清除筛选并恢复归档顺序" aria-label="清除筛选并恢复归档顺序" disabled>重置</button></div>
</div></header>
<p id="search-empty" class="empty"{' hidden' if posts else ''}>{'没有找到符合条件的动态，请尝试其他关键词或重置筛选。' if posts else '当前归档没有动态记录。'}</p>
<section id="feed-list" class="feed-list" aria-label="归档动态">{''.join(cards)}</section>
<section id="gallery-view" class="gallery-view" aria-label="照片墙" hidden></section>
<p id="archive-feedback" class="visually-hidden" role="status" aria-live="polite"></p></div>
<footer class="feed-footer"><span id="feed-end">已显示归档中的全部动态</span><a href="#">回到顶部</a></footer>
</main>{timeline}</div>
<button id="back-to-top" class="back-to-top" type="button" aria-label="回到顶部" hidden>{icon("up")}</button>
<dialog id="photo-viewer" class="photo-dialog" aria-label="图片预览">
  <div class="photo-top">
    <div class="photo-top-left"><span id="photo-counter" class="photo-counter" role="status" aria-live="polite"></span><button id="photo-scope" class="photo-pill" type="button" hidden>浏览全部照片</button></div>
    <div class="photo-actions"><button id="photo-locate" class="photo-pill" type="button" hidden>{icon("locate")}<span>原动态</span></button><a id="photo-download" class="photo-pill" download>{icon("download")}<span>原图</span></a><button id="photo-close" type="button" aria-label="关闭预览" autofocus>{icon("close")}</button></div>
  </div>
  <div class="photo-stage">
    <button id="photo-prev" type="button" aria-label="上一张">{icon("left")}</button>
    <div id="photo-viewport" class="photo-viewport"><img id="photo-image" alt="" hidden><p id="photo-message" class="photo-message" role="status" hidden></p></div>
    <button id="photo-next" type="button" aria-label="下一张">{icon("arrow")}</button>
  </div>
  <div class="photo-bottom">
    <span id="photo-caption" class="photo-caption"></span>
    <span id="photo-hint" class="photo-hint">双击或滚轮缩放 · ← → 切换</span>
  </div>
  <div id="photo-strip" class="photo-strip" aria-label="缩略图列表" hidden></div>
</dialog>
{SEARCH_SCRIPT}</body></html>'''


def render_markdown(manifest: dict, archive_dir: Path) -> str:
    posts = prepare_posts(manifest, archive_dir)
    title = string(manifest.get("title")) or "朋友圈离线归档"
    lines = [f"# {md_inline(title)}", "", f"采集时间：{md_inline(manifest.get('captured_at')) or '未记录'}", "", f"来源：{md_inline(manifest.get('source')) or '未记录'}", "", f"动态数量：{len(posts)}", "", "## 归档范围与完整性", "", md_body(manifest.get("completeness_note") or "归档范围及完整性以 manifest.json 中记录的内容为准。"), ""]
    if parse_warning_lines(manifest):
        lines += ["## 记录处理提醒", ""] + [f"- {md_inline(warning)}" for warning in parse_warning_lines(manifest)] + [""]
    for post in posts:
        date = string(post.get("datetime")) or "日期未记录"
        lines += [f"## {post['number']}. {md_inline(date)}", ""]
        metadata = string(post.get("author"))
        if metadata:
            lines += [md_inline(metadata), ""]
        if post["is_private"]:
            lines += ["**仅自己可见**", ""]
        lines += [md_body(post["text"] or post["raw"] or "（此条没有可见文字）"), ""]
        for warning in parse_warning_lines(post):
            lines += [f"记录处理提醒：{md_inline(warning)}", ""]
        if post.get("link_title"):
            lines += [f"分享标题：{md_body(post['link_title'])}", ""]
        shared = external_link(post.get("shared_link"))
        if shared:
            lines += [f"分享链接：<{shared.replace('>', '%3E').replace('<', '%3C')}>", ""]
        elif post.get("shared_link"):
            lines += [f"分享信息：{md_inline(post['shared_link'])}", ""]
        for media in post["media"]:
            label = f'{media["label"]} {media["number"]}'
            href = media["href"]
            if href and media.get("type") == "image":
                lines += [f"![{label}]({href})", ""]
            elif href:
                lines += [f"[{label}：打开本地文件]({href})", ""]
            else:
                lines += [f"**{label}未能保存。**", ""]
            explanation = media_explanation(media)
            if explanation:
                lines += [f"说明：{md_body(explanation)}", ""]
        if post["likes"]:
            names = "、".join(string(like.get("nickname")) or "未记录昵称" for like in post["likes"])
            lines += [f"### 可见点赞（{len(post['likes'])}）", "", md_body(names), ""]
        if post["comments"]:
            lines += [f"### 可见评论（{len(post['comments'])}）", ""]
            for comment in post["comments"]:
                created = string(comment.get("create_time_str"))
                timestamp = f"（{md_inline(created)}）" if created else ""
                content = md_body(comment.get("content") or "（内容未记录）").replace("\n", "\n  ")
                lines += [f"- **{md_inline(comment_speaker(comment))}**{timestamp}：{content}", ""]
        if post["raw"] and post["raw"] != (post["text"] or post["raw"]):
            lines += ["原始记录：", "", md_body(post["raw"]), ""]
        lines += ["---", ""]
    extra_href, _ = local_media(manifest.get("extra_archive_path"), archive_dir)
    if extra_href:
        lines += [f"[补充缓存记录]({extra_href})", ""]
    return "\n".join(lines)


def _atomic_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=path.parent,
                                         prefix='.' + path.name, suffix='.part', delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def validate_archive(archive_dir: Path) -> dict:
    """校验已导出的相册备份：清单可解析，页面引用的媒体与头像文件在磁盘上。"""
    archive_dir = Path(archive_dir)
    manifest_path = archive_dir / 'manifest.json'
    if not manifest_path.is_file():
        raise ValueError('文件夹中没有 manifest.json，不是本工具导出的相册备份')
    try:
        manifest = json.loads(manifest_path.read_text(encoding='utf-8-sig'))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise ValueError(f'manifest.json 无法解析：{error}') from None
    if not isinstance(manifest, dict) or not isinstance(manifest.get('posts', []), list):
        raise ValueError('manifest.json 结构不符合预期（posts 必须为列表）')

    media_paths, missing_media = [], []
    for post in manifest['posts']:
        if not isinstance(post, dict):
            continue
        for media in post.get('media') or []:
            if not isinstance(media, dict):
                continue
            value = string(media.get('path'))
            if value and value not in media_paths:
                media_paths.append(value)
                if _is_local_reference(value) and not local_media(value, archive_dir)[0]:
                    missing_media.append(value)

    avatars = manifest.get('avatars') if isinstance(manifest.get('avatars'), dict) else {}
    avatar_total, missing_avatars = 0, []
    for entry in avatars.values():
        value = string(entry.get('path')) if isinstance(entry, dict) else ''
        if value:
            avatar_total += 1
            if _is_local_reference(value) and not local_media(value, archive_dir)[0]:
                missing_avatars.append(value)

    return {
        'archive': str(archive_dir),
        'title': string(manifest.get('title')),
        'posts': len(manifest['posts']),
        'media_total': len(media_paths),
        'media_missing': missing_media,
        'avatar_total': avatar_total,
        'avatar_missing': missing_avatars,
        'extra_archive': (archive_dir / '其他记录' / 'manifest.json').is_file(),
    }


def _is_local_reference(value: str) -> bool:
    relative = value.replace('\\', '/').strip()
    if not relative or relative.startswith('/') or PureWindowsPath(relative).drive:
        return False
    try:
        return not urlsplit(relative).scheme
    except ValueError:
        return False


def refresh_archive(archive_dir: Path) -> dict:
    """用当前模板重新生成已导出归档的页面；清单与媒体文件保持原样。"""
    archive_dir = Path(archive_dir)
    report = validate_archive(archive_dir)
    targets = [archive_dir]
    if report['extra_archive']:
        targets.append(archive_dir / '其他记录')
    previous, written = {}, []
    try:
        for directory in targets:
            manifest = json.loads((directory / 'manifest.json').read_text(encoding='utf-8-sig'))
            for name, render in (('index.html', render_html), ('朋友圈.md', render_markdown)):
                path = directory / name
                previous[path] = path.read_bytes() if path.is_file() else None
                _atomic_text(path, render(manifest, directory))
                written.append(path)
    except Exception:
        for path in reversed(written):
            old = previous.get(path)
            if old is None:
                path.unlink(missing_ok=True)
            else:
                _atomic_text(path, old.decode('utf-8'))
        raise
    report['updated'] = [str(path) for path in written]
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="从朋友圈 manifest.json 生成离线 HTML 与 Markdown 归档索引。")
    parser.add_argument("manifest", type=Path, help="归档清单路径")
    parser.add_argument("--check", action="store_true", help="只校验归档完整性，不重新生成页面")
    args = parser.parse_args()
    manifest_path = args.manifest.resolve()
    archive_dir = manifest_path.parent
    try:
        summary = validate_archive(archive_dir)
        if args.check:
            print(json.dumps(summary, ensure_ascii=False, indent=2))
            missing = len(summary["media_missing"]) + len(summary["avatar_missing"])
            parser.exit(1 if missing else 0, f"校验发现 {missing} 项缺失文件\n" if missing else None)
        manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
        html_text = render_html(manifest, archive_dir)
        markdown_text = render_markdown(manifest, archive_dir)
        html_path = archive_dir / "index.html"
        markdown_path = archive_dir / "朋友圈.md"
        _atomic_text(html_path, html_text)
        _atomic_text(markdown_path, markdown_text)
    except (OSError, ValueError, TypeError) as error:
        parser.exit(1, f"生成失败：{error}\n")
    print(f"已生成：{html_path}")
    print(f"已生成：{markdown_path}")
    print(f"共 {summary['posts']} 条动态；{summary['media_total']} 项媒体引用，{len(summary['media_missing'])} 项文件缺失，页面内会明确标注。")


if __name__ == "__main__":
    main()
