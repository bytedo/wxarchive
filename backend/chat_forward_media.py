"""Private, bounded association records for attachments inside merged forwards.

Public content fields remain free of protocol XML, hashes and keys. Only items
already included by chat_content are visited, and their index paths identify
the corresponding display card. Association records are never persisted.
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET

import chat_content
from sns_snapshot import check_cancel


_KINDS = {"image": 3, "voice": 34, "video": 43, "emoji": 47, "file": 49}
_DATATYPES = {1: 1, 2: 3, 3: 34, 4: 43, 5: 49, 6: 48, 7: 49,
              8: 49, 17: 49, 19: 49, 22: 49, 37: 47}
_MD5 = re.compile(r"[a-fA-F0-9]{32}")


def _value(node, *names):
    if node is None:
        return ""
    for name in names:
        value = node.attrib.get(name) or node.findtext(name)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _embedded(item, budget):
    if item is None:
        return None, ""
    raw = _value(item, "datadesc", "content")
    if not chat_content._head_root(raw):
        return None, ""
    if len(raw) > budget.xml:
        raise chat_content._NestedLimit("nested media XML budget exhausted")
    budget.xml -= len(raw)
    return chat_content._xml(raw), raw


def _forward_node(node):
    app = chat_content._find(node, "appmsg") if node is not None else None
    if app is not None and _value(app, "type") == "19":
        return app.find("recorditem")
    return None


def _children(node, budget):
    if node is None:
        return []
    root = chat_content._record_root(node, budget)
    listing = root if root.tag == "datalist" else root.find("datalist")
    return (listing if listing is not None else root).findall("dataitem")


def _association(item, fields, kind, budget):
    """Adapt explicit resource evidence, never a human title or outer msg ID."""
    record = {"base_type": _KINDS[kind], "content_fields": {"kind": kind},
              "_forward_media_item": True}
    if item is None:
        return record
    embedded, raw = _embedded(item, budget)
    tag = {"image": "img", "voice": "voicemsg", "video": "videomsg",
           "emoji": "emoji", "file": "appattach"}[kind]
    node = chat_content._find(embedded, tag) if embedded is not None else None
    if node is not None:
        # Existing resolvers retain their own strict reference validation.
        record["content"] = raw
    checksum = _value(item, "fullmd5", "filemd5", "md5")
    valid_checksum = bool(_MD5.fullmatch(checksum))
    if valid_checksum:
        record["content_fields"]["md5"] = checksum.lower()
    filename = _value(item, "filename", "file_name", "datname")
    if filename:
        record["content_fields"]["file_name"] = filename
    elif kind == "file" and valid_checksum and fields.get("file_name"):
        # A title may select an extension after explicit checksum association.
        record["content_fields"]["file_name"] = fields["file_name"]
    thumb = _value(item, "thumbfullmd5", "thumbmd5", "thumb_md5")
    thumbname = _value(item, "thumbfilename", "thumb_file_name")
    if kind in {"image", "emoji"}:
        media = ET.Element(tag)
        for name, value in (("thumbmd5", thumb), ("thumbfilename", thumbname)):
            if value:
                media.set(name, value)
        if node is not None:
            media.attrib.update(node.attrib)
        # A compact private envelope adds forward thumbnail fields while
        # preserving message-bound sticker keys only in this local call.
        record["content"] = ET.tostring(media, encoding="unicode")
    if kind in {"image", "video"}:
        dataid = _value(item, "dataid")
        if _MD5.fullmatch(dataid):
            record["_forward_storage_id"] = dataid.lower()
    if kind == "voice":
        identifier = _value(item, "fromnewmsgid", "srcMsgSvrId", "msgsvrid")
        if re.fullmatch(r"-?[0-9]{1,20}", identifier):
            record["server_id"] = identifier
    return record


def iter_forward_media(record, cancel=None):
    """Yield (index path, resource kind, transient association) in display order."""
    fields = record.get("content_fields")
    if not isinstance(fields, dict) or fields.get("kind") != "forward":
        return
    budget = chat_content._InterpretationBudget()
    content = record.get("content")
    outer = None
    if isinstance(content, str) and len(content) <= chat_content.MAX_XML_CHARS:
        prefix = fields.get("group_sender_protocol_prefix")
        if isinstance(prefix, str):
            for separator in (":\r\n", ":\n"):
                if content.startswith(prefix + separator):
                    content = content[len(prefix + separator):]
                    break
        try:
            content, _, _ = chat_content._source_suffix(content)
            if chat_content._head_root(content) in chat_content._ROOTS[49]:
                outer = _forward_node(chat_content._xml(content.strip()))
        except (ET.ParseError, ValueError):
            pass

    def walk(display, node, path=(), depth=0):
        if depth >= chat_content.MAX_CONTENT_NESTING or budget.items <= 0:
            return
        try:
            raw_items = _children(node, budget)
        except (ET.ParseError, ValueError):
            raw_items = []
        items = display.get("items")
        if not isinstance(items, list):
            return
        for index, child in enumerate(items):
            check_cancel(cancel)
            if budget.items <= 0:
                break
            budget.items -= 1
            if not isinstance(child, dict):
                continue
            child_fields = child.get("content_fields")
            if not isinstance(child_fields, dict):
                continue
            child_path = path + (index,)
            item = raw_items[index] if index < len(raw_items) else None
            if item is not None:
                datatype = chat_content._integer(_value(item, "datatype"))
                if _DATATYPES.get(datatype, 0) != child.get("type"):
                    item = None
            kind = child_fields.get("kind")
            if kind == "forward":
                nested = None
                if item is not None:
                    try:
                        embedded, _ = _embedded(item, budget)
                        nested = _forward_node(embedded)
                        if nested is None:
                            nested = item.find("recordxml")
                        if nested is None:
                            nested = item.find("recorditem")
                    except (ET.ParseError, ValueError):
                        pass
                yield from walk(child_fields, nested, child_path, depth + 1)
            elif kind in _KINDS:
                try:
                    association = _association(item, child_fields, kind, budget)
                except (ET.ParseError, ValueError):
                    association = _association(None, child_fields, kind, budget)
                yield list(child_path), "sticker" if kind == "emoji" else kind, association

    yield from walk(fields, outer)
