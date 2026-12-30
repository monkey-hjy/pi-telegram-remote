"""Render untrusted model output into a small allowlist of Telegram 10.5 blocks."""

import re

from .text import clean


class RichFormatError(ValueError):
    """A local validation error raised before any Telegram request is sent."""


def split_units(s, n):
    chunk = []
    units = 0
    for c in s:
        cost = 1 + (ord(c) > 0xFFFF)
        if units + cost > n:
            yield "".join(chunk)
            chunk = []
            units = 0
        chunk.append(c)
        units += cost
    if chunk:
        yield "".join(chunk)


_INLINE_RE = re.compile(
    r"\*\*([^*\n]+)\*\*|`([^`\n]+)`|(?<![\w*])\*(?![\s*])([^*\n]+?)(?<!\s)\*(?![\w*])"
)
# An unmatched '[' must not rescan every following bracket on long model output.
_LINK_RE = re.compile(r"\[([^\[\]\n]+)\]\((https?://[^)\s]+)\)")


def inline(s):
    s = _LINK_RE.sub(r"\1（\2）", s)
    out = []
    start = 0
    for m in _INLINE_RE.finditer(s):
        if m.start() > start:
            out.append(s[start : m.start()])
        kind = "bold" if m[1] else "code" if m[2] else "italic"
        out.append({"type": kind, "text": m[1] or m[2] or m[3]})
        start = m.end()
    if start < len(s):
        out.append(s[start:])
    return out if len(out) > 1 else out[0] if out else ""


def _parts(value):
    return value if isinstance(value, list) else [value] if value else []


_BULLET_RE = re.compile(r"^(\s*)[-*+]\s+(?:\[([ xX])\]\s+)?(.+)$")
_ORDERED_RE = re.compile(r"^(\s*)(\d{1,3})[.)、]\s+(.+)$")
_QUOTE_RE = re.compile(r"^\s*>\s?(.*)$")
_RULE_RE = re.compile(r"^(?:-{3,}|\*{3,}|_{3,})$")


def _list_item(line):
    """把 Markdown 列表行转换为带圆点/序号的富文本片段；非列表行返回 None。"""
    if m := _BULLET_RE.match(line):
        nested = len(m[1].expandtabs(4)) >= 2
        mark = {" ": "☐ ", "x": "☑ ", "X": "☑ "}.get(m[2]) or ("◦ " if nested else "• ")
        return [("    " if nested else "") + mark, *_parts(inline(m[3]))]
    if m := _ORDERED_RE.match(line):
        nested = len(m[1].expandtabs(4)) >= 2
        lead = ["    "] if nested else []
        return [*lead, {"type": "bold", "text": f"{m[2]}."}, " ", *_parts(inline(m[3]))]
    return None


def _list_blocks(items):
    """把连续列表项合并为段落块，超长时按条目切分。"""
    group, size = [], 0
    for parts in items:
        rendered = flat(parts)
        cost = len(rendered.encode())
        if group and size + 1 + cost > 20000:
            yield {"type": "paragraph", "text": group}
            group, size = [], 0
        if cost > 20000:
            for part in split_units(rendered, 6000):
                yield {"type": "paragraph", "text": part}
            continue
        if group:
            group.append("\n")
            size += 1
        group.extend(parts)
        size += cost
    if group:
        yield {"type": "paragraph", "text": group}


def cells(line):
    row = []
    cell = []
    quoted = False
    escaped = False
    for c in line.strip().strip("|"):
        if escaped:
            if c != "|":
                cell.append("\\")
            cell.append(c)
            escaped = False
        elif c == "\\":
            escaped = True
        elif c == "`":
            quoted = not quoted
            cell.append(c)
        elif c == "|" and not quoted:
            row.append("".join(cell).strip())
            cell = []
        else:
            cell.append(c)
    if escaped:
        cell.append("\\")
    return row + ["".join(cell).strip()]


