"""Native Bot API blocks for the bridge's own UI. Labels and model output never become controls."""

import re

from .rich import rich_blocks
from .text import (
    clean,
    compact_tokens,
    extract_common_dir,
    format_duration_ms,
    progress_bar,
    short_target,
    short_title,
    strip_dir_prefix,
)

_CD_PREFIX_RE = re.compile(r"^cd\s+[\"']?(?:\./)?([^\"'\s;&|]+)/?[\"']?\s*(?:&&|;)\s*")


def heading(text, size=2):
    return {"type": "heading", "size": size, "text": clean(text)}


def para(text):
    return {"type": "paragraph", "text": clean(text)}


def rich_para(parts):
    return {"type": "paragraph", "text": parts}


def footer(text):
    return {"type": "footer", "text": clean(text)}


def blockquote(blocks, *, credit=None):
    block = {"type": "blockquote", "blocks": blocks}
    if credit:
        block["credit"] = clean(credit)
    return block


def divider():
    return {"type": "divider"}


def bold(text):
    return {"type": "bold", "text": clean(text)}


def italic(text):
    return {"type": "italic", "text": clean(text)}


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
    return [heading(first, 4), *(para(s) for s in rest.strip().split("\n\n") if s)]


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


def _is_key_milestone(item, *, exclude_keys=()):
    """判断节点是否应常驻展示：自动折叠成功只读节点，始终保留失败与关键变更。"""
    if not isinstance(item, dict):
        return bool(str(item).strip())
    key = item.get("key")
    if key and key in exclude_keys and item.get("status") == "running":
        return False
    if item.get("status") == "error":
        return True
    if item.get("readonly"):
        return False
    return bool(item.get("important", True))


def select_key_milestones(items, limit=8, *, exclude_keys=()):
    """按时间顺序挑选需要常驻展示的关键节点（自动折叠成功只读探测，保留失败）。"""
    chosen = [
        item for item in items if _is_key_milestone(item, exclude_keys=exclude_keys)
    ]
    return chosen[-limit:] if len(chosen) > limit else chosen


def _extract_milestone_prefix(items):
    """提取一组结构化节点共享的顶层目录前缀（同时感知文件路径与 `cd <dir> &&` 命令）。"""
    candidates = []
    for item in items:
        if not isinstance(item, dict):
            continue
        target = item.get("target") or ""
        if not target:
            continue
        tool = item.get("tool") or ""
        if tool in ("bash", "powershell"):
            match = _CD_PREFIX_RE.match(target.strip())
            if match:
                candidates.append(match.group(1) + "/_")
        else:
            candidates.append(target)
    return extract_common_dir(candidates)


def _group_milestones(items):
    """将相邻、无显著耗时且成功的同类文件写入/编辑节点合并成一行，减少刷屏。"""
    groups = []
    for item in items:
        if (
            isinstance(item, dict)
            and item.get("status") == "ok"
            and item.get("tool") in ("edit", "write")
            and item.get("target")
            and (item.get("duration_ms") is None or item.get("duration_ms") < 500)
            and groups
            and groups[-1]["kind"] == "merged"
            and groups[-1]["tool"] == item.get("tool")
        ):
            groups[-1]["items"].append(item)
            continue
        if (
            isinstance(item, dict)
            and item.get("status") == "ok"
            and item.get("tool") in ("edit", "write")
            and item.get("target")
            and (item.get("duration_ms") is None or item.get("duration_ms") < 500)
        ):
            groups.append(
                {
                    "kind": "merged",
                    "tool": item.get("tool"),
                    "action": item.get("action") or "编辑",
                    "items": [item],
                }
            )
        else:
            groups.append({"kind": "single", "item": item})
    return groups


def _format_milestone_parts(items, *, heading_label, prefix=""):
    """把关键节点列表渲染为带行内 code 高亮与公共前缀精简的富文本片段。"""
    if not items:
        return []
    parts = []
    if heading_label:
        parts.append(bold(heading_label))
        if prefix:
            parts.append(clean(f" ({prefix})"))
    elif prefix:
        parts.extend(["目录 ", code(prefix)])
    groups = _group_milestones(items)
    for group in groups:
        if parts:
            parts.append("\n")
        if group["kind"] == "merged":
            action = clean(group["action"])
            seen = []
            for entry in group["items"]:
                trimmed = strip_dir_prefix(entry["target"], prefix)
                short = short_target(trimmed, 38)
                if short not in seen:
                    seen.append(short)
            parts.append(f"✓ {action} ")
            shown = seen[:3]
            for idx, target_text in enumerate(shown):
                if idx > 0:
                    parts.append("、")
                parts.append(code(target_text))
            if len(seen) > 3:
                parts.append(f" 等 {len(seen)} 个文件")
            continue

        item = group["item"]
        if not isinstance(item, dict) or not item.get("action"):
            text = (
                item.get("display") or item.get("text") or ""
                if isinstance(item, dict)
                else str(item)
            )
            parts.append(clean(text))
            continue

        status = item.get("status") or "info"
        mark = {"ok": "✓", "error": "✕", "running": "●"}.get(status, "•")
        action = clean(item.get("action") or "")
        target = item.get("target") or ""
        is_cmd = item.get("tool") in ("bash", "powershell")
        dur_ms = item.get("duration_ms")
        show_dur = type(dur_ms) in (int, float) and dur_ms >= 500
        dur_text = format_duration_ms(dur_ms) if show_dur else ""

        parts.append(f"{mark} {action}")
        if target:
            trimmed = strip_dir_prefix(target, prefix, is_cmd=is_cmd)
            parts.append(" ")
            parts.append(code(short_target(trimmed, 42)))
        if status == "error":
            parts.append(f" · {dur_text} · 失败" if dur_text else " · 失败")
        elif dur_text:
            parts.append(f" · {dur_text}")
    return parts


