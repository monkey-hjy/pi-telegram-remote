from dataclasses import dataclass
from .backend import PI_CAPABILITIES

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
