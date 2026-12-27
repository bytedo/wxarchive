"""Shared presentation assets for exported archive pages.

Single source for the design tokens, base components, cross-domain shell,
list behaviors (search / filter chips) and value formatting behind every
export page outside the moments album. Everything is inlined into the
generated pages: archives stay fully offline, with no remote requests and no
external asset files. The moments album keeps its own moments.css system.
"""
from __future__ import annotations

import html
import time
from pathlib import Path

from _paths import web_asset_path
from asset_minify import minify_css
from brand_assets import brand_logo, favicon_link

# Navigation follows the active desktop scope, even when old products remain
# alongside a newly generated page. Existing archive files are left in place.
_DOMAIN_FOLDERS = (("chat", "聊天记录", ("聊天", "聊天记录")),)

TOKENS_CSS = minify_css(web_asset_path("tokens.css").read_text(encoding="utf-8"))

BASE_CSS = (
    "*{box-sizing:border-box}"
    "html,body{overflow-x:clip}html{overflow-wrap:anywhere}"
    "body{margin:0;background:var(--color-paper);color:var(--color-ink);"
    "font:var(--text-body)/1.6 var(--font-body)}"
    "header.site{background:var(--color-panel);padding:12px var(--space-lg);"
    "position:sticky;top:0;z-index:2;box-shadow:0 1px var(--color-rule)}"
    "header.site h1{margin:0;font-size:var(--text-heading);font-weight:600;"
    "font-style:normal;min-width:0;overflow-wrap:anywhere}"
    "header.site .wrap{max-width:960px;margin:0 auto;display:flex;"
    "align-items:center;gap:var(--space-md);flex-wrap:wrap;min-width:0}"
    ".site-brand{display:flex;align-items:center;gap:10px;min-width:0;max-width:100%}"
    ".site-brand>svg{width:28px;height:28px;flex:none;display:block;stroke:none}"
    "header.site a{color:var(--color-link);text-decoration:none;"
    "font-size:var(--text-secondary);font-weight:400;white-space:nowrap}"
    "header.site a:hover{text-decoration:underline}"
    "header.site a[aria-current]{font-weight:600;text-decoration:none;"
    "color:var(--color-ink)}"
    ".cross-nav{display:flex;gap:var(--space-md);flex-wrap:wrap;"
    "margin-left:auto;font-size:var(--text-caption)}"
    ".cross-nav .here{color:var(--color-ink);font-weight:600}"
    ".cross-nav>a,.cross-nav>.here{white-space:nowrap}"
    "@media (max-width:650px){header.site .wrap{align-items:flex-start;"
    "flex-direction:column;gap:4px}.cross-nav{margin-left:0}}"
    ".report-head{margin:var(--space-lg) 2px var(--space-sm)}"
    "main{max-width:960px;min-width:0;margin:0 auto;padding:var(--space-md) var(--space-md)"
    " var(--space-2xl)}"
    "a{color:var(--color-link)}"
    ":focus-visible{outline:2px solid var(--color-focus);outline-offset:2px}"
    "a,button,input,select{transition:background var(--dur-short) var(--ease-out),"
    "color var(--dur-short) var(--ease-out),border-color var(--dur-short)"
    " var(--ease-out)}"
    "@media (prefers-reduced-motion:reduce){a,button,input,select{transition:none}}"
    ".report-head{margin:var(--space-lg) 2px var(--space-sm)}"
    ".report-head h2{margin:0;font-size:var(--text-heading);font-weight:600}"
    ".report-head p{margin:2px 0 0;color:var(--color-secondary);"
    "font-size:var(--text-caption)}"
    ".toolbar{display:flex;gap:var(--space-sm);align-items:center;"
    "margin:var(--space-md) 2px var(--space-sm)}"
    ".toolbar input{flex:1;min-width:0;border:1px solid var(--color-control-border);"
    "border-radius:var(--radius-control);padding:8px 12px;font:inherit;"
    "font-size:var(--text-secondary);background:var(--color-panel);"
    "color:inherit}"
    "input::placeholder{color:var(--color-tertiary);opacity:1}"
    ".toolbar input:focus{border-color:var(--color-focus)}"
    ".toolbar input:disabled{border-color:var(--color-border)}"
    ".toolbar .count{color:var(--color-secondary);font-size:var(--text-caption);"
    "flex:none;font-variant-numeric:tabular-nums}"
    ".chips{display:flex;gap:var(--space-sm);margin:0 2px var(--space-sm);"
    "flex-wrap:wrap}"
    ".chip{border:1px solid var(--color-control-border);background:var(--color-panel);"
    "border-radius:999px;padding:3px 12px;font:inherit;"
    "font-size:var(--text-caption);color:var(--color-secondary);cursor:pointer;"
    "white-space:nowrap;min-height:32px}"
    ".chip:hover:not(:disabled){background:var(--color-hover);border-color:var(--color-focus)}"
    ".chip:active:not(:disabled){background:var(--color-pressed)}"
    ".chip:disabled{background:var(--color-soft);color:var(--color-secondary);"
    "border-color:var(--color-border);cursor:default}"
    ".chip.active{background:var(--color-active);border-color:var(--color-focus);"
    "color:var(--color-selected-text);font-weight:600}"
    "a.row,div.row{display:flex;align-items:center;gap:10px;"
    "background:var(--color-panel);border-radius:var(--radius-card);"
    "padding:10px 14px;margin:var(--space-sm) 0;text-decoration:none;"
    "color:inherit}"
    "a.row:hover{background:var(--color-hover)}"
    "a.row:active{background:var(--color-pressed)}"
    ".avatar{width:40px;height:40px;border-radius:6px;object-fit:cover;flex:none}"
    ".avatar.placeholder{display:flex;align-items:center;justify-content:center;"
    "background:var(--color-avatar);color:var(--color-avatar-ink);font-size:18px;"
    "font-weight:500}"
    ".name{font-weight:600;overflow:hidden;text-overflow:ellipsis;"
    "white-space:nowrap}"
    ".sub{color:var(--color-secondary);font-size:var(--text-caption);"
    "margin-left:auto;text-align:right;flex:none;max-width:60%;"
    "overflow:hidden;text-overflow:ellipsis;white-space:nowrap;"
    "font-variant-numeric:tabular-nums}"
    ".badge{background:var(--color-active);color:var(--color-selected-text);"
    "border-radius:6px;padding:2px 8px;font-size:var(--text-caption);flex:none}"
    ".badge.hold{background:var(--color-warning-soft);color:var(--color-warning)}"
    ".group{background:var(--color-panel);border-radius:var(--radius-card);"
    "padding:10px 12px;margin:var(--space-sm) 0}"
    ".group h3{margin:0;font-size:var(--text-secondary);font-weight:600}"
    ".members{display:flex;flex-wrap:wrap;gap:6px;margin-top:var(--space-sm)}"
    ".member{background:var(--color-soft);border-radius:6px;padding:2px 8px;"
    "font-size:var(--text-caption);color:var(--color-secondary);text-decoration:none}"
    ".grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));"
    "gap:var(--space-sm)}"
    ".card{background:var(--color-panel);border-radius:var(--radius-card);"
    "overflow:hidden;display:flex;flex-direction:column}"
    ".card img,.card .ph{width:100%;height:130px;object-fit:cover;display:block}"
    ".card .ph{display:flex;align-items:center;justify-content:center;"
    "background:var(--color-avatar);color:var(--color-secondary);"
    "font-size:var(--text-caption);text-align:center;padding:6px}"
    ".card .meta{padding:6px 8px;font-size:var(--text-caption);"
    "color:var(--color-secondary);overflow:hidden;text-overflow:ellipsis;"
    "white-space:nowrap}"
    ".card a{color:inherit;text-decoration:none}"
    ".card:hover .meta{color:var(--color-ink)}"
    "a.card{display:block;padding:var(--space-lg);text-decoration:none;"
    "color:inherit}"
    "a.card h2{margin:0 0 4px;font-size:var(--text-heading)}"
    "a.card p{margin:0;color:var(--color-secondary);"
    "font-size:var(--text-caption)}"
    ".note{color:var(--color-secondary);font-size:var(--text-caption);"
    "margin:var(--space-sm) 2px}"
    ".system,.empty{text-align:center;color:var(--color-secondary);"
    "font-size:var(--text-caption);margin:var(--space-xl) 0}"
    "section h2.divide{font-size:var(--text-caption);color:var(--color-secondary);"
    "margin:var(--space-xl) 2px var(--space-sm);font-weight:600}"
    "nav.months{display:flex;flex-wrap:wrap;gap:var(--space-sm);"
    "margin:0 2px var(--space-sm)}"
    "nav.months a{background:var(--color-panel);border-radius:var(--radius-control);"
    "padding:4px 10px;text-decoration:none;color:var(--color-ink);"
    "font-size:var(--text-caption);white-space:nowrap}"
    "nav.months a:hover{background:var(--color-hover)}"
    "nav.months a.current{outline:2px solid var(--color-focus);"
    "background:var(--color-active);color:var(--color-selected-text);font-weight:600}"
    "footer.site{max-width:960px;margin:0 auto;padding:0 var(--space-md)"
    " var(--space-2xl);display:flex;justify-content:space-between;gap:var(--space-md)}"
    "footer.site a{color:var(--color-link);text-decoration:none;white-space:nowrap}"
    "footer.site .pos{color:var(--color-secondary);font-size:var(--text-caption)}"
    "[hidden]{display:none!important}")

