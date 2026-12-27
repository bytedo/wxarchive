"""Reading-only projections and offline cards for structured chat messages."""
from __future__ import annotations

import html
import re
from urllib.parse import urlsplit


CARD_KINDS = {"link", "mini_program", "quote", "forward"}
MEDIA_LABELS = {"image": "图片", "sticker": "表情", "voice": "语音", "video": "视频", "file": "文件"}
ASSET_PATH = re.compile(r"resources/(?:avatars|images|stickers|voice|videos|files)/[0-9a-f]{64}\.[a-z0-9]{1,10}")


def safe_link(value):
    if not isinstance(value, str) or len(value) > 8192 or any(ord(char) < 32 for char in value):
        return None
    try:
        parsed = urlsplit(value)
        if parsed.scheme.lower() in {"http", "https"} and parsed.hostname:
            return value
    except ValueError:
        pass
    return None


def reading_assets(assets):
    result = []
    if not isinstance(assets, list):
        return result
    for original in assets:
        if not isinstance(original, dict) or not isinstance(original.get("kind"), str) or original["kind"] not in MEDIA_LABELS:
            continue
        path = original.get("path")
        available = original.get("status") == "available" and isinstance(path, str) and ASSET_PATH.fullmatch(path)
        asset = {"kind": original["kind"], "status": "available" if available else "missing"}
        if available:
            asset.update(path=path, mime_type=original.get("mime_type"))
            for name in ("width", "height"):
                value = original.get(name)
                if type(value) is int and 0 < value <= 32000000:
                    asset[name] = value
            if original.get("quality") == "thumbnail":
                asset["quality"] = "thumbnail"
        else:
            asset["label"] = MEDIA_LABELS[original["kind"]] + "暂不可用"
        result.append(asset)
    return result


def _fields(value, depth=0, budget=None):
    budget = [128] if budget is None else budget
    if not isinstance(value, dict) or not isinstance(value.get("kind"), str) or value["kind"] not in CARD_KINDS:
        return None
    if depth >= 6:
        return {"kind": "forward", "title": "转发消息", "items": [], "truncated": True,
                "notice": "嵌套内容达到阅读上限，原始消息可通过 JSON 或 JSONL 保存。"}
    card = {"kind": value["kind"]}
    for name in ("title", "description", "source_name", "app_name", "notice"):
        if isinstance(value.get(name), str) and value[name]:
            card[name] = value[name]
    url = safe_link(value.get("url"))
    if url:
        card["url"] = url
    if card["kind"] == "quote":
        quote = value.get("quote")
        if isinstance(quote, dict):
            card["quote"] = {name: quote[name] for name in ("sender", "content") if isinstance(quote.get(name), str)}
            nested = _fields(quote.get("content_fields"), depth + 1, budget)
            if nested:
                card["quote"]["card"] = nested
    elif card["kind"] == "forward":
        items = value.get("items") if isinstance(value.get("items"), list) else []
        card["items"] = []
        for original in items[:128]:
            if budget[0] <= 0:
                break
            budget[0] -= 1
            item = {}
            if isinstance(original, dict):
                for name in ("sender", "content_text", "time"):
                    if isinstance(original.get(name), str):
                        item[name] = original[name]
                fields = original.get("content_fields") or {}
                nested = _fields(fields, depth + 1, budget)
                if nested:
                    item["card"] = nested
                media_kind = fields.get("kind") if isinstance(fields, dict) else None
                if media_kind == "emoji":
                    media_kind = "sticker"
                if media_kind in MEDIA_LABELS:
                    item["media_kind"] = media_kind
                    if media_kind == "file" and isinstance(fields.get("file_name"), str):
                        item["file_name"] = fields["file_name"]
            card["items"].append(item)
        card["included_count"] = len(card["items"])
        if type(value.get("total")) is int and value["total"] >= 0:
            card["total"] = value["total"]
        card["truncated"] = bool(value.get("truncated") or len(card["items"]) < len(items))
        if len(card["items"]) < len(items):
            card["notice"] = "转发消息较多，阅读最多展示 128 条，原始消息仍可导出。"
    return card


def card_for_record(record):
    if not isinstance(record, dict):
        return None
    card = _fields(record.get("content_fields"))
    if not card or card["kind"] != "forward":
        return card
    assets = record.get("media_assets")
    for asset in assets if isinstance(assets, list) else []:
        if not isinstance(asset, dict):
            continue
        path = asset.get("forward_item_path")
        if not isinstance(path, list) or not 1 <= len(path) <= 6 or any(type(index) is not int or not 0 <= index < 128 for index in path):
            continue
        container, child = card, None
        for index in path:
            items = container.get("items", [])
            if index >= len(items):
                child = None
                break
            child = items[index]
            container = child.get("card") or {}
        if child is not None:
            child.setdefault("media_assets", []).extend(reading_assets([asset]))
    return card


def card_body(record, card=None):
    card = card if card is not None else card_for_record(record)
    if card is None:
        return None
    if card["kind"] == "quote":
        return "\n".join(dict.fromkeys(value for value in (card.get("title"), card.get("description")) if value))
    if not any(card.get(name) for name in ("title", "description", "quote", "items", "notice", "url", "app_name")):
        return str(record.get("content_text") or record.get("summary") or "")
    return ""


