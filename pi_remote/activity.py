"""Normalize public progress. Only counters and fixed status labels survive restart."""

from dataclasses import dataclass, field

from .text import brief

MARKS = {"completed": "✓", "in_progress": "●", "inProgress": "●", "pending": "○"}
STATES = {
    "running": "执行中",
    "inProgress": "执行中",
    "pendingInit": "启动中",
    "completed": "已完成",
    "failed": "失败",
    "errored": "失败",
    "shutdown": "已关闭",
    "stopped": "已停止",
    "killed": "已停止",
    "notFound": "未找到",
    "interrupted": "中断",
}


@dataclass
class Activity:
    plan: list = field(default_factory=list)
    workers: dict = field(default_factory=dict)
    supplement: str = ""

    def steps(self, raw):
        if not isinstance(raw, list) or len(raw) > 200:
            return
        parsed = []
        for item in raw:
            if not isinstance(item, dict):
                return
            label = item.get("step") or item.get("content")
            status = item.get("status")
            if (
                not isinstance(label, str)
                or not label.strip()
                or not isinstance(status, str)
                or status not in MARKS
            ):
                return
            parsed.append((MARKS[status], brief(label, 90)))
        self.plan = parsed

    def worker(self, key, label, state):
        if not isinstance(key, str) or not key or not isinstance(state, str) or state not in STATES:
            return
        if key not in self.workers:
            if len(self.workers) >= 64:
                return
            self.workers[key] = (f"子任务 {len(self.workers) + 1}", "")
        previous = self.workers[key][0]
        self.workers[key] = (
            brief(label, 42) if isinstance(label, str) and label else previous,
            STATES[state],
        )

    def lines(self, *, full=False):
        lines = []
        if self.plan:
            done = sum(mark == "✓" for mark, _ in self.plan)
            lines.append(f"任务计划　{done}/{len(self.plan)}")
            pos = next((i for i, (mark, _) in enumerate(self.plan) if mark == "●"), done)
            start = 0 if full else max(0, min(pos - 1, len(self.plan) - 4))
            steps = self.plan if full else self.plan[start : start + 4]
            lines.extend(f"{mark} {i}. {label}" for i, (mark, label) in enumerate(steps, start + 1))
        if self.workers:
            workers = sorted(self.workers.values(), key=lambda p: p[1] not in ("执行中", "启动中"))
            lines.append(f"子任务　{len(workers)}")
            lines.extend(f"{state} · {name}" for name, state in (workers if full else workers[:3]))
        if self.supplement:
            lines.append("补充指令 · " + self.supplement)
        return lines

    def record(self, milestones, turns, status):
        # Never persist a title, path, command, prompt, reply or native task ID.
        recent = []
        for item in milestones[-24:]:
            kind = item.get("status")
            if kind not in ("running", "error", "done", "ok", "success"):
                continue
            tool = item.get("tool")
            action = {
                "read": "读取",
                "write": "写入",
                "edit": "编辑",
                "bash": "命令",
                "commandExecution": "命令",
                "fileChange": "文件变更",
                "grep": "搜索",
                "find": "查找",
                "webSearch": "检索",
            }.get(tool, "工具")
            result = {"running": "结果未确认", "error": "失败"}.get(kind, "完成")
            recent.append(f"{action} · {result}")
        lines = [f"{status} · {turns} 轮"]
        if self.plan:
            lines.append(f"任务计划　{sum(m == '✓' for m, _ in self.plan)}/{len(self.plan)}")
        if self.workers:
            lines.append("子任务　" + "、".join(s for _, s in self.workers.values()))
        return lines + recent
