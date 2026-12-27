"""Conservative, offline interpretation of WeChat message protocol envelopes.

``parse_message_content(content, base_type)`` never changes its source string.
It returns exactly four public keys: content_text, content_format (text or
wechat_xml), content_parse_status (ok, unsupported or malformed), and
content_fields. The caller keeps the original content separately for recovery.

Fields are optional JSON values: kind, app_type, title, description, url,
file_name, size (bytes), duration_ms, quote {sender, content, type}, location
{label, poiname, x, y, scale}, contact {nickname, username, description},
system {type}, and protocol_suffixes (recognized root names). Technical URLs,
AES keys, hashes, message IDs and unrecognized XML fields are never copied into
readable text. A link's explicit human-facing URL may be retained in url.
Calls use kind=call and the supplied display description; duration_ms is only
derived from a complete, valid display clock, never from protocol room fields.

Only envelopes compatible with the message type, or a msgsource trailer with
recognized protocol children, are interpreted. Ordinary user HTML/XML remains
literal text. XML is bounded and declarations of DTDs/entities are rejected;
there are no network, file or entity resolution operations.
"""
from __future__ import annotations

import math
import re
import xml.etree.ElementTree as ET
from urllib.parse import urlsplit


MAX_XML_CHARS = 512 * 1024
MAX_XML_NODES = 4096
MAX_XML_DEPTH = 64
CONTENT_DERIVATION_VERSION = 4
MAX_CONTENT_NESTING = 6
MAX_FORWARD_ITEMS = 128
MAX_FORWARD_ITEM_CHARS = 8192
MAX_FORWARD_TEXT_CHARS = 128 * 1024
MAX_NESTED_XML_CHARS = 2 * MAX_XML_CHARS
MAX_LINK_CHARS = 8192
# Each interpreted envelope is already bounded. Keep complete human fields for
# cache/export; transport previews impose their own independent byte budget.
MAX_FIELD_CHARS = MAX_XML_CHARS
_INLINE = {"a", "link", "span", "b", "i", "strong", "em", "br", "plain"}
_ROOTS = {
    2: {"msg", "img"}, 3: {"msg", "img"}, 34: {"msg", "voicemsg", "voicetrans"},
    43: {"msg", "videomsg"}, 62: {"msg", "videomsg"},
    47: {"msg", "emoji"}, 48: {"msg", "location"},
    42: {"msg", "contact"}, 49: {"msg", "appmsg"},
    50: {"msg", "voipmsg", "voip", "VoIPBubbleMsg"},
    64: {"msg", "voipmsg", "voip", "VoIPBubbleMsg"},
    10000: {"msg", "sysmsg", "revokemsg", "replacemsg", "sysmsgtemplate"},
    10002: {"msg", "sysmsg", "revokemsg", "replacemsg", "sysmsgtemplate"},
}
_SOURCE_FIELDS = {"atuserlist", "silence", "membercount", "signature", "bizflag",
                  "sec_msg_node", "tmp_node", "bizsource", "pua", "alnode",
                  "snsmsgsource", "originsource", "batch_send", "stranger"}
_DANGEROUS = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.I)
_HEAD = re.compile(r"\A\s*<([A-Za-z_][\w.-]*)\b")
_TAG = re.compile(r"</?[A-Za-z_][\w.:-]*(?:\s[^<>]*?)?/?>")
_ENTITY = re.compile(r"&(?:amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);")
_CALL_MARKUP = re.compile(r"<!\[CDATA\[|<!--|<(/?)([A-Za-z_][\w.:-]*)\b[^<>]*>")
_CALL_PATHS = {
    ("voip",), ("voipmsg",), ("VoIPBubbleMsg",),
    ("voip", "VoIPBubbleMsg"), ("voipmsg", "VoIPBubbleMsg"),
    ("msg", "voip"), ("msg", "voipmsg"), ("msg", "VoIPBubbleMsg"),
    ("msg", "voip", "VoIPBubbleMsg"), ("msg", "voipmsg", "VoIPBubbleMsg"),
}


class _BoundedTree(ET.TreeBuilder):
    def __init__(self):
        super().__init__()
        self.nodes = self.depth = 0

    def start(self, tag, attrs):
        self.nodes += 1
        self.depth += 1
        if self.nodes > MAX_XML_NODES or self.depth > MAX_XML_DEPTH:
            raise ValueError("XML structure exceeds the interpretation limit")
        return super().start(tag, attrs)

    def end(self, tag):
        result = super().end(tag)
        self.depth -= 1
        return result


class _InterpretationBudget:
    """One nested-message budget; limits affect derived reading, never raw data."""

    def __init__(self):
        self.items = MAX_FORWARD_ITEMS
        self.text = MAX_FORWARD_TEXT_CHARS
        self.fields = MAX_FORWARD_TEXT_CHARS
        self.xml = MAX_NESTED_XML_CHARS


class _NestedLimit(ValueError):
    pass


