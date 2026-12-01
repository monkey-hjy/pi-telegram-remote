"""统一 Agent 后端抽象与 Pi 后端适配，兼容现有 Pi / FakePi 接口与双引擎切换。"""

from dataclasses import dataclass

from .config import Refused

MOBILE_INSTRUCTIONS = (
    "You are working through a Telegram remote interface. Use your configured tools directly to complete requests. "
    "Never report running a command, test, or change that has not actually completed. "
    "Your final reply is read on a phone: start with a one-line conclusion, then use short sections (### headings), "
    "bullet or numbered lists, **bold** for key points, and `code` for paths and commands. "
    "Keep each paragraph to 1-3 sentences and separate blocks with blank lines; avoid dense walls of text. "
    "When giving text the user should copy (commands, paths, configuration, prompts, or ready-to-send wording), "
    "put each independently useful snippet in its own fenced code block. Use the fence language copy for plain text "
    "and the actual language for source code. Keep explanations outside the block; include only the exact content "
    "to copy, without shell prompt prefixes or decorative borders. Preserve its whitespace and never truncate "
    "a snippet to fit a copy button. The Telegram bridge renders these blocks and adds copy controls when supported."
)


@dataclass(frozen=True)
class BackendCapabilities:
    name: str
    label: str
    supports_auto_compaction_toggle: bool = False
    supports_compact_cancel: bool = False
    supports_session_name: bool = True
    supports_steer: bool = True
    supports_account_quota: bool = False
    supports_quota_display: bool = False
    supports_compact: bool = True


PI_CAPABILITIES = BackendCapabilities(
    name="pi",
    label="Pi",
    supports_auto_compaction_toggle=True,
    supports_compact_cancel=True,
    supports_session_name=True,
    supports_steer=True,
    supports_account_quota=False,
    supports_quota_display=False,
    supports_compact=True,
)


CODEX_CAPABILITIES = BackendCapabilities(
    name="codex",
    label="Codex",
    supports_auto_compaction_toggle=False,
    supports_compact_cancel=False,
    supports_session_name=True,
    supports_steer=True,
    supports_account_quota=True,
    supports_quota_display=True,
    supports_compact=True,
)


AGY_CAPABILITIES = BackendCapabilities(
    name="agy",
    label="Agy",
    supports_auto_compaction_toggle=False,
    supports_compact_cancel=False,
    supports_session_name=False,
    supports_steer=False,
    supports_account_quota=True,
    supports_quota_display=True,
    supports_compact=False,
)

BACKEND_LABELS = {"pi": "Pi", "codex": "Codex", "agy": "Agy"}


def backend_label(name: str) -> str:
    return BACKEND_LABELS.get(name, name)


def model_key(m):
    """将模型信息规范化为 (provider, id) 二元组。"""
    if isinstance(m, (list, tuple)) and len(m) == 2:
        return (str(m[0] or ""), str(m[1] or ""))
    if isinstance(m, dict):
        return (str(m.get("provider") or ""), str(m.get("id") or m.get("model") or ""))
    if isinstance(m, str) and m:
        return ("", m)
    return ("", "")


def model_label(m):
    key = model_key(m) if not isinstance(m, tuple) else m
    return " / ".join(filter(None, key)) or "未选择"


class PiBackend:
    """将原生 Pi（或测试用 FakePi）适配为统一的 Backend 接口。"""

    capabilities = PI_CAPABILITIES

    def __init__(self, client):
        self.raw = client

    @property
    def events(self):
        return self.raw.events

    @property
    def dead(self) -> bool:
        return bool(self.raw.dead)

    async def start(self, config, project, sid, file, lease):
        data = await self.raw.start(config, project, sid, file, lease)
        if isinstance(data, dict):
            data.setdefault("backend", "pi")
        return data

    async def get_state(self):
        data = await self.raw.ask("get_state")
        if isinstance(data, dict):
            data.setdefault("backend", "pi")
        return data

    async def get_stats(self):
        return await self.raw.ask("get_session_stats")

    async def get_account_quota(self, *, refresh: bool = True):
        del refresh
        return None

    async def get_available_models(self):
        data = await self.raw.ask("get_available_models")
        models = data.get("models", []) if isinstance(data, dict) else []
        return sorted({model_key(m) for m in models if all(model_key(m))})

    async def get_available_thinking_levels(self):
        data = await self.raw.ask("get_available_thinking_levels")
        levels = data.get("levels", []) if isinstance(data, dict) else []
        return [str(v) for v in levels if isinstance(v, str) and v]

    async def set_model(self, provider, model_id):
        await self.raw.ask("set_model", provider=provider, modelId=model_id)
        info = await self.get_state()
        if model_key(info.get("model")) != (provider, model_id):
            raise Refused("Pi 未确认切换，请刷新模型列表。")
        return info

    async def set_thinking_level(self, level):
        await self.raw.ask("set_thinking_level", level=level)
        info = await self.get_state()
        if info.get("thinkingLevel") != level:
            raise Refused("Pi 未确认推理强度。")
        return info

    async def set_auto_compaction(self, enabled: bool):
        await self.raw.ask("set_auto_compaction", enabled=enabled)
        return await self.get_state()

    async def set_session_name(self, name: str):
        await self.raw.ask("set_session_name", name=name)

    async def start_turn(self, text: str):
        res = await self.raw.ask("prompt", message=text)
        handled = isinstance(res, dict) and res.get("disposition") == "handled"
        return {"handled": handled}

    async def steer(self, text: str):
        await self.raw.ask("steer", message=text)

    async def abort(self):
        await self.raw.ask("abort")

    async def compact(self, instructions: str = "", *, timeout: int = 180):
        kwargs = {"customInstructions": instructions} if instructions else {}
        return await self.raw.ask("compact", timeout=timeout, **kwargs)

    async def get_messages(self):
        data = await self.raw.ask("get_messages")
        return data.get("messages", []) if isinstance(data, dict) else []

    async def handle_ui_request(self, event: dict):
        rid = event.get("id")
        method = event.get("method")
        if not rid or method not in ("input", "confirm", "select", "editor"):
            return
        await self.raw.send(
            {"type": "extension_ui_response", "id": rid, "cancelled": True}
        )

    async def close(self) -> bool:
        return await self.raw.close()