def card_html(card, render_media, depth=0):
    if not isinstance(card, dict) or depth >= 7:
        return ""
    escape = lambda value: html.escape(str(value or ""))
    kind = card.get("kind")
    if kind not in CARD_KINDS:
        return ""
    labels = {"link": "链接", "mini_program": "小程序", "quote": "引用回复", "forward": "合并转发"}
    title = card.get("title") or labels[kind]
    tag = "a" if kind == "link" and safe_link(card.get("url")) else "section"
    attributes = (' href="' + html.escape(card["url"], quote=True) + '" target="_blank" rel="noopener noreferrer"') if tag == "a" else ""
    parts = ['<' + tag + ' class="message-card ' + kind + '-card"' + attributes + '>',
             '<span class="card-label">' + labels[kind] + '</span>']
    if kind != "quote":
        parts.append('<strong class="card-title">' + escape(title) + '</strong>')
    if kind == "quote":
        quote = card.get("quote") or {}
        parts.append('<blockquote><p class="card-sender">' + escape(quote.get("sender") or "引用消息") + '</p>')
        nested = quote.get("card")
        parts.append(card_html(nested, render_media, depth + 1) if nested else '<p class="card-text">' + escape(quote.get("content")) + '</p>')
        parts.append('</blockquote>')
    elif kind == "forward":
        items = card.get("items") or []
        count = card.get("total")
        if card.get("description"):
            parts.append('<p class="card-text">' + escape(card["description"]) + '</p>')
        parts.append('<p class="card-source">已附带 ' + str(len(items)) + ' 条' + (' / 共 ' + str(count) + ' 条' if count is not None else '') + '</p>')
        if items:
            parts.append('<details class="forward-details"><summary>查看转发明细</summary><ol class="forward-items">')
            for item in items:
                parts.append('<li class="forward-item"><p class="card-sender">' + escape(item.get("sender") or "未知发送者")
                             + ('<span class="card-source"> · ' + escape(item["time"]) + '</span>' if item.get("time") else '') + '</p>')
                if item.get("card"):
                    parts.append(card_html(item["card"], render_media, depth + 1))
                elif item.get("media_kind"):
                    media = {"media_assets": item.get("media_assets", []), "content_fields": {"file_name": item.get("file_name")}}
                    parts.append(render_media(media) if media["media_assets"] else '<p class="media-placeholder">' + MEDIA_LABELS[item["media_kind"]] + '暂不可用</p>')
                    if item.get("file_name") and not any(asset.get("kind") == "file" and asset.get("status") == "available"
                                                         for asset in media["media_assets"]):
                        parts.append('<p class="card-text">' + escape(item["file_name"]) + '</p>')
                else:
                    parts.append('<p class="card-text">' + escape(item.get("content_text") or "暂无法显示此消息") + '</p>')
                parts.append('</li>')
            parts.append('</ol></details>')
    if kind in {"link", "mini_program"} and card.get("description"):
        parts.append('<p class="card-text">' + escape(card["description"]) + '</p>')
    source = card.get("app_name") or card.get("source_name")
    if not source and kind == "link" and card.get("url"):
        source = urlsplit(card["url"]).hostname
    if source:
        parts.append('<p class="card-source">' + escape(source) + '</p>')
    if card.get("notice"):
        parts.append('<p class="card-note">' + escape(card["notice"]) + '</p>')
    parts.append('</' + tag + '>')
    return "".join(parts)


