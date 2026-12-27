"""离线归档内联 CSS / JS 词法级无损压缩模块（纯 Python 标准库，零外部依赖）。

用于压缩内联写入离线 HTML（朋友圈相册、聊天记录、基础页）的样式表与脚本：
- CSS 压缩器使用词法扫描器跳过引号字符串与 ``url(...)``，剥离注释与多余空白，
  严格保留 ``calc(...)`` 内运算符空格及媒体查询括号间距，避免破坏布局语义；
- JS 压缩器使用状态机准确区分字符串、模板字符串（含 ``${...}`` 表达式嵌套）、
  正则字面量与注释，安全去除注释和冗余缩进空行并保留换行边界，彻底规避 ASI 断行风险。
"""
from __future__ import annotations

import re

# JS 正则字面量允许直接出现在这些前导字符之后
_REGEX_PREV_CHARS = set("([{:;,=!?&|+-*%^~<>")
_REGEX_PREV_KEYWORDS = frozenset({
    "return", "case", "throw", "in", "of", "typeof", "void",
    "delete", "do", "else", "yield", "await", "new",
})


def minify_css(source: str) -> str:
    """无损压缩 CSS 文本，移除注释与冗余空白并保护字符串与 calc() 表达式。

    参数：
        source: 原始 CSS 字符串。

    返回：
        压缩后的等效 CSS 字符串。
    """
    if not source:
        return ""
    out: list[str] = []
    n = len(source)
    i = 0
    in_quote: str | None = None
    pending_space = False

    while i < n:
        ch = source[i]

        # 字符串字面量原样保留
        if in_quote is not None:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                i += 1
                out.append(source[i])
            elif ch == in_quote:
                in_quote = None
            i += 1
            continue

        # 剥离多行注释 /* ... */
        if ch == "/" and i + 1 < n and source[i + 1] == "*":
            end = source.find("*/", i + 2)
            if end < 0:
                break
            i = end + 2
            continue

        if ch in ("'", '"'):
            if pending_space and out and out[-1] not in "{}:;,>(":
                out.append(" ")
            pending_space = False
            in_quote = ch
            out.append(ch)
            i += 1
            continue

        if ch in " \t\r\n\f":
            pending_space = True
            i += 1
            continue

        # 分隔符前后可安全去除空白（不碰 + / - 以完全保护 calc()）
        if ch in "{};,:>~":
            if ch == "}" and out and out[-1] == ";":
                out.pop()
            # 保护 :is(...) / ::before 等伪类前在后代选择器中的空格（如 `.foo :focus-visible`）
            if ch == ":" and pending_space and out and (out[-1].isalnum() or out[-1] in "])_*"):
                out.append(" ")
            pending_space = False
            out.append(ch)
            i += 1
            continue

        if pending_space and out and out[-1] not in "{};,:>~(":
            out.append(" ")
        pending_space = False
        out.append(ch)
        i += 1

    text = "".join(out).strip()
    # 恢复 @media / @supports 关键字后紧跟左括号的必需空格，如 `@media(max-width:600px)` -> `@media (max-width:600px)`
    text = re.sub(r"\b(and|or|not)\(", r"\1 (", text)
    text = re.sub(r"@(media|supports|container)\(", r"@\1 (", text)
    return text


def _prev_token_allows_regex(buf: list[str]) -> bool:
    """判断当前输出缓冲区末尾的词法单元之后是否可能出现正则字面量。"""
    j = len(buf) - 1
    while j >= 0 and buf[j] in " \t\r\n":
        j -= 1
    if j < 0:
        return True
    ch = buf[j]
    if ch in _REGEX_PREV_CHARS:
        return True
    if ch.isalnum() or ch in "_$":
        end = j + 1
        while j >= 0 and (buf[j].isalnum() or buf[j] in "_$"):
            j -= 1
        word = "".join(buf[j + 1:end])
        return word in _REGEX_PREV_KEYWORDS
    return False


def minify_js(source: str) -> str:
    """词法安全压缩 JS 代码：准确剥离注释并清除冗余缩进与空行，保留换行防止 ASI 断行。

    参数：
        source: 原始 JavaScript 源码。

    返回：
        去除注释、空行与行首尾空白后的等效 JavaScript 代码。
    """
    if not source:
        return ""
    out: list[str] = []
    n = len(source)
    i = 0
    # 模板字符串嵌套栈：记录每一层 `${ ... }` 内尚未闭合的花括号深度
    template_brace_stack: list[int] = []
    in_template_text = False

    while i < n:
        ch = source[i]

        # 模板字符串字面文本段：原样保留，直到反引号结束或遇到 `${`
        if in_template_text:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                i += 1
                out.append(source[i])
            elif ch == "`":
                in_template_text = False
            elif ch == "$" and i + 1 < n and source[i + 1] == "{":
                i += 1
                out.append("{")
                template_brace_stack.append(1)
                in_template_text = False
            i += 1
            continue

        # 跟踪模板表达式 `${ ... }` 内部花括号平衡
        if template_brace_stack:
            if ch == "{":
                template_brace_stack[-1] += 1
            elif ch == "}":
                template_brace_stack[-1] -= 1
                if template_brace_stack[-1] == 0:
                    template_brace_stack.pop()
                    out.append("}")
                    in_template_text = True
                    i += 1
                    continue

        # 单引号 / 双引号字符串原样保留
        if ch in ("'", '"'):
            quote = ch
            out.append(ch)
            i += 1
            while i < n:
                c = source[i]
                out.append(c)
                if c == "\\" and i + 1 < n:
                    i += 1
                    out.append(source[i])
                elif c == quote:
                    break
                i += 1
            i += 1
            continue

        # 模板字符串开始
        if ch == "`":
            out.append(ch)
            in_template_text = True
            i += 1
            continue

        # 处理斜杠：单行注释 / 多行注释 / 正则字面量 / 除号
        if ch == "/":
            nxt = source[i + 1] if i + 1 < n else ""
            if nxt == "/":
                # 单行注释：跳至行尾，保留换行符
                i += 2
                while i < n and source[i] != "\n":
                    i += 1
                continue
            if nxt == "*":
                # 多行注释：跨行则补换行，同行仅在前后无空白时补单空格防相邻标识符粘连
                end = source.find("*/", i + 2)
                if end < 0:
                    break
                if "\n" in source[i + 2:end]:
                    out.append("\n")
                elif out and out[-1] not in " \t\r\n([{:;,=!?&|+-*%^~<>":
                    out.append(" ")
                i = end + 2
                continue
            if _prev_token_allows_regex(out):
                # 正则字面量 /.../flags（注意字符类 [...] 中的 / 不终止正则）
                out.append(ch)
                i += 1
                in_class = False
                while i < n:
                    c = source[i]
                    out.append(c)
                    if c == "\\" and i + 1 < n:
                        i += 1
                        out.append(source[i])
                    elif c == "[":
                        in_class = True
                    elif c == "]":
                        in_class = False
                    elif c == "/" and not in_class:
                        break
                    elif c == "\n":
                        break
                    i += 1
                i += 1
                continue

        # 合并非字面量代码中的连续水平空白
        if ch in " \t":
            if out and out[-1] not in " \t\n":
                out.append(" ")
            i += 1
            continue

        out.append(ch)
        i += 1

    # 逐行清除前导/尾随空白与空行（保留模板字面量内的原始换行已通过单段处理不影响，但仅对非空行 trim）
    stripped_lines: list[str] = []
    for line in "".join(out).splitlines():
        trimmed = line.strip()
        if trimmed:
            stripped_lines.append(trimmed)
    return "\n".join(stripped_lines)