def _build_milestones_blocks(
    milestones,
    *,
    live=True,
    limit=4,
    exclude_keys=(),
    title_label="最近关键动态",
    with_leading_divider=True,
):
    """生成方案 A 的关键动态区 + 只读/历史折叠抽屉。"""
    all_lines = _milestone_lines(milestones)
    if not all_lines:
        return []

    key_items = select_key_milestones(
        milestones, limit=limit, exclude_keys=exclude_keys
    )
    readonly_hidden = sum(
        1
        for item in milestones
        if isinstance(item, dict)
        and item.get("readonly")
        and item.get("status") != "error"
    )
    blocks = []

    total_count = len(all_lines)
    visible_source_count = len(key_items)
    has_folded = total_count > visible_source_count or readonly_hidden > 0

    if with_leading_divider and (key_items or (not live and has_folded)):
        blocks.append(divider())

    if key_items:
        prefix = _extract_milestone_prefix(key_items)
        if live:
            parts = _format_milestone_parts(
                key_items, heading_label=title_label, prefix=prefix
            )
            blocks.append(rich_para(parts))
        else:
            # 完成报告：重要节点默认折叠，点击后展开
            parts = _format_milestone_parts(key_items, heading_label="", prefix=prefix)
            blocks.append(details(f"📌 {title_label}", [rich_para(parts)]))

    if has_folded:
        if live:
            if not key_items and readonly_hidden == total_count:
                summary_label = f"查看全部 {total_count} 条只读记录"
            elif readonly_hidden > 0:
                summary_label = f"查看全部 {total_count} 条节点（含更早与只读扫描）"
            else:
                summary_label = f"查看全部 {total_count} 条节点"
        else:
            summary_label = f"🗂 展开全部 {total_count} 条执行记录"
        blocks.append(details(summary_label, [para("\n".join(all_lines))]))
    return blocks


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
    stopping=False,
    active_tool=None,
    active_keys=(),
    backend_label="Pi",
):
    """渲染方案 A（呼吸卡片风）运行中临时状态卡：单行短标题、细线进度、引用块进展、只读自动折叠。"""
    prefix_icon = "⏹ 正在停止 · " if stopping else "🟢 进行中 · "
    blocks = [heading(prefix_icon + short_title(title, 24), 4)]
    if meta:
        blocks.append(footer(meta))

    # 预先提取当前关键动态的公共目录，便于顶部正在运行的命令/路径同步去除冗余前缀
    key_preview = select_key_milestones(
        milestones, limit=4, exclude_keys=active_keys
    )
    common_prefix = _extract_milestone_prefix(key_preview)

    # 当前阶段 + 细线进度条（紧凑合块，避免零碎空行）
    status_parts = []
    if not stopping and isinstance(active_tool, tuple) and len(active_tool) == 2:
        act_label, act_target = active_tool
        status_parts.append(f"▸ 正在{clean(act_label)}")
        if act_target:
            trimmed_active = strip_dir_prefix(
                act_target, common_prefix, is_cmd=(act_label == "运行")
            )
            status_parts.append(" ")
            status_parts.append(code(short_target(trimmed_active, 44)))
    else:
        status_parts.append(f"▸ {clean(phase)}")

    if progress:
        _, done, total, active_count = progress
        bar, pct = progress_bar(done, total, width=10, active=active_count > 0)
        if bar:
            status_parts.extend(
                [
                    "\n",
                    code(bar),
                    " ",
                    bold(f"{pct}%"),
                    clean(f" ({done}/{total})"),
                ]
            )
            if active_count > 1 and done < total:
                status_parts.append(clean(f" · 并行 {active_count}"))
    blocks.append(rich_para(status_parts))

    if summary:
        blocks.append(blockquote([rich_para([bold("思考摘要"), "\n", clean(summary)])]))
    if public_update:
        blocks.append(
            blockquote(
                [rich_para([bold(f"{clean(backend_label)} 进展"), "\n", clean(public_update)])]
            )
        )

    blocks.extend(
        _build_milestones_blocks(
            milestones,
            live=True,
            limit=4,
            exclude_keys=active_keys,
            title_label="最近关键动态",
            with_leading_divider=True,
        )
    )

    if stats_line:
        blocks.append(footer(stats_line))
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
    backend_label="Pi",
    quota=None,
):
    """控制台主面板富消息（统一呼吸卡片风）。"""
    state_badge = (
        f"🟢 {run_state}"
        if run_state == "空闲"
        else f"🗜 {run_state}"
        if "压缩" in run_state
        else f"🔵 {short_target(run_state, 28)}"
    )
    blocks = [
        heading(f"{clean(backend_label)} 控制台 · {project}", 4),
        footer(f"{short_title(name, 26)} · {state_badge}"),
        rich_para(
            [
                bold("模型 "),
                code(model),
                "\n",
                bold("推理 "),
                clean(thinking),
                f" · 直接执行（{clean(backend_label)} 原生权限）",
            ]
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
                    bold("上下文 "),
                    code(ctx["bar"]),
                    clean(f" {ctx['compact_line']}{auto_tag}"),
                ]
            )
        )
    else:
        blocks.append(footer("上下文：未连接或暂无用量（发消息后自动显示）"))

    if isinstance(quota, dict) and quota.get("compact_line"):
        blocks.append(
            rich_para([bold("额度 "), clean(quota["compact_line"])])
        )

    node_lines = _milestone_lines(recent_nodes)
    if node_lines:
        blocks.append(divider())
        blocks.append(
            rich_para([bold("最近关键节点"), "\n", "\n".join(node_lines[-4:])])
        )
    if note:
        blocks.append(blockquote([para(note)]))
    if deferred:
        blocks.append(footer("提示：有设置将在下个任务生效。"))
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
    quota=None,
    compact_hint="发送 /compact 或 /compact <保留重点> 可主动压缩上下文。",
):
    """上下文用量详情面板（统一呼吸卡片风）。"""
    blocks = [
        heading(f"上下文用量 · {project}", 4),
        footer(f"{short_title(name, 26)} · {model}"),
    ]
    if ctx:
        blocks.append(
            rich_para(
                [bold("当前占用 "), code(ctx["bar"]), clean(" " + ctx["detail_line"])]
            )
        )
        if ctx.get("high") and compact_hint:
            blocks.append(
                blockquote(
                    [para("提醒：上下文占用已超过 80%，建议发送 /compact 压缩以释放空间。")]
                )
            )
    else:
        blocks.append(footer("当前模型未上报上下文窗口大小，或尚未开始对话。"))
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
    if isinstance(quota, dict) and quota.get("rows"):
        rows.extend(quota["rows"])
    blocks.append(grid(("指标", "数值"), rows))
    if note:
        blocks.append(blockquote([para(note)]))
    if compact_hint:
        blocks.append(footer(compact_hint))
    return blocks


