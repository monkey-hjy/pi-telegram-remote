"""统一 Agent 后端抽象与 Pi 后端适配，兼容现有 Pi / FakePi 接口与双引擎切换。"""

from dataclasses import dataclass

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

CLAUDE_CAPABILITIES = BackendCapabilities(
    name="claude",
    label="Claude",
    supports_auto_compaction_toggle=True,
    supports_compact_cancel=False,
    supports_session_name=True,
    supports_steer=True,
    supports_account_quota=False,
    supports_quota_display=False,
    supports_compact=True,
)

BACKEND_LABELS = {"pi": "Pi", "codex": "Codex", "agy": "Agy", "claude": "Claude"}