def rich_blocks(text, *, _depth=0):
    if _depth >= 8:
        for part in split_units(clean(text), 7000):
            yield {"type": "paragraph", "text": part}
        return
    lines = clean(text).split("\n")
    i = 0
    paragraph = []

    def flush():
        out = [
            {"type": "paragraph", "text": inline(x)}
            for x in split_units("\n".join(paragraph), 7000)
        ]
        paragraph.clear()
        return out

    while i < len(lines):
        line = lines[i]
        s = line.strip()
        i += 1
        fence = re.fullmatch(r"(`{3,}|~{3,})([\w+.#-]{0,32})", s)
        if fence:
            yield from flush()
            data = []
            while i < len(lines) and not re.fullmatch(
                re.escape(fence[1][0]) + "{" + str(len(fence[1])) + ",}",
                lines[i].strip(),
            ):
                data.append(lines[i])
                i += 1
            if i < len(lines):
                i += 1
            copyable = fence[2].lower() == "copy"
            for j, part in enumerate(split_units("\n".join(data), 7000)):
                pre = {"type": "pre", "text": part}
                if copyable:
                    pre["language"] = "text"
                elif fence[2]:
                    pre["language"] = fence[2]
                if not copyable and (
                    len(data) > 12 or (fence[2] in ("log", "text") and len(part) > 1000)
                ):
                    yield {
                        "type": "details",
                        "summary": f"展开代码或日志 · 第 {j + 1} 段",
                        "blocks": [pre],
                    }
                else:
                    yield pre
        elif (
            "|" in line
            and i < len(lines)
            and "|" in lines[i]
            and all(re.fullmatch(":?-{3,}:?", x) for x in cells(lines[i]))
        ):
            yield from flush()
            head = cells(line)
            i += 1
            rows = []
            while i < len(lines) and "|" in lines[i] and lines[i].strip():
                rows.append(cells(lines[i]))
                i += 1
            if len(head) > 20 or any(
                len(row) != len(head) or sum(len(x.encode()) for x in row) > 9000
                for row in [head, *rows]
            ):
                for row in [head, *rows]:
                    for part in split_units(" · ".join(row), 7000):
                        yield {"type": "paragraph", "text": part}
            else:

                def row(x, header):
                    return [
                        dict(
                            text=inline(v),
                            align="left",
                            valign="top",
                            **({"is_header": True} if header else {}),
                        )
                        for v in x
                    ]

                group = [row(head, True)]
                size = sum(len(x.encode()) for x in head)
                for vals in rows:
                    cost = sum(len(x.encode()) for x in vals)
                    if len(group) >= 36 or (len(group) > 1 and size + cost > 17000):
                        yield {
                            "type": "table",
                            "cells": group,
                            "is_bordered": True,
                            "is_compact": True,
                        }
                        group = [row(head, True)]
                        size = sum(len(x.encode()) for x in head)
                    group.append(row(vals, False))
                    size += cost
                yield {
                    "type": "table",
                    "cells": group,
                    "is_bordered": True,
                    "is_compact": True,
                }
        elif m := re.match(r"^(#{1,6})\s+(.+)$", line):
            yield from flush()
            # 手机端阅读：Markdown 一二级标题降级，避免答复标题比卡片标题更大
            size = min(6, len(m[1]) + 2)
            for part in split_units(m[2].strip().strip("#").strip() or m[2], 7000):
                yield {"type": "heading", "size": size, "text": inline(part)}
        elif _RULE_RE.fullmatch(s):
            yield from flush()
            yield {"type": "divider"}
        elif _QUOTE_RE.match(line):
            yield from flush()
            quoted = [_QUOTE_RE.match(line)[1]]
            while i < len(lines) and _QUOTE_RE.match(lines[i]):
                quoted.append(_QUOTE_RE.match(lines[i])[1])
                i += 1
            for inner in batches(rich_blocks("\n".join(quoted), _depth=_depth + 1)):
                yield {"type": "blockquote", "blocks": inner}
        elif item := _list_item(line):
            yield from flush()
            items = [item]
            while i < len(lines) and (nxt := _list_item(lines[i])):
                items.append(nxt)
                i += 1
            yield from _list_blocks(items)
        elif not s:
            yield from flush()
        else:
            paragraph.append(line)
    yield from flush()


def flat(x):
    if isinstance(x, str):
        return x
    if isinstance(x, list):
        return "".join(map(flat, x))
    return flat(x.get("text", ""))