def _without_literal_regions(text, comments=False):
    """Scan literal regions once, including an unfinished terminal region.

    Repeated unfinished CDATA openings must not restart a regex close search at
    every opening. str.find advances monotonically over the bounded envelope.
    """
    parts, position = [], 0
    opening_pattern = re.compile(r"<!\[CDATA\[|<!--" if comments else r"<!\[CDATA\[")
    while position < len(text):
        match = opening_pattern.search(text, position)
        if match is None:
            parts.append(text[position:])
            break
        start = match.start()
        parts.append(text[position:start])
        opening, closing = ("<!--", "-->") if match[0] == "<!--" else ("<![CDATA[", "]]>")
        end = text.find(closing, start + len(opening))
        if end < 0:
            break
        position = end + len(closing)
    return "".join(parts)


def _has_declarations(text):
    # Declarations written inside a literal CDATA/code field are human text;
    # actual XML declarations outside it must never reach the XML parser.
    return bool(_DANGEROUS.search(_without_literal_regions(text, comments=True)))


def _xml(text):
    if len(text) > MAX_XML_CHARS or _has_declarations(text):
        raise ValueError("XML declarations or size are not supported")
    return ET.fromstring(text, parser=ET.XMLParser(target=_BoundedTree()))


def _head_root(text):
    head = text[:4096].lstrip("\ufeff \r\n\t")
    head = re.sub(r"\A<\?xml\b.*?\?>\s*", "", head, count=1, flags=re.S)
    if _DANGEROUS.match(head):
        # Classification only; declarations are rejected before XML parsing.
        match = re.search(r"<(msg|appmsg|sysmsg|revokemsg|replacemsg|sysmsgtemplate|img|"
                          r"voicemsg|voicetrans|videomsg|emoji|location|contact|voipmsg|voip|VoIPBubbleMsg)\b", head)
        return match[1] if match else ""
    match = _HEAD.match(head)
    return match[1] if match else ""


def _result(text, fmt="text", status="ok", fields=None):
    return {"content_text": text, "content_format": fmt,
            "content_parse_status": status, "content_fields": fields or {}}


def _human(node):
    """Read a whitelisted human field, skipping unknown child subtrees."""
    if node is None:
        return ""
    parts = [node.text or ""]
    for child in node:
        if child.tag == "br":
            parts.append("\n")
        elif child.tag in _INLINE:
            parts.append(_human(child))
        parts.append(child.tail or "")
    return "".join(parts)[:MAX_FIELD_CHARS].strip()


def _value(node, *paths):
    if node is not None:
        for path in paths:
            value = _human(node.find(path))
            if value:
                return value
    return ""


def _attribute(node, *names):
    if node is not None:
        for name in names:
            if node.get(name):
                return node.get(name)[:MAX_FIELD_CHARS].strip()
    return ""


def _integer(value):
    text = str(value or "")
    if re.fullmatch(r"\d{1,16}", text):
        return int(text)
    return None


def _number(value):
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (ValueError, TypeError, OverflowError):
        return None


def _put(fields, name, value):
    if value is not None and value != "":
        fields[name] = value


def _public_url(value):
    """Retain an explicit web link without making protocol actions executable."""
    if (not isinstance(value, str) or len(value) > MAX_LINK_CHARS
            or any(ord(char) <= 32 or char in '<>"\\' for char in value)):
        return ""
    try:
        parsed = urlsplit(value)
        if (parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or parsed.port is not None and not 1 <= parsed.port <= 65535):
            return ""
    except ValueError:
        return ""
    return value


def _join(*values):
    return "\n".join(value for value in values if value)


def _find(root, tag):
    if root.tag == tag:
        return root
    # Protocol children are direct, except sysmsg's named system wrapper.
    child = root.find(tag)
    if child is None and root.tag == "msg":
        child = root.find("sysmsg/" + tag)
    return child


def _source_suffix(content):
    """Remove only a terminal msgsource envelope with known protocol fields."""
    if len(content) > MAX_XML_CHARS:
        return content, [], "ok"
    start = content.rfind("<msgsource")
    if start <= 0 or not content[:start].strip():
        return content, [], "ok"
    # Inline examples are ordinary message content. A trailer must start on a
    # separate line, as does the recognized source metadata appended by WeChat.
    line_start = content.rfind("\n", 0, start) + 1
    if line_start == 0 or content[line_start:start].strip():
        return content, [], "ok"
    prefix = content[:start]
    if prefix.rfind("<![CDATA[") > prefix.rfind("]]>"):
        return content, [], "ok"
    # Explicit Markdown or markup code boundaries provide evidence that a
    # protocol-shaped fragment belongs to a human example, not to the message.
    fence = None
    for line in prefix.splitlines():
        match = re.match(r"^[ \t]{0,3}(`{3,}|~{3,})(.*)$", line)
        if match:
            marker, remainder = match.groups()
            if fence is None:
                fence = marker
            elif marker[0] == fence[0] and len(marker) >= len(fence) and not remainder.strip():
                fence = None
    if fence is not None:
        return content, [], "ok"
    visible_prefix = _without_literal_regions(prefix, comments=True)
    depth = {"blockquote": 0, "pre": 0, "code": 0}
    for match in re.finditer(r"<(/?)(blockquote|pre|code)\b[^<>]*>", visible_prefix, re.I):
        name = match[2].lower()
        depth[name] = max(0, depth[name] + (-1 if match[1] else 1))
    if any(depth.values()):
        return content, [], "ok"
    suffix = content[start:].strip()
    if not re.match(r"<msgsource(?:\s|>)", suffix):
        return content, [], "ok"
    if not any(re.search(r"<" + name + r"(?:\s|>|/)", suffix) for name in _SOURCE_FIELDS):
        return content, [], "ok"
    try:
        root = _xml(suffix)
        if (root.tag != "msgsource" or not len(root) or (root.text or "").strip()
                or any(child.tag not in _SOURCE_FIELDS or (child.tail or "").strip() for child in root)):
            return content, [], "ok"
        return content[:start].rstrip(), ["msgsource"], "ok"
    except (ET.ParseError, ValueError):
        # The only repaired trailer is one missing its final root close. It
        # must become valid known protocol structure with no human root text
        # or child tails; extra user prose stays in the original content.
        if "</msgsource>" not in suffix:
            try:
                repaired = _xml(suffix + "</msgsource>")
                if (repaired.tag == "msgsource" and len(repaired) and not (repaired.text or "").strip()
                        and all(child.tag in _SOURCE_FIELDS and not (child.tail or "").strip() for child in repaired)):
                    return content[:start].rstrip(), ["msgsource"], "malformed"
            except (ET.ParseError, ValueError):
                pass
        return content, [], "ok"


