"""Bounded, offline extraction of an exact quoted-message identity.

Only a type-57 app-message envelope's direct refermsg.svrid is consulted.
The identities returned here are private lookup keys, never public response
fields. Reading/display derivation remains independent of cache navigation.
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET


MAX_QUOTE_XML_CHARS = 512 * 1024
MAX_QUOTE_RECORD_CHARS = 8 * 1024 * 1024
MAX_QUOTE_XML_NODES = 4096
MAX_QUOTE_XML_DEPTH = 64
_DECLARATION = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.I)
_LITERAL = re.compile(r"<!\[CDATA\[|<!--")
_ENTITY = re.compile(r"&(?:amp|lt|gt|quot|apos|#\d{1,7}|#x[0-9a-fA-F]{1,6});")
_XML_HEADER = re.compile(r"\A<\?xml\s[^?]*\?>\s*")


class _BoundedTree(ET.TreeBuilder):
    def __init__(self):
        super().__init__()
        self.nodes = self.depth = 0

    def start(self, tag, attrs):
        self.nodes += 1
        self.depth += 1
        if self.nodes > MAX_QUOTE_XML_NODES or self.depth > MAX_QUOTE_XML_DEPTH:
            raise ValueError("quote XML structure limit")
        return super().start(tag, attrs)

    def end(self, tag):
        node = super().end(tag)
        self.depth -= 1
        return node

    def doctype(self, name, pubid, system):
        raise ValueError("quote XML declarations are unsupported")


def _has_declarations(text):
    position = 0
    while position < len(text):
        literal = _LITERAL.search(text, position)
        end = literal.start() if literal else len(text)
        if _DECLARATION.search(text, position, end):
            return True
        if literal is None:
            return False
        close = "]]>" if literal[0] == "<![CDATA[" else "-->"
        end = text.find(close, literal.end())
        if end < 0:
            return False  # The XML parser rejects the unfinished literal.
        position = end + len(close)
    return False


def _unescape_xml(text):
    def replace(match):
        value = match[0][1:-1]
        if not value.startswith("#"):
            return {"amp": "&", "lt": "<", "gt": ">", "quot": '"', "apos": "'"}[value]
        number = int(value[2:], 16) if value.startswith("#x") else int(value[1:])
        if number in (9, 10, 13) or 0x20 <= number <= 0xD7FF or 0xE000 <= number <= 0xFFFD or 0x10000 <= number <= 0x10FFFF:
            return chr(number)
        return match[0]
    return _ENTITY.sub(replace, text)


def _server_identities(text):
    """Normalize decimal 64-bit identities without float/JavaScript rounding.

    SQLite source shards can store the signed representation of an unsigned
    protocol ID. Both representations are exact lookup keys for the same bits;
    the caller rejects ambiguity if a cache contains both as separate records.
    """
    if not isinstance(text, str):
        return ()
    text = text.strip()
    if len(text) > 21 or re.fullmatch(r"-?[0-9]{1,20}", text) is None:
        return ()
    number = int(text)
    if number == 0 or not -(2 ** 63) <= number <= 2 ** 64 - 1:
        return ()
    identities = [str(number)]
    if number < 0:
        identities.append(str(number + 2 ** 64))
    elif number > 2 ** 63 - 1:
        identities.append(str(number - 2 ** 64))
    return tuple(identities)


def quote_identities(record, *, conversation_username=""):
    """Return (private exact lookup keys, safe user-facing failure reason)."""
    if not isinstance(record, dict) or record.get("base_type") != 49 or record.get("parse_status") == "error":
        return (), "这条消息没有可定位的引用原消息。"
    text = record.get("content")
    if not isinstance(text, str) or not text:
        return (), "这条引用消息没有可读取的原始内容。"
    if len(text) > MAX_QUOTE_XML_CHARS:
        return (), "引用消息内容超过定位读取上限。"
    sender = record.get("sender_username")
    if conversation_username.endswith("@chatroom") and isinstance(sender, str) and sender:
        for marker in (":\r\n", ":\n"):
            if text.startswith(sender + marker):
                text = text[len(sender) + len(marker):]
                break
    text = text.lstrip("\ufeff \t\r\n")
    # Unwrap at most two complete XML escaping layers; quoted body text inside
    # an already structured envelope is never reinterpreted as protocol XML.
    for _ in range(2):
        if text.startswith("<"):
            break
        decoded = _unescape_xml(text)
        if decoded == text:
            break
        text = decoded.lstrip("\ufeff \t\r\n")
    if not text.startswith("<"):
        return (), "这条消息没有可定位的引用原消息。"
    if _has_declarations(text):
        return (), "引用消息的原始内容格式暂不支持定位。"
    text = _XML_HEADER.sub("", text, count=1)
    try:
        wrapper = ET.fromstring("<quote-navigation>" + text + "</quote-navigation>",
                                parser=ET.XMLParser(target=_BoundedTree()))
    except (ET.ParseError, ValueError, RecursionError):
        return (), "引用消息的原始内容不完整或超过定位解析上限。"
    children = list(wrapper)
    if (not children or len(children) > 2 or (wrapper.text or "").strip()
            or any((child.tail or "").strip() for child in children)
            or (len(children) == 2 and children[1].tag != "msgsource")):
        return (), "这条消息没有可定位的引用原消息。"
    root = children[0]
    if root.tag == "appmsg":
        app = root
    elif root.tag == "msg" and len(root.findall("appmsg")) == 1:
        app = root.find("appmsg")
    else:
        return (), "这条消息没有可定位的引用原消息。"
    # A refermsg field alone is not sufficient evidence of a quote. Require
    # one direct scalar subtype; nested/duplicate fields must not override it.
    types = app.findall("type")
    if len(types) != 1 or len(types[0]) or (types[0].text or "").strip() != "57":
        return (), "这条消息没有可定位的引用原消息。"
    references = app.findall("refermsg")
    if len(references) != 1:
        return (), "这条消息没有唯一可定位的引用原消息。"
    ids = references[0].findall("svrid")
    if len(ids) != 1 or len(ids[0]):
        return (), "这条引用消息没有记录有效的原消息编号。"
    identities = _server_identities(ids[0].text)
    if not identities:
        return (), "这条引用消息没有记录有效的原消息编号。"
    return identities, ""