LIST_JS = (
    "(function(){var input=document.getElementById('q'),"
    "chips=[].slice.call(document.querySelectorAll('.chip')),"
    "items=[].slice.call(document.querySelectorAll('[data-filter]')),"
    "count=document.getElementById('count'),mode='all';"
    "function update(){var q=input?input.value.trim().toLowerCase():'',shown=0;"
    "items.forEach(function(item){var hit=(!q||item.textContent."
    "toLowerCase().indexOf(q)>=0)&&(mode==='all'||"
    "item.getAttribute('data-kind')===mode);"
    "item.hidden=!hit;if(hit)shown++;});"
    "if(count)count.textContent=(q||mode!=='all')?"
    "shown+' / '+items.length+' 项':'';}"
    "if(input)input.addEventListener('input',update);"
    "chips.forEach(function(chip){var activate=function(){"
    "mode=chip.getAttribute('data-chip');"
    "chips.forEach(function(c){c.classList.toggle('active',c===chip);});"
    "update();};"
    "chip.addEventListener('click',activate);"
    "chip.addEventListener('keydown',function(event){"
    "if(event.key==='Enter'){activate();event.preventDefault();}});});"
    "update();})();")


def format_time(timestamp) -> str:
    """Full local timestamp; exported pages never show raw epoch values."""
    if not timestamp:
        return "未知时间"
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(timestamp))