def _system(root):
    system = _find(root, "sysmsg")
    system = system if system is not None else root
    kind = system.get("type") or (root.tag if root.tag != "msg" else "notification")
    fields = {"kind": "system", "system": {"type": kind}}
    revoke = _find(system, "revokemsg")
    text = _human(system) if system.tag == "replacemsg" else (
        _value(revoke, "replacemsg") or _value(system, "replacemsg", "content", "text", "tips"))
    template_root = _find(system, "sysmsgtemplate")
    if template_root is None and system.tag == "sysmsgtemplate":
        template_root = system
    if template_root is not None:
        container = template_root.find("content_template")
        container = container if container is not None else template_root
        template = _value(container, "template")
        if template:
            substitutions = {}
            for link in container.findall("link_list/link"):
                name = link.get("name", "")
                if name:
                    value = _value(link, "plain", "title", "nickname")
                    if not value:
                        value = "、".join(filter(None, (_value(member, "nickname", "displayname")
                                                      for member in link.findall("memberlist/member"))))
                    substitutions[name] = value or "相关内容"
            text = re.sub(r"\$([\w.-]+)\$", lambda match: substitutions.get(match[1], "相关内容"), template)
    if text:
        return text, fields, "ok"
    return "[系统消息]", fields, "unsupported"


def _node_payload(node):
    if node is None:
        return ""
    raw = node.text or ""
    if len(node):
        raw += "".join(ET.tostring(child, encoding="unicode") for child in node)
    return raw


def _nested_parse(raw, message_type, depth, budget):
    if depth >= MAX_CONTENT_NESTING or len(raw) > budget.xml:
        raise _NestedLimit("nested interpretation budget exhausted")
    budget.xml -= len(raw)
    return _parse(raw, message_type, depth + 1, budget)


def _quoted_record(node, message_type, depth, budget):
    raw = _node_payload(node)
    if message_type == 1:
        # Referenced text is a user field. A protocol example inside its CDATA
        # must not be interpreted as metadata belonging to the outer message.
        return _result(raw[:MAX_FIELD_CHARS])
    try:
        result = _nested_parse(raw, message_type, depth, budget)
    except _NestedLimit:
        return _result("[引用消息]", "wechat_xml", "unsupported",
                       {"kind": "quote", "notice": "引用嵌套或内容大小达到读取上限，原始消息仍保留。"})
    if _head_root(raw) and result["content_format"] == "text":
        return _result("[引用消息]", "wechat_xml", "unsupported",
                       {"kind": "quote", "notice": "引用的消息格式暂不能解释，原始消息仍保留。"})
    return result


def _mini_program(node, fields, title, description):
    fields["kind"] = "mini_program"
    mini = node.find("weappinfo") if node is not None else None
    app_name = (_value(node, "sourcedisplayname", "appname", "appinfo/appname")
                or _value(mini, "appname", "nickname", "displayname"))
    _put(fields, "app_name", app_name)
    _put(fields, "source_name", app_name)
    username = _value(mini, "username") or _value(node, "username")
    if re.fullmatch(r"[A-Za-z0-9_.@-]{1,256}", username):
        fields["username"] = username
    path = _value(mini, "pagepath", "path") or _value(node, "pagepath")
    if path and len(path) <= MAX_LINK_CHARS and not any(ord(char) < 32 for char in path):
        fields["path"] = path
    fields["notice"] = "小程序需在微信中打开，归档保留消息中的分享信息。"
    return (_join("[小程序]" + (" " + title if title else ""), description,
                  app_name if app_name != title else ""), fields,
            "ok" if title or description or app_name or mini is not None else "unsupported")