def quota_panel_blocks(*, project, backend_label, quota):
    """Codex / Agy 账户额度详情面板（5h / 周额度 / Credits 余额）。"""
    blocks = [heading(f"{clean(backend_label)} 账户额度 · {project}", 4)]
    if not isinstance(quota, dict):
        blocks.append(footer(f"暂无额度信息，请先连接 {clean(backend_label)} 会话或点击刷新。"))
        return blocks
    if quota.get("error") and not quota.get("rows"):
        blocks.append(blockquote([para(quota["error"])]))
        return blocks
    meta = []
    if quota.get("plan"):
        meta.append(f"套餐 {quota['plan']}")
    if quota.get("ordinary_allowed") is False:
        meta.append("普通额度已达上限")
    elif quota.get("ordinary_allowed") is True:
        meta.append("额度正常")
    if meta:
        blocks.append(footer(" · ".join(meta)))
    rows = quota.get("rows") or []
    if rows:
        blocks.append(grid(("窗口", "剩余与重置"), rows))
    else:
        blocks.append(footer("服务端未返回可用额度窗口。"))
    return blocks


def compact_card_blocks(*, project, phase, elapsed, ctx=None, instructions=""):
    """上下文压缩进行中的临时卡片（统一呼吸卡片风）。"""
    blocks = [
        heading("🗜 正在压缩上下文", 4),
        footer(f"{project} · 已用 {elapsed}"),
        rich_para([clean(f"▸ {phase or '正在整理会话并生成摘要'}")]),
    ]
    if ctx:
        blocks.append(
            rich_para(
                [bold("当前上下文 "), code(ctx["bar"]), clean(" " + ctx["compact_line"])]
            )
        )
    if instructions:
        blocks.append(
            blockquote([rich_para([bold("保留重点"), "\n", clean(instructions)])])
        )
    return blocks