def format_minute(timestamp) -> str:
    if not timestamp:
        return "未知时间"
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(timestamp))


def format_day(timestamp) -> str:
    if not timestamp:
        return ""
    return time.strftime("%Y-%m-%d", time.localtime(timestamp))


def format_size(size) -> str:
    value = float(size or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return (f"{value:.0f} {unit}" if unit in ("B", "TB")
                    else f"{value:.1f} {unit}")
        value /= 1024
    return f"{size} B"


def format_count(count) -> str:
    return f"{count or 0:,}"


def _domain_link(root: Path, folders) -> str | None:
    for name in folders:
        if (root / name / "index.html").is_file():
            return f"{name}/index.html"
    return None


def _album_link(root: Path) -> str | None:
    """Link the moments entry only when a single sibling album exists; with
    several albums the aggregate home is the natural landing page."""
    import json
    albums = []
    for child in root.iterdir():
        if not child.is_dir() or child.name.startswith("."):
            continue
        try:
            manifest = json.loads((child / "manifest.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(manifest, dict) and isinstance(manifest.get("posts"), list):
            albums.append(child.name)
    return f"{albums[0]}/index.html" if len(albums) == 1 else None


def site_nav(current: str, root, prefix: str = "../") -> str:
    """独立导出模块不再生成聚合首页或跨模块导航链接。"""
    del current, root, prefix
    return ""


def page(title: str, body: str, *, current: str, root, prefix: str = "../",
         extra_css: str = "", scripts: str = "", header_extra: str = "",
         nav: bool = True) -> str:
    """Full offline document: tokens + base components + cross-domain shell."""
    escape = html.escape
    root = Path(root)
    return ("<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<meta name='color-scheme' content='light'>"
            f"<title>{escape(title)}</title>"
            f"{favicon_link()}"
            f"<style>{TOKENS_CSS}{BASE_CSS}{extra_css}</style></head><body>"
            f"<header class='site'><div class='wrap'><div class='site-brand'>"
            f"{brand_logo(size=28)}<h1>{escape(title)}</h1></div>"
            f"{header_extra}{site_nav(current, root, prefix) if nav else ''}"
            "</div></header>"
            f"<main>{body}</main>{scripts}</body></html>")


def report_head(title: str, *notes: str) -> str:
    """Unified report header: what this archive covers, in one glance."""
    escape = html.escape
    note_html = "".join(f"<p>{escape(note)}</p>" for note in notes if note)
    return (f"<section class='report-head'><h2>{escape(title)}</h2>"
            f"{note_html}</section>")


def report_notes(*notes: str) -> str:
    """Report notes without a heading, for pages whose h1 already names it."""
    escape = html.escape
    note_html = "".join(f"<p>{escape(note)}</p>" for note in notes if note)
    return f"<section class='report-head'>{note_html}</section>" if note_html else ""


def search_toolbar(placeholder: str = "搜索") -> str:
    escape = html.escape
    return ("<div class='toolbar'><input id='q' type='search'"
            f" placeholder='{escape(placeholder)}' aria-label='搜索'>"
            "<span class='count' id='count'></span></div>")


def list_scripts() -> str:
    """Inline the shared search/filter behavior; pages without matching
    elements simply no-op."""
    return f"<script>{LIST_JS}</script>"