def _record_root(node, budget, wrappers=0):
    """Unwrap only known record containers, including escaped XML text."""
    if wrappers >= MAX_CONTENT_NESTING:
        raise _NestedLimit("record wrapper nesting exhausted")
    root = node
    for _ in range(MAX_CONTENT_NESTING - wrappers):
        if root.tag not in {"recorditem", "recordxml"}:
            return root
        if len(root):
            child = next((child for child in root if child.tag in
                          {"recordinfo", "recorditem", "recordxml", "datalist"}), None)
            return root if child is None else _record_root(child, budget, wrappers + 1)
        raw = (root.text or "").strip()
        if not raw:
            return root
        for _ in range(2):
            if not raw.startswith("&lt;"):
                break
            raw = _unescape(raw)
        if len(raw) > budget.xml:
            raise _NestedLimit("nested XML budget exhausted")
        budget.xml -= len(raw)
        root = _xml(raw)
        if root.tag not in {"recordinfo", "recorditem", "recordxml", "datalist"}:
            raise ValueError("unsupported record container")
    raise _NestedLimit("record wrapper nesting exhausted")


def _trim_forward_fields(value, budget, key=""):
    """Bound derived child fields; an explicit notice accompanies every limit."""
    limited = False
    if isinstance(value, str):
        if key in {"kind", "items_status", "content_parse_status"}:
            return value, False
        length = min(MAX_FORWARD_ITEM_CHARS, budget.fields)
        budget.fields -= min(len(value), length)
        if len(value) > length:
            return ("" if key in {"url", "path", "username"} else value[:length]), True
        return value, False
    if isinstance(value, dict):
        result = {}
        for name, child in value.items():
            result[name], clipped = _trim_forward_fields(child, budget, name)
            limited = limited or clipped
        return result, limited
    if isinstance(value, list):
        result = []
        for child in value:
            bounded, clipped = _trim_forward_fields(child, budget)
            result.append(bounded)
            limited = limited or clipped
        return result, limited
    return value, False


def _forward_item(item, depth, budget):
    datatype = _integer(_attribute(item, "datatype") or _value(item, "datatype"))
    kinds = {1: (1, "text"), 2: (3, "image"), 3: (34, "voice"), 4: (43, "video"),
             5: (49, "link"), 6: (48, "location"), 7: (49, "link"), 8: (49, "file"),
             17: (49, "forward"), 19: (49, "mini_program"), 22: (49, "mini_program"),
             37: (47, "emoji")}
    message_type, kind = kinds.get(datatype, (0, "unsupported"))
    title = _value(item, "datatitle", "title", "weburlitem/title")
    raw = _value(item, "datadesc", "content")
    fields, status, text = {"kind": kind}, "ok", raw or title
    if kind != "text" and _head_root(raw):
        try:
            nested_type = 49 if (_head_root(raw) == "appmsg"
                                 or re.match(r"\s*<msg\b[^>]*>\s*<appmsg\b", raw)) else message_type
            parsed = _nested_parse(raw, nested_type, depth, budget)
            text, fields, status = parsed["content_text"], parsed["content_fields"], parsed["content_parse_status"]
            if parsed["content_format"] == "text":
                text, fields, status = "[转发消息]", {"kind": kind}, "unsupported"
                fields["notice"] = "转发的消息格式暂不能解释，原始消息仍保留。"
        except _NestedLimit:
            text, status = "[转发消息]", "unsupported"
            fields["notice"] = "嵌套内容达到读取上限，原始消息仍保留。"
    elif kind == "text":
        # A text item can contain code or XML examples just like an ordinary
        # text message; its explicitly typed human field remains literal.
        pass
    elif kind == "forward":
        nested = item.find("recordxml")
        if nested is None:
            nested = item.find("recorditem")
        _put(fields, "title", title)
        text, fields, status = _forward(nested, fields, depth + 1, budget)
    elif kind == "mini_program":
        _put(fields, "title", title)
        description = _value(item, "description", "desc") or (raw if not _head_root(raw) else "")
        _put(fields, "description", description)
        _put(fields, "url", _public_url(_value(item, "url", "link", "weburlitem/link")))
        text, fields, status = _mini_program(item, fields, title, description)
    elif kind == "link":
        description = _value(item, "description", "desc", "weburlitem/desc") or (raw if not _head_root(raw) else "")
        for key, value in (("title", title), ("description", description),
                           ("url", _public_url(_value(item, "url", "link", "weburlitem/link"))),
                           ("source_name", _value(item, "appname", "sourcedisplayname"))):
            _put(fields, key, value)
        text = _join(title or "[链接]", description)
    elif kind == "file":
        _put(fields, "file_name", title)
        _put(fields, "size", _integer(_value(item, "datasize", "size")))
        fields["notice"] = "转发内附件保留消息描述，未单独恢复本机文件。"
        text = "[文件]" + (" " + title if title else "")
    elif kind in {"image", "voice", "video", "emoji"}:
        labels = {"image": "图片", "voice": "语音", "video": "视频", "emoji": "表情"}
        _put(fields, "size", _integer(_value(item, "datasize")))
        file_format = _value(item, "datafmt").lower()
        if re.fullmatch(r"[a-z0-9]{1,16}", file_format):
            fields["format"] = file_format
        fields["notice"] = "转发内附件保留消息描述，未单独恢复本机文件。"
        text = "[" + labels[kind] + "]"
    elif kind == "location":
        label = _value(item, "locitem/label", "locitem/poiname", "label") or title
        fields["location"] = {"label": label} if label else {}
        text = "[位置]" + (" " + label if label else "")
    else:
        text = _join(title, raw if not _head_root(raw) else "") or "[暂不支持的转发消息]"
        status = "unsupported"
        fields["notice"] = "暂不能解释该类型的转发消息，原始消息仍保留。"
    maximum = min(MAX_FORWARD_ITEM_CHARS, budget.text)
    limited = len(text) > maximum
    text = text[:maximum]
    budget.text -= len(text)
    fields, fields_limited = _trim_forward_fields(fields, budget)
    if limited or fields_limited:
        fields["notice"] = "转发内容较长，阅读仅展示前段内容，原始消息仍保留。"
        status = "unsupported"
    result = {"sender": _value(item, "sourcename", "displayname")[:512],
              "content_text": text, "type": message_type,
              "content_fields": fields, "content_parse_status": status}
    _put(result, "time", _value(item, "sourcetime")[:128])
    return result, limited or fields_limited


