"""Safety: allow/deny rules, decider risk scores, privacy shields, confirmations, kill switch."""
from .gate import SafetyGate, Verdict, terminal_confirm
from .killswitch import KillSwitch
from .shield import (
    blocked_window_reason,
    has_prompt_injection,
    is_incognito_window,
    is_sensitive_window,
    is_vault_window,
    redact_secrets,
    sanitize_untrusted,
)

__all__ = [
    "SafetyGate",
    "Verdict",
    "KillSwitch",
    "terminal_confirm",
    "blocked_window_reason",
    "has_prompt_injection",
    "is_incognito_window",
    "is_sensitive_window",
    "is_vault_window",
    "redact_secrets",
    "sanitize_untrusted",
]