def plain(block):
    if block["type"] == "divider":
        return "─"
    if block["type"] == "table":
        rows = [[flat(cell["text"]) for cell in row] for row in block["cells"]]
        head = rows[0]
        return "\n".join(
            "；".join(f"{k}：{v}" for k, v in zip(head, row)) for row in rows[1:]
        ) or " · ".join(head)
    if block["type"] == "details":
        return (
            flat(block["summary"]) + "\n" + "\n".join(plain(b) for b in block["blocks"])
        )
    if block["type"] == "blockquote":
        body = "\n".join(plain(b) for b in block["blocks"])
        credit = flat(block["credit"]) if "credit" in block else ""
        return f"{body}\n— {credit}" if credit else body
    return flat(block["text"])


def footprint(block):
    """Count rows, nested blocks and all visible text, including disclosure summaries."""
    kind = block["type"]
    if kind == "table":
        return sum(
            len(flat(c["text"]).encode()) for row in block["cells"] for c in row
        ), 1 + len(block["cells"])
    if kind == "details":
        children = [footprint(b) for b in block["blocks"]]
        return len(flat(block["summary"]).encode()) + sum(
            t for t, _ in children
        ), 1 + sum(c for _, c in children)
    if kind == "blockquote":
        children = [footprint(b) for b in block["blocks"]]
        credit = len(flat(block["credit"]).encode()) if "credit" in block else 0
        return credit + sum(t for t, _ in children), 1 + sum(c for _, c in children)
    return len(flat(block.get("text", "")).encode()), 1


def batches(blocks):
    batch = []
    size = cost = 0
    for b in blocks:
        n, c = footprint(b)
        if batch and (size + n > 24000 or cost + c > 350):
            yield batch
            batch = []
            size = cost = 0
        batch.append(b)
        size += n
        cost += c
    if batch:
        yield batch


def payload(blocks, *, draft=False):
    """Validate the small InputRichMessage subset we actually emit (Bot API 10.5)."""

    def check(ok):
        if not ok:
            raise RichFormatError("不符合 Telegram InputRichMessage 的结构或容量限制。")

    def text(value, depth):
        check(depth <= 16)
        if isinstance(value, str):
            return
        if isinstance(value, list):
            for part in value:
                text(part, depth + 1)
            return
        check(
            isinstance(value, dict)
            and value.get("type") in ("bold", "code", "italic")
            and "text" in value
        )
        text(value["text"], depth + 1)

    def block(b, depth):
        check(depth <= 16 and isinstance(b, dict))
        k = b.get("type")
        if k == "details":
            text(b.get("summary"), depth + 1)
            check(isinstance(b.get("blocks"), list) and b["blocks"])
            for child in b["blocks"]:
                block(child, depth + 1)
        elif k == "blockquote":
            check(isinstance(b.get("blocks"), list) and b["blocks"])
            for child in b["blocks"]:
                block(child, depth + 1)
            if "credit" in b:
                text(b["credit"], depth + 1)
        elif k == "table":
            rows = b.get("cells")
            check(isinstance(rows, list) and bool(rows))
            for row in rows:
                check(isinstance(row, list) and 1 <= len(row) <= 20)
                for cell in row:
                    check(
                        isinstance(cell, dict)
                        and cell.get("align") in ("left", "center", "right")
                        and cell.get("valign") in ("top", "middle", "bottom")
                    )
                    text(cell.get("text"), depth + 1)
        elif k == "divider":
            return
        else:
            check(
                k in ("paragraph", "heading", "pre", "footer")
                or (draft and k == "thinking")
            )
            if k == "heading":
                check(type(b.get("size")) is int and 1 <= b["size"] <= 6)
            if "language" in b:
                check(k == "pre" and isinstance(b["language"], str))
            text(b.get("text"), depth + 1)

    check(isinstance(blocks, list) and 0 < len(blocks) <= 500)
    for b in blocks:
        block(b, 1)
    costs = [footprint(b) for b in blocks]
    check(sum(t for t, _ in costs) <= 32768 and sum(c for _, c in costs) <= 500)
    return {"blocks": blocks, "skip_entity_detection": True}