def _forward(node, fields, depth, budget):
    fields.update(kind="forward", items=[], total=None, included_count=0,
                  truncated=False, items_status="missing")
    title = fields.get("title") or "聊天记录"
    header = "[聊天记录] " + title

    def unavailable(status, notice, truncated=False):
        fields.update(items_status=status, notice=notice, truncated=truncated)
        return _join(header, fields.get("description"), notice), fields, "malformed" if status == "malformed" else "unsupported"

    if depth >= MAX_CONTENT_NESTING or budget.items <= 0:
        return unavailable("limited", "转发嵌套或消息数达到读取上限，原始消息仍保留。", True)
    if node is None:
        return unavailable("missing", "消息中未附带可读取的转发明细，已保留标题与摘要。")
    try:
        root = _record_root(node, budget)
    except _NestedLimit:
        return unavailable("limited", "转发内容大小或嵌套达到读取上限，原始消息仍保留。", True)
    except (ET.ParseError, ValueError):
        return unavailable("malformed", "转发明细格式暂不能解析，已保留标题与摘要。")
    listing = root if root.tag == "datalist" else root.find("datalist")
    if listing is None:
        listing = root
    items = listing.findall("dataitem")
    fields["total"] = len(items)
    if not fields.get("title"):
        _put(fields, "title", _value(root, "title") or title)
        header = "[聊天记录] " + fields["title"]
    if not items:
        return unavailable("missing", "消息中未附带可读取的转发明细，已保留标题与摘要。")
    partial, clipped = False, False
    for item in items:
        if budget.items <= 0 or budget.text <= 0 or budget.fields <= 0:
            clipped = True
            break
        budget.items -= 1
        child, limited = _forward_item(item, depth, budget)
        fields["items"].append(child)
        partial = partial or child["content_parse_status"] != "ok"
        clipped = clipped or limited or child["content_fields"].get("truncated", False)
    fields["included_count"] = len(fields["items"])
    fields["truncated"] = clipped or len(fields["items"]) < len(items)
    fields["items_status"] = "limited" if fields["truncated"] else "partial" if partial else "ok"
    if fields["truncated"]:
        fields["notice"] = "转发消息数、嵌套或内容大小达到读取上限，原始消息仍保留。"
    elif partial:
        fields["notice"] = "部分转发消息暂不能完整解释，已保留可读内容和原始消息。"
    summaries = [((child["sender"] + "：") if child["sender"] else "") + child["content_text"]
                 for child in fields["items"]]
    return (_join(header, fields.get("description"), *summaries, fields.get("notice")), fields,
            "unsupported" if partial or fields["truncated"] else "ok")


def _app(root, depth, budget):
    app = _find(root, "appmsg")
    if app is None:
        return "[分享消息]", {"kind": "app"}, "unsupported"
    subtype = _integer(_value(app, "type"))
    fields = {"kind": "app"}
    _put(fields, "app_type", subtype)
    title, description = _value(app, "title"), _value(app, "des", "description")
    for name, value in (("title", title), ("description", description),
                         ("url", _public_url(_value(app, "url")) if subtype not in (2000, 2001) else ""),
                         ("source_name", _value(app, "sourcedisplayname", "appname", "appinfo/appname"))):
        _put(fields, name, value)
    if subtype == 6:
        fields["kind"] = "file"
        filename = _value(app, "appattach/filename", "filename") or title
        _put(fields, "file_name", filename)
        for path in ("appattach/totallen", "appattach/size", "filemsg/totallen", "totallen"):
            size = _integer(_value(app, path))
            if size is not None:
                fields["size"] = size
                break
        return _join("[文件]" + (" " + filename if filename else ""), description), fields, "ok"
    reference = app.find("refermsg")
    if subtype == 57 or reference is not None:
        fields["kind"] = "quote"
        quote_type = _integer(_value(reference, "type"))
        quote_type = quote_type if quote_type is not None else 1
        parsed_quote = _quoted_record(reference.find("content") if reference is not None else None, quote_type, depth, budget)
        quoted = parsed_quote["content_text"]
        sender = _value(reference, "displayname", "nickname")
        fields["quote"] = {"sender": sender, "content": quoted[:MAX_FIELD_CHARS], "type": quote_type}
        if parsed_quote["content_fields"]:
            fields["quote"]["content_fields"] = parsed_quote["content_fields"]
        if parsed_quote["content_parse_status"] != "ok":
            fields["quote"]["content_parse_status"] = parsed_quote["content_parse_status"]
        line = ("引用" + (" " + sender if sender else "") + "：" + quoted) if quoted else "[引用消息]"
        return _join(title, description, line), fields, "ok" if (title or quoted) and parsed_quote["content_parse_status"] == "ok" else "unsupported"
    if subtype in (33, 36, 44):
        return _mini_program(app, fields, title, description)
    if subtype == 19:
        return _forward(app.find("recorditem"), fields, depth, budget)
    if subtype == 5:
        fields["kind"] = "link"
        return _join(title or "[链接]", description), fields, "ok"
    labels = {1: "[分享文本]", 2: "[图片]", 3: "[音乐]", 4: "[视频]", 7: "[应用消息]",
              8: "[表情]", 19: "[聊天记录]", 24: "[笔记]", 33: "[小程序]", 36: "[小程序]",
              2000: "[转账]", 2001: "[红包]"}
    text = _join(title or labels.get(subtype, "[分享消息]"), description)
    return text, fields, "ok" if subtype in labels else "unsupported"


