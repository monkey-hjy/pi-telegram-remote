"""Native Bot API blocks for the bridge's own UI. Labels and model output never become controls."""

from .rich import rich_blocks
from .text import clean, compact_tokens, progress_bar


def heading(text, size=2):
    return {"type": "heading", "size": size, "text": clean(text)}


def para(text):
    return {"type": "paragraph", "text": clean(text)}


def rich_para(parts):
    return {"type": "paragraph", "text": parts}


def bold(text):
    return {"type": "bold", "text": clean(text)}


def code(text):
    return {"type": "code", "text": clean(text)}


def details(label, blocks):
    return {"type": "details", "summary": clean(label), "blocks": blocks}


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


def _milestone_lines(items):
    lines = []
    for item in items:
        if isinstance(item, dict):
            line = item.get("display") or item.get("text") or ""
        else:
            line = str(item)
        if line:
            lines.append(clean(line))
    return lines


def select_key_milestones(items, limit=10):
    """按时间顺序挑选最重要、最具可读性的会话节点，保证常驻展示既清晰又不刷屏。"""
    if len(items) <= limit:
        return list(items)
    important_idx = [
        i
        for i, item in enumerate(items)
        if isinstance(item, dict) and item.get("important", True)
    ]
    if len(important_idx) >= limit:
        chosen = important_idx[-limit:]
    else:
        chosen_set = set(important_idx)
        for i in range(len(items) - 1, -1, -1):
            if len(chosen_set) >= limit:
                break
            chosen_set.add(i)
        chosen = sorted(chosen_set)
    return [items[i] for i in chosen]


def working(
    title,
    meta,
    phase,
    stats_line,
    *,
    progress=None,
    summary="",
    public_update="",
    milestones=(),
):
    """渲染运行中的临时状态卡：进度条独立成行，重要执行节点直接常驻可见。"""
    blocks = [heading("进行中 · " + title, 3)]
    blocks.append(para(meta))
    blocks.append(rich_para([bold("当前阶段　"), clean(phase)]))
    if progress:
        label, done, total, active_count = progress
        bar, pct = progress_bar(done, total, width=10, active=active_count > 0)
        if bar:
            suffix = f" {pct}% ({done}/{total})"
            if active_count > 0 and done < total:
                suffix += f" · 进行中 {active_count}"
            blocks.append(
                rich_para([bold(f"{label}　"), code(bar), clean(suffix)])
            )
    blocks.append(para(stats_line))
    if summary:
        blocks.append(rich_para([bold("思考摘要　"), clean(summary)]))
    if public_update:
        blocks.append(rich_para([bold("Pi 进展　"), clean(public_update)]))
    lines = _milestone_lines(milestones)
    if lines:
        recent = lines[-8:]
        blocks.append(
            rich_para([bold("重要节点"), "\n", "\n".join(recent)])
        )
        if len(lines) > 8:
            earlier = lines[:-8]
            blocks.append(
                details(f"查看更早 {len(earlier)} 条节点", [para("\n".join(earlier))])
            )
    return blocks


def home_blocks(
    *,
    project,
    name,
    run_state,
    model,
    thinking,
    ctx=None,
    auto_compact=None,
    deferred=False,
    recent_nodes=(),
    note="",
):
    """控制台主面板富消息，常驻展示上下文用量与最近关键节点。"""
    blocks = [
        heading(f"Pi 控制台　·　{project}", 3),
        para(
            f"{name}　｜　{run_state}\n"
            f"模型：{model}\n"
            f"推理：{thinking}　｜　直接执行（Pi 原生权限）"
        ),
    ]
    if ctx:
        auto_tag = (
            " · 自动压缩开"
            if auto_compact is True
            else " · 自动压缩关"
            if auto_compact is False
            else ""
        )
        blocks.append(
            rich_para(
                [
                    bold("上下文　"),
                    code(ctx["bar"]),
                    clean(f" {ctx['compact_line']}{auto_tag}"),
                ]
            )
        )
    else:
        blocks.append(para("上下文：未连接或暂无用量（发消息后自动显示）"))
    node_lines = _milestone_lines(recent_nodes)
    if node_lines:
        blocks.append(
            rich_para([bold("最近关键节点"), "\n", "\n".join(node_lines[-4:])])
        )
    if deferred:
        blocks.append(para("提示：有设置将在下个任务生效。"))
    if note:
        blocks.append(para(note))
    return blocks


