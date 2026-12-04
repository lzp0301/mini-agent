"""Recursive sensitive data redactor for audit logs."""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel

REDACTED = "[REDACTED]"

# Non-sensitive LLM accounting keys that happen to contain the word "tokens"
_SAFE_TOKEN_COUNT_KEYS = frozenset(
    {
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "max_tokens",
        "max_total_tokens",
        "input_tokens",
        "output_tokens",
        "cached_tokens",
    }
)

# Substrings that always mark a dictionary key as sensitive (lowercase comparison)
_SENSITIVE_KEY_SUBSTRINGS = (
    "authorization",
    "proxy-authorization",
    "cookie",
    "api_key",
    "apikey",
    "api-key",
    "x-api-key",
    "secret",
    "password",
    "passwd",
    "private_key",
    "private-key",
    "credential",
    "x-subscription-token",
)

# Patterns for redacting inline secrets inside arbitrary strings
_STRING_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # HTTP Authorization / Proxy-Authorization headers (including Bearer/Basic/Token)
    (
        re.compile(
            r"(?i)\b((?:proxy-)?authorization)\s*([:=])\s*(?:bearer\s+|basic\s+|token\s+)?([^\r\n,;\"']+)"
        ),
        rf"\1\2 {REDACTED}",
    ),
    # X-API-Key / X-Api-Key headers (the API-auth credential). Covers the ':' and
    # '=' separators handled by the generic api-key pattern below plus the
    # space-separated and underscore variants ('X-API-Key <value>', 'x_api_key: <v>').
    (
        re.compile(r"(?i)\b(x[_-]?api[_-]?key)\s*([:=]\s*|\s+)([^\r\n,;\"'\s]+)"),
        rf"\1\2{REDACTED}",
    ),
    # Standalone Bearer tokens
    (
        re.compile(r"(?i)\b(bearer)\s+([A-Za-z0-9._~+/=-]{6,})"),
        rf"\1 {REDACTED}",
    ),
    # Cookie / Set-Cookie headers
    (
        re.compile(r"(?i)\b((?:set-)?cookie)\s*([:=])\s*([^\r\n]+)"),
        rf"\1\2 {REDACTED}",
    ),
    # JSON / key=value / key: value secrets
    (
        re.compile(
            r"""(?i)(["']?\b(?:api[_-]?key|apikey|access[_-]?token|refresh[_-]?token|id[_-]?token|auth[_-]?token|bearer[_-]?token|session[_-]?token|token|client[_-]?secret|secret|password|passwd|private[_-]?key)\b["']?\s*[:=]\s*)(["']?)([^"'\s&;,}\r\n]+)(\2)"""
        ),
        rf"\1\2{REDACTED}\4",
    ),
    # Common provider API key prefixes
    (
        re.compile(r"\b(?:sk-(?:ant-|proj-)?[A-Za-z0-9_-]{16,}|tvly-[A-Za-z0-9_-]{12,}|ghp_[A-Za-z0-9]{20,})\b"),
        REDACTED,
    ),
)


def is_sensitive_key(key: str) -> bool:
    """Return True if a dictionary/header key represents a secret or credential."""
    norm = key.strip().lower()
    if not norm or norm in _SAFE_TOKEN_COUNT_KEYS:
        return False

    for sub in _SENSITIVE_KEY_SUBSTRINGS:
        if sub in norm:
            return True

    # Handle "token" carefully so LLM token counters are preserved
    if norm == "token" or norm.endswith(("_token", "-token")) or norm.startswith(("token_", "token-")):
        return True

    return False


def redact_string(text: str) -> str:
    """Mask sensitive values embedded inside a text string."""
    result = text
    for pattern, replacement in _STRING_PATTERNS:
        result = pattern.sub(replacement, result)
    return result


def redact_data(value: Any) -> Any:
    """Recursively redact sensitive keys and inline secret strings."""
    if value is None or isinstance(value, (bool, int, float)):
        return value

    if isinstance(value, str):
        return redact_string(value)

    if isinstance(value, bytes):
        return redact_string(value.decode("utf-8", errors="replace"))

    if isinstance(value, BaseModel):
        return redact_data(value.model_dump(mode="json"))

    if isinstance(value, dict):
        redacted: dict[Any, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if is_sensitive_key(key_str):
                redacted[key_str] = REDACTED
            else:
                redacted[key_str] = redact_data(v)
        return redacted

    if isinstance(value, (list, tuple, set)):
        return [redact_data(item) for item in value]

    return redact_string(str(value))