def _media(root, base_type):
    tag, kind, label = {2: ("img", "image", "图片"), 3: ("img", "image", "图片"), 34: ("voicemsg", "voice", "语音"),
                        43: ("videomsg", "video", "视频"), 62: ("videomsg", "video", "视频"),
                        47: ("emoji", "emoji", "表情")}[base_type]
    node = _find(root, tag)
    fields = {"kind": kind}
    if node is None and base_type == 34:
        node = _find(root, "voicetrans")
    if node is None:
        return "[" + label + "]", fields, "unsupported"
    if base_type in (2, 3, 34, 43, 62):
        candidates = (_attribute(node, "length"), _value(node, "totallen"),
                      _value(root, "totallen") if node is not root else "",
                      _attribute(node, "cdnthumblength"))
        for value in candidates:
            size = _integer(value)
            if size is not None:
                fields["size"] = size
                break
    description = _attribute(node, "desc", "description", "alt") or _value(node, "desc", "description", "transtext")
    if not description and base_type == 34:
        translation = _find(root, "voicetrans")
        description = _attribute(translation, "transtext") or _value(translation, "transtext")
    _put(fields, "description", description)
    duration = _integer(_attribute(node, "voicelength")) if base_type == 34 else None
    if base_type in (43, 62):
        seconds = _number(_attribute(node, "playlength"))
        if seconds is not None and 0 <= seconds <= 86400:
            duration = round(seconds * 1000)
    if duration is not None and duration <= 86400000:
        fields["duration_ms"] = duration
        label += " " + format(duration / 1000, ".3f").rstrip("0").rstrip(".") + "秒"
    return _join("[" + label + "]", description), fields, "ok"


def _call_fields(description):
    fields = {"kind": "call"}
    _put(fields, "description", description)
    # The bubble's duration field can be zero even for a completed call. Its
    # room/type/member fields also have no established display semantics.
    clock = re.fullmatch(r"通话时长[ \t]+([0-9]{1,3}):([0-9]{2})(?::([0-9]{2}))?", description)
    if clock:
        first, second = int(clock[1]), int(clock[2])
        third = int(clock[3]) if clock[3] is not None else None
        seconds = first * 60 + second if third is None else first * 3600 + second * 60 + third
        if second < 60 and (third is None or third < 60) and seconds <= 86400:
            fields["duration_ms"] = seconds * 1000
    return fields


def _call(root):
    node = root
    if root.tag == "msg":
        node = next((child for child in root if child.tag in {"voipmsg", "voip", "VoIPBubbleMsg"}), None)
    if node is None or (node.tag == "voipmsg" and node.get("type") not in (None, "", "VoIPBubbleMsg")):
        return "[通话]", {"kind": "call"}, "unsupported"
    bubble = node.find("VoIPBubbleMsg")
    if bubble is not None:
        node = bubble
    description = _value(node, "msg")
    return description or "[通话]", _call_fields(description), "ok" if description else "unsupported"


def _location(root):
    node = _find(root, "location")
    fields = {"kind": "location"}
    if node is None:
        return "[位置]", fields, "unsupported"
    location = {}
    for key in ("label", "poiname"):
        _put(location, key, _attribute(node, key) or _value(node, key))
    for key, limit in (("x", 90), ("y", 180)):
        value = _number(_attribute(node, key))
        if value is not None and abs(value) <= limit:
            location[key] = value
    _put(location, "scale", _integer(_attribute(node, "scale")))
    fields["location"] = location
    name, label = location.get("poiname", ""), location.get("label", "")
    return _join("[位置]" + (" " + name if name else ""), label if label != name else ""), fields, "ok"


def _contact(root):
    node = _find(root, "contact")
    node = node if node is not None else root
    contact = {}
    for key, aliases in (("nickname", ("nickname", "displayname")), ("username", ("username",)),
                         ("description", ("description", "sign"))):
        _put(contact, key, _attribute(node, *aliases) or _value(node, *aliases))
    fields = {"kind": "contact", "contact": contact}
    name = contact.get("nickname", "")
    return _join("[名片]" + (" " + name if name else ""), contact.get("description", "")), fields, "ok" if contact else "unsupported"