def context_panel_blocks(
    *,
    project,
    name,
    model,
    ctx,
    auto_compact,
    session_tokens,
    message_count=None,
    note="",
):
    """上下文用量详情面板（用于 /context 或控制台上下文入口）。"""
    blocks = [heading(f"上下文用量　·　{project}", 3)]
    blocks.append(para(f"{name}\n模型：{model}"))
    if ctx:
        blocks.append(
            rich_para([bold("当前占用　"), code(ctx["bar"]), clean(" " + ctx["detail_line"])])
        )
        if ctx.get("high"):
            blocks.append(para("提醒：上下文占用已超过 80%，建议发送 /compact 压缩以释放空间。"))
    else:
        blocks.append(para("当前模型未上报上下文窗口大小，或尚未开始对话。"))
    rows = [
        (
            "自动压缩",
            "已开启" if auto_compact is True else "已关闭" if auto_compact is False else "未知",
        ),
        ("会话累计 tokens", count(session_tokens, "total")),
        (
            "累计输入 / 输出",
            f"{count(session_tokens, 'input')} / {count(session_tokens, 'output')}",
        ),
        (
            "累计缓存读 / 写",
            f"{count(session_tokens, 'cacheRead')} / {count(session_tokens, 'cacheWrite')}",
        ),
    ]
    if type(message_count) is int:
        rows.append(("消息数", str(message_count)))
    blocks.append(grid(("指标", "数值"), rows))
    blocks.append(para("提示：可随时发送 /compact 或 /compact <保留重点> 主动压缩上下文。"))
    if note:
        blocks.append(para(note))
    return blocks


def compaction_report(
    *,
    project,
    title,
    model,
    tokens_before,
    tokens_after,
    elapsed,
    ctx=None,
    summary="",
    instructions="",
):
    """手动压缩上下文完成后的正式留存卡片。"""
    yield heading("🗜 上下文已压缩")
    yield rich_para([bold(title), "\n", clean(project) + "  ·  " + clean(model)])
    yield {"type": "divider"}
    before_txt = (
        f"{tokens_before:,} ({compact_tokens(tokens_before)})"
        if type(tokens_before) is int
        else "未上报"
    )
    after_txt = (
        f"~{tokens_after:,} (~{compact_tokens(tokens_after)})"
        if type(tokens_after) is int
        else "待下轮更新"
    )
    saved_txt = ""
    if (
        type(tokens_before) is int
        and tokens_before > 0
        and type(tokens_after) is int
        and tokens_after >= 0
    ):
        ratio = max(0, int(round((tokens_before - tokens_after) * 100 / tokens_before)))
        saved_txt = f"（约减少 {ratio}%）"
    lines = [f"压缩前：{before_txt}", f"压缩后：{after_txt}{saved_txt}", f"耗时：{elapsed}"]
    if instructions:
        lines.append(f"压缩指令：{instructions}")
    yield para("\n".join(lines))
    if ctx:
        yield rich_para([bold("当前上下文　"), code(ctx["bar"]), clean(" " + ctx["compact_line"])])
    if summary and summary.strip():
        summary_blocks = list(rich_blocks(summary[:3500]))
        if summary_blocks:
            yield details("压缩摘要预览", summary_blocks)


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
    milestones=(),
    ctx=None,
):
    # 严禁输出模型内部思考、公开思考摘要或未脱敏密钥；仅保留可观察事实与重要执行节点。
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
    all_lines = _milestone_lines(milestones)
    if all_lines:
        yield {"type": "divider"}
        key_lines = _milestone_lines(select_key_milestones(milestones, limit=10))
        yield rich_para([bold(f"重要节点（共 {len(all_lines)} 步）"), "\n", "\n".join(key_lines)])
        if len(all_lines) > len(key_lines):
            yield details(
                f"展开全部 {len(all_lines)} 条执行记录",
                [para("\n".join(all_lines))],
            )
    yield {"type": "divider"}
    token_label = (
        count(usage, "totalTokens") + " tokens"
        if type(usage.get("totalTokens")) is int
        else "用量未上报"
    )
    summary_line = f"用时 {elapsed}　·　{turns} 轮　·　{token_label}"
    if ctx:
        summary_line += f"　·　上下文 {ctx['compact_line']}"
    yield para(summary_line)
    if ctx and ctx.get("high"):
        yield para(f"提醒：当前上下文占用 {ctx['percent_text']}，可发送 /compact 压缩。")
    rows = [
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
    ]
    if ctx:
        rows.append(("上下文用量", ctx["detail_line"]))
    if waited and waited != "00:00":
        rows.append(("等待审批", waited))
    yield details("用量与耗时", [grid(("指标", "数值"), rows)])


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
