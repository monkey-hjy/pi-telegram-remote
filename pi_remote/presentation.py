"""Native Bot API blocks for the bridge's own UI. Labels and model output never become controls."""

from .rich import rich_blocks
from .text import clean


def heading(text, size=2):
    return {"type": "heading", "size": size, "text": clean(text)}


def para(text):
    return {"type": "paragraph", "text": clean(text)}


def bold(text):
    return {"type": "bold", "text": clean(text)}


def details(label, blocks):
    return {"type": "details", "summary": label, "blocks": blocks}


def grid(headers, rows):
    def row(values, header=False):
        return [
            dict(
                text=clean(v),
                align="left",
                valign="top",
                **({"is_header": True} if header else {}),
            )
            for v in values
        ]

    return {
        "type": "table",
        "cells": [row(headers, True), *(row(v) for v in rows)],
        "is_bordered": True,
        "is_compact": True,
    }


def panel_blocks(text):
    # Names, error strings, file paths etc. are literal data, never Markdown/HTML.
    first, sep, rest = clean(text).partition("\n")
    if not sep:
        return [para(first)]
    return [heading(first, 3), *(para(s) for s in rest.strip().split("\n\n") if s)]


def working(title, status, summary, nodes):
    lines = status.split("\n")
    blocks = [heading("进行中 · " + title, 3), para("\n".join(lines[1:]))]
    if summary:
        blocks.append(
            {"type": "paragraph", "text": [bold("思考摘要　"), clean(summary)]}
        )
    if nodes:
        blocks.append(details("最近活动", [para("\n".join(nodes[-4:]))]))
    return blocks


def count(data, key):
    value = data.get(key)
    return f"{value:,}" if type(value) is int else "未上报"


def report(
    *,
    status,
    title,
    project,
    model,
    answer,
    error,
    turns,
    elapsed,
    waited,
    usage,
    session,
):
    # Deliberately has no field for thinking, intermediate output, raw events or tool arguments.
    label = {
        "已完成": "✓ 任务完成",
        "失败": "⚠ 任务失败",
        "已停止": "■ 任务已停止",
    }.get(status, status)
    yield heading(label)
    yield {
        "type": "paragraph",
        "text": [bold(title), "\n", clean(project) + "  ·  " + clean(model)],
    }
    yield {"type": "divider"}
    if error:
        yield para(error)
    if answer:
        if error or status != "已完成":
            yield heading("已生成的公开答复", 4)
        yield from rich_blocks(answer)
    elif not error:
        yield para("本次没有公开答复。")
    yield {"type": "divider"}
    token_label = (
        count(usage, "totalTokens") + " tokens"
        if type(usage.get("totalTokens")) is int
        else "用量未上报"
    )
    yield para(f"用时 {elapsed}　·　{turns} 轮　·　{token_label}")
    yield details(
        "用量与耗时",
        [
            grid(
                ("指标", "数值"),
                [
                    ("本任务 tokens", count(usage, "totalTokens")),
                    ("会话累计 tokens", count(session, "total")),
                    (
                        "输入 / 输出",
                        f"{count(usage, 'input')} / {count(usage, 'output')}",
                    ),
                    (
                        "缓存读 / 写",
                        f"{count(usage, 'cacheRead')} / {count(usage, 'cacheWrite')}",
                    ),
                    ("等待审批", waited),
                ],
            )
        ],
    )


def probe_blocks(stage):
    return [
        heading("Telegram 富消息自检"),
        para(stage),
        {"type": "divider"},
        grid(("字段", "示例"), [("中文", "通过")]),
        {"type": "pre", "language": "python", "text": "ok = 0 < n and a & b"},
        details(
            "点此展开运行详情",
            [grid(("指标", "示例"), [("耗时", "00:03"), ("说明", "此处为示例数据")])],
        ),
    ]