def _unescape(value):
    entities = {"amp": "&", "lt": "<", "gt": ">", "quot": '"', "apos": "'"}
    def replace(match):
        body = match[0][1:-1]
        if body in entities:
            return entities[body]
        try:
            code = int(body[2:], 16) if body.startswith("#x") else int(body[1:])
            return chr(code) if 0 < code <= 0x10ffff and not 0xd800 <= code <= 0xdfff else "�"
        except (ValueError, OverflowError):
            return "�"
    return _ENTITY.sub(replace, value)


def _fallback_field(text, name):
    # Literal named fields only; no general removal of angle brackets.
    match = re.search(r"<" + name + r"(?:\s[^<>]*?)?>", text)
    if not match:
        return ""
    position = match.end()
    while position < len(text) and text[position].isspace():
        position += 1
    if text.startswith("<![CDATA[", position):
        end = text.find("]]>", position + 9)
        if end < 0 or not re.match(r"\s*</" + name + r"\s*>", text[end + 3:]):
            return ""
        return text[position + 9:end][:MAX_FIELD_CHARS].strip()
    # Find one closing marker after the first opening. Do not retry every
    # repeated malformed opening when no closing marker exists.
    end = text.find("</" + name, position)
    if end < 0 or not re.match(r"</" + name + r"\s*>", text[end:]):
        return ""
    value = text[position:end]
    try:
        return _human(_xml("<field>" + value + "</field>"))
    except (ET.ParseError, ValueError):
        # Bare '<' comparisons and '&' in a title survive. Ambiguous technical
        # elements are withheld rather than leaked into the readable fallback.
        return "" if _TAG.search(value) else _unescape(value)[:MAX_FIELD_CHARS].strip()


def _fallback_call_text(text):
    """Recover a closed direct display field from a bounded broken envelope.

    Track only element ancestry; CDATA and comments are skipped monotonically.
    A msg under an unknown subtree is never promoted into the call's display.
    The normal human-field reader still withholds unknown child markup.
    """
    stack, position = [], 0
    while position < len(text):
        token = _CALL_MARKUP.search(text, position)
        if token is None:
            break
        position = token.end()
        if token[0] in ("<![CDATA[", "<!--"):
            closing = "]]>" if token[0] == "<![CDATA[" else "-->"
            end = text.find(closing, position)
            if end < 0:
                return ""
            position = end + len(closing)
            continue
        closing, tag = token[1], token[2]
        if closing:
            if not stack or stack[-1][0] != tag:
                return ""
            stack.pop()
            continue
        if tag == "msg" and tuple(entry[0] for entry in stack) in _CALL_PATHS and not any(entry[1] for entry in stack):
            return _fallback_field(text[token.start():], "msg")
        type_attribute = re.search(r"\btype\s*=\s*(['\"])(.*?)\1", token[0]) if tag == "voipmsg" else None
        unsupported = type_attribute is not None and type_attribute[2] not in ("", "VoIPBubbleMsg")
        if not token[0].rstrip().endswith("/>"):
            stack.append((tag, unsupported))
            if len(stack) > MAX_XML_DEPTH:
                return ""
    return ""


def _fallback(text, base_type, depth=0, budget=None):
    budget = budget or _InterpretationBudget()
    if base_type in (50, 64):
        description = _fallback_call_text(text)
        return description or "[通话]", _call_fields(description)
    if base_type in (10000, 10002):
        human = _fallback_field(text, "replacemsg") or _fallback_field(text, "template") or _fallback_field(text, "content")
        human = re.sub(r"\$[\w.-]+\$", "相关内容", human)
        return human or "[系统消息]", {"kind": "system"}
    if base_type == 49:
        title, description = _fallback_field(text, "title"), _fallback_field(text, "des")
        subtype = _integer(_fallback_field(text, "type"))
        fields = {"kind": "app"}
        for key, value in (("app_type", subtype), ("title", title), ("description", description),
                           ("url", _public_url(_fallback_field(text, "url")) if subtype not in (2000, 2001) else "")):
            _put(fields, key, value)
        if subtype == 6:
            fields["kind"] = "file"
            _put(fields, "file_name", title)
            _put(fields, "size", _integer(_fallback_field(text, "totallen")))
            return _join("[文件]" + (" " + title if title else ""), description), fields
        if subtype == 5:
            fields["kind"] = "link"
        if subtype in (33, 36, 44):
            fields["kind"] = "mini_program"
            fields["notice"] = "小程序分享格式暂不能完整解释，已保留标题与摘要。"
            return _join("[小程序]" + (" " + title if title else ""), description), fields
        if subtype == 19:
            fields.update(kind="forward", items=[], total=None, included_count=0,
                          truncated=False, items_status="malformed",
                          notice="转发明细格式暂不能解析，已保留标题与摘要。")
            return _join("[聊天记录]" + (" " + title if title else ""), description), fields
        if subtype == 57:
            fields["kind"] = "quote"
            match = re.search(r"<refermsg(?:\s[^<>]*?)?>", text)
            end = text.find("</refermsg", match.end()) if match else -1
            reference = text[match.end():end] if match and end >= 0 else ""
            quote_type = _integer(_fallback_field(reference, "type"))
            quote_type = quote_type if quote_type is not None else 1
            sender = _fallback_field(reference, "displayname") or _fallback_field(reference, "nickname")
            quoted = _fallback_field(reference, "content")
            if quoted and quote_type != 1:
                node = ET.Element("content")
                node.text = quoted
                quoted = _quoted_record(node, quote_type, depth, budget)["content_text"]
            fields["quote"] = {"sender": sender, "content": quoted, "type": quote_type}
            line = ("引用" + (" " + sender if sender else "") + "：" + quoted) if quoted else "[引用消息]"
            return _join(title, description, line), fields
        return _join(title or "[分享消息]", description), fields
    labels = {2: ("image", "图片"), 3: ("image", "图片"), 34: ("voice", "语音"), 43: ("video", "视频"),
              62: ("video", "视频"), 47: ("emoji", "表情"), 48: ("location", "位置"), 42: ("contact", "名片")}
    kind, label = labels.get(base_type, ("protocol", "消息"))
    return "[" + label + "]", {"kind": kind}