def nodes_panel_blocks(*, project, name, nodes):
    """会话节点查看面板（统一呼吸卡片风）。"""
    blocks = [
        heading(f"会话节点 · {project}", 4),
        footer(short_title(name, 30)),
    ]
    lines = _milestone_lines(nodes)
    if lines:
        blocks.append(para("\n".join(lines)))
    else:
        blocks.append(footer("暂无记录。"))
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
    """手动压缩上下文完成后的正式留存卡片（统一呼吸卡片风）。"""
    yield heading("🗜 上下文已压缩", 4)
    yield footer(f"{short_title(title, 26)} · {project} · {model}")
    yield divider()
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
    lines = [f"压缩前：{before_txt}", f"压缩后：{after_txt}{saved_txt}"]
    if instructions:
        lines.append(f"压缩指令：{instructions}")
    yield para("\n".join(lines))
    if ctx:
        yield rich_para(
            [bold("当前上下文 "), code(ctx["bar"]), clean(" " + ctx["compact_line"])]
        )
    if summary and summary.strip():
        summary_blocks = list(rich_blocks(clean(summary)[:3500]))
        if summary_blocks:
            yield details("压缩摘要预览", summary_blocks)
    yield footer(f"耗时 {elapsed}")


def count(data, key):
    value = data.get(key)
    return f"{value:,}" if type(value) is int else "未上报"


def quota_footer_lines(quota, *, fallback="5h 未上报 · 周 未上报"):
    """将剩余额度格式化为一条或多条独立底部行，避免多组额度挤在同一行。"""
    if isinstance(quota, dict):
        lines = [clean(x) for x in (quota.get("compact_lines") or ()) if clean(x)]
        if lines:
            return [f"额度 {line}" for line in lines]
        line = clean(quota.get("compact_line") or "")
        if line:
            return [f"额度 {line}"]
    return [f"额度 {fallback}"]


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
    quota=None,
    show_quota=False,
    completed_label="✓ 任务完成",
    supports_compact=True,
):
    # 严禁输出模型内部思考、公开思考摘要或未脱敏密钥；仅保留可观察事实与重要执行节点。
    label = {
        "已完成": completed_label,
        "失败": "⚠ 任务失败",
        "已停止": "■ 任务已停止",
    }.get(status, status)
    yield heading(label, 4)
    meta_parts = [clean(project)]
    if model:
        meta_parts.append(clean(model))
    meta_parts.extend([f"{turns} 轮", elapsed])
    yield rich_para([bold(short_title(title, 34))])
    yield footer(" · ".join(meta_parts))
    yield divider()
    if error:
        yield blockquote([rich_para([bold("错误原因"), "\n", clean(error)])])
    if answer:
        if error or status != "已完成":
            yield heading("已生成的公开答复", 4)
        yield from rich_blocks(answer)
    elif not error:
        yield footer("本次没有公开答复。")

    all_lines = _milestone_lines(milestones)
    if all_lines:
        yield from _build_milestones_blocks(
            milestones,
            live=False,
            limit=8,
            title_label=f"重要节点（共 {len(all_lines)} 步）",
            with_leading_divider=True,
        )

    yield divider()
    total_tokens = usage.get("totalTokens")
    token_label = (
        f"{compact_tokens(total_tokens)} tokens"
        if type(total_tokens) is int
        else "用量未上报"
    )
    summary_lines = [" · ".join([f"用时 {elapsed}", f"{turns} 轮", token_label])]
    if ctx:
        summary_lines.append(f"上下文 {ctx['compact_line']}")
    if show_quota:
        summary_lines.extend(quota_footer_lines(quota))
    yield footer("\n".join(summary_lines))
    if supports_compact and ctx and ctx.get("high"):
        yield blockquote(
            [para(f"提醒：当前上下文占用 {ctx['percent_text']}，可发送 /compact 压缩。")]
        )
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
    if show_quota:
        if isinstance(quota, dict) and quota.get("rows"):
            rows.extend(quota["rows"])
        else:
            rows.extend([("5h 额度", "未上报"), ("周额度", "未上报")])
    if waited and waited != "00:00":
        rows.append(("等待审批", waited))
    yield details("用量与耗时", [grid(("指标", "数值"), rows)])


def probe_blocks(stage):
    return [
        heading("Telegram 富消息自检"),
        para(stage),
        divider(),
        grid(("字段", "示例"), [("中文", "通过")]),
        {"type": "pre", "language": "python", "text": "ok = 0 < n and a & b"},
        details(
            "点此展开运行详情",
            [grid(("指标", "示例"), [("耗时", "00:03"), ("说明", "此处为示例数据")])],
        ),
    ]