CARD_CSS = """
/* 聊天结构化消息卡片（链接、小程序、引用回复、合并转发，去浮夸标签化） */
.message-card{display:block;width:min(364px,100%);max-width:100%;min-width:0;padding:11px 14px;border:1px solid var(--color-rule);border-radius:12px;background:var(--color-panel);color:var(--color-ink);text-decoration:none;overflow-wrap:anywhere;box-shadow:var(--shadow-bubble);transition:background var(--dur-short) var(--ease-out),border-color var(--dur-short) var(--ease-out)}
.bubble+.message-card{margin-top:6px}
.card-label{display:block;font-size:11px;font-weight:500;letter-spacing:.02em;color:var(--color-tertiary);margin-bottom:4px}
.card-title{display:block;font-size:14px;font-weight:600;font-style:normal;line-height:1.45;white-space:pre-wrap;color:var(--color-ink)}
.card-text{margin:4px 0 0;font-size:13px;line-height:1.55;color:var(--color-secondary);white-space:pre-wrap}
.card-source,.card-note{margin:7px 0 0;padding-top:6px;border-top:1px solid var(--color-rule);font-size:11.5px;color:var(--color-tertiary)}
.card-sender{margin:0;font-size:12.5px;font-weight:600;color:var(--color-ink)}
.link-card:hover{background:var(--color-hover);border-color:var(--color-border)}
.link-card:active{background:var(--color-pressed)}
.quote-card{width:auto;max-width:min(420px,100%);padding:7px 11px;border:0;border-left:2.5px solid var(--color-chat-quote-bar);border-radius:8px;background:var(--color-chat-quote-bg);box-shadow:none}
.outgoing .quote-card{background:var(--color-chat-quote-out-bg);border-left-color:var(--color-chat-quote-out-bar)}
.quote-card>.card-label{display:none}
.quote-card blockquote{margin:0;padding:0}
.quote-card .card-sender{font-size:11.5px;font-weight:500;color:var(--color-secondary)}
.quote-card .card-text{margin-top:2px;font-size:12.5px;color:var(--color-secondary);display:-webkit-box;-webkit-box-orient:vertical;-webkit-line-clamp:4;overflow:hidden}
.forward-card .card-source{border-top:0;padding-top:0;margin-top:3px}
.forward-details{margin-top:8px;border-top:1px solid var(--color-rule)}
.forward-details>summary{min-height:34px;display:inline-flex;align-items:center;gap:6px;padding:6px 0 2px;font-size:12.5px;font-weight:500;color:var(--color-link);list-style:none;white-space:nowrap}
.forward-details>summary::-webkit-details-marker{display:none}
.forward-details>summary::before{content:'▸';font-size:10.5px;transition:transform var(--dur-short) var(--ease-out)}
.forward-details[open]>summary::before{transform:rotate(90deg)}
.forward-details>summary:hover{text-decoration:underline}
.forward-items{margin:6px 0 2px;padding:0 0 0 10px;list-style:none;border-left:2px solid var(--color-rule)}
.forward-item{margin:0;padding:8px 0;border-top:1px solid var(--color-rule);min-width:0}
.forward-item:first-child{border-top:0;padding-top:4px}
.forward-item .card-source{border-top:0;padding-top:0;margin:0;font-weight:400;display:inline}
.forward-item .message-card{width:100%;border:0;border-radius:8px;background:var(--color-soft);box-shadow:none;padding:8px 10px;margin-top:6px}
.forward-item .media-stack{margin-top:6px}
"""


CARD_SCRIPT = r"""
function cardBody(record){if(!record.card)return null;if(record.card.kind==='quote')return [...new Set([record.card.title,record.card.description].filter(Boolean))].join('\n');if(!['title','description','quote','items','notice','url','app_name'].some(key=>record.card[key]))return readable(record);return '';}
function safeLink(value){try{if(typeof value!=='string'||value.length>8192||/[\x00-\x1f]/.test(value))return null;const url=new URL(value);return ['http:','https:'].includes(url.protocol)&&url.hostname?value:null;}catch{return null;}}
function messageCard(card,depth=0){if(!card||depth>=7)return null;const labels={link:'链接',mini_program:'小程序',quote:'引用回复',forward:'合并转发'},kind=card.kind;if(!labels[kind])return null;
const url=kind==='link'?safeLink(card.url):null,element=node(url?'a':'section',undefined,'message-card '+kind+'-card');if(url){element.href=url;element.target='_blank';element.rel='noopener noreferrer';}element.append(node('span',labels[kind],'card-label'));if(kind!=='quote')element.append(node('strong',card.title||labels[kind],'card-title'));
if(kind==='quote'){const quote=card.quote||{},block=node('blockquote');block.append(node('p',quote.sender||'引用消息','card-sender'));const nested=messageCard(quote.card,depth+1);block.append(nested||node('p',quote.content||'','card-text'));element.append(block);}
else if(kind==='forward'){const items=Array.isArray(card.items)?card.items:[];if(card.description)element.append(node('p',card.description,'card-text'));element.append(node('p','已附带 '+items.length+' 条'+(Number.isInteger(card.total)?' / 共 '+card.total+' 条':''),'card-source'));if(items.length){const details=node('details',undefined,'forward-details'),summary=node('summary','查看转发明细'),list=node('ol',undefined,'forward-items');details.append(summary);for(const item of items){const row=node('li',undefined,'forward-item'),sender=node('p',item.sender||'未知发送者','card-sender');if(item.time)sender.append(node('span',' · '+item.time,'card-source'));row.append(sender);const nested=messageCard(item.card,depth+1);if(nested)row.append(nested);else if(item.media_kind){if(Array.isArray(item.media_assets)&&item.media_assets.length)row.append(mediaStack(item));else row.append(node('p',({image:'图片',sticker:'表情',voice:'语音',video:'视频',file:'文件'}[item.media_kind]||'媒体')+'暂不可用','media-placeholder'));if(item.file_name&&!(item.media_assets||[]).some(asset=>asset.kind==='file'&&asset.status==='available'))row.append(node('p',item.file_name,'card-text'));}else row.append(node('p',item.content_text||'暂无法显示此消息','card-text'));list.append(row);}details.append(list);element.append(details);}}
if(['link','mini_program'].includes(kind)&&card.description)element.append(node('p',card.description,'card-text'));let source=card.app_name||card.source_name;if(!source&&url)source=new URL(url).hostname;if(source)element.append(node('p',source,'card-source'));if(card.notice)element.append(node('p',card.notice,'card-note'));return element;}
"""