def _parse(content, base_type, depth, budget=None):
    budget = budget or _InterpretationBudget()
    body, suffixes, suffix_status = _source_suffix(content)
    root_name = _head_root(body)
    if root_name == "msgsource" and len(body) <= MAX_XML_CHARS:
        try:
            source = _xml(body)
            if any(child.tag in _SOURCE_FIELDS for child in source):
                return _result("[消息来源信息]", "wechat_xml", "unsupported", {"kind": "protocol"})
        except (ET.ParseError, ValueError):
            if any(re.search(r"<" + name + r"(?:\s|>|/)", _without_literal_regions(body)) for name in _SOURCE_FIELDS):
                return _result("[消息来源信息]", "wechat_xml", "malformed", {"kind": "protocol"})
    compatible = root_name in _ROOTS.get(base_type, ())
    if compatible and root_name == "msg":
        children = {2: {"img"}, 3: {"img"}, 34: {"voicemsg", "voicetrans"},
                    43: {"videomsg"}, 62: {"videomsg"}, 47: {"emoji"},
                    48: {"location"}, 42: {"contact"}, 49: {"appmsg"},
                    50: {"voipmsg", "voip", "VoIPBubbleMsg"},
                    64: {"voipmsg", "voip", "VoIPBubbleMsg"},
                    10000: {"sysmsg", "revokemsg", "sysmsgtemplate", "replacemsg"},
                    10002: {"sysmsg", "revokemsg", "sysmsgtemplate", "replacemsg"}}[base_type]
        try:
            root_probe = _xml(body.lstrip("\ufeff"))
            compatible = any(child.tag in children for child in root_probe)
            if base_type == 42:
                compatible = compatible or any(key in root_probe.attrib for key in ("nickname", "username"))
        except (ET.ParseError, ValueError):
            # CDATA containing a protocol example is not evidence of an envelope.
            visible = _without_literal_regions(body[:MAX_XML_CHARS], comments=True)
            compatible = any(re.search(r"<" + tag + r"(?:\s|>|/)", visible) for tag in children)
            if base_type == 42:
                compatible = compatible or bool(re.match(r'<msg\b[^<>]*\b(?:nickname|username)\s*=', visible))
    if not compatible:
        fields = {"protocol_suffixes": suffixes} if suffixes else {}
        status = suffix_status if suffixes else ("unsupported" if root_name else "ok")
        return _result(body, "wechat_xml" if suffixes else "text", status, fields)
    if len(body) > MAX_XML_CHARS or _has_declarations(body):
        text, fields = _fallback("", base_type)
        status = "malformed"
    else:
        try:
            root = _xml(body.lstrip("\ufeff"))
            if base_type in (10000, 10002):
                text, fields, status = _system(root)
            elif base_type == 49:
                text, fields, status = _app(root, depth, budget)
            elif base_type == 48:
                text, fields, status = _location(root)
            elif base_type == 42:
                text, fields, status = _contact(root)
            elif base_type in (50, 64):
                text, fields, status = _call(root)
            else:
                text, fields, status = _media(root, base_type)
        except (ET.ParseError, ValueError):
            text, fields = _fallback(body, base_type, depth, budget)
            status = "malformed"
    if suffixes:
        fields["protocol_suffixes"] = suffixes
    if suffix_status == "malformed":
        status = "malformed"
    return _result(text, "wechat_xml", status, fields)


def _split_group_sender_prefix(content: str, sender: str | None) -> tuple[str, str]:
    """Split one exact sender protocol line; ordinary body text survives."""
    if not sender:
        return content, ""
    for marker in (":\r\n", ":\n"):
        prefix = sender + marker
        if content.startswith(prefix):
            return content[len(prefix):], sender
    return content, ""


def parse_message_content(content: str, base_type: int, *,
                          group_sender_evidence: str | None = None) -> dict:
    """Return bounded, readable derived content; retain original content upstream."""
    body, prefix = _split_group_sender_prefix(content, group_sender_evidence)
    result = _parse(body, base_type, 0)
    if prefix:
        result["content_fields"]["group_sender_protocol_prefix"] = prefix
    return result
