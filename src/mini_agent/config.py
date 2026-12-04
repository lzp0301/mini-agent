"""Configuration schema and YAML loader for mini-agent."""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

logger = logging.getLogger(__name__)

_ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-(.*?))?\}")
_ENV_KEY_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class ProviderConfig(BaseModel):
    type: Literal["openai_compatible", "anthropic"]
    model: str
    base_url: str | None = None
    api_key_env: str = "OPENAI_API_KEY"
    timeout_seconds: float = 60.0
    temperature: float = 0.2
    max_tokens: int = 4096
    input_cost_per_1m: float | None = None
    output_cost_per_1m: float | None = None


class WebSearchConfig(BaseModel):
    enabled: bool = False
    provider: Literal["tavily", "brave", "searxng"] = "tavily"
    api_key_env: str = "TAVILY_API_KEY"
    searxng_url: str = "http://searxng:8080"
    max_results: int = 5


class ToolsConfig(BaseModel):
    web_search: WebSearchConfig = Field(default_factory=WebSearchConfig)
    max_read_bytes: int = 32768
    max_write_bytes: int = 1048576
    http_timeout_seconds: float = 10.0
    max_http_response_bytes: int = 262144


class SandboxConfig(BaseModel):
    workspace_dir: str = "./workspace"
    max_file_bytes: int = 1048576
    # Fail-closed: only GET by default. POST/PUT/PATCH/DELETE are external side effects
    # and must be re-enabled deliberately (ideally behind an approval gate).
    http_allow_methods: list[str] = Field(default_factory=lambda: ["GET"])
    http_blocked_cidrs: list[str] = Field(
        default_factory=lambda: [
            "127.0.0.0/8",
            "10.0.0.0/8",
            "172.16.0.0/12",
            "192.168.0.0/16",
            "169.254.0.0/16",
            "0.0.0.0/8",
            "::1/128",
            "fc00::/7",
            "fe80::/10",
        ]
    )
    http_allowed_domains: list[str] = Field(default_factory=list)
    http_blocked_domains: list[str] = Field(default_factory=list)
    allow_redirects: bool = True
    max_redirects: int = 5


class BudgetConfig(BaseModel):
    max_steps: int = 15
    max_wall_seconds: float = 120.0
    max_total_tokens: int = 100000
    max_cost_usd: float = 1.0
    doom_loop_threshold: int = 3


class ContextConfig(BaseModel):
    max_tool_output_chars: int = 8000
    compact_after_messages: int = 24
    keep_recent_messages: int = 8


class AuditConfig(BaseModel):
    log_path: str = "./logs/audit.jsonl"
    runs_dir: str = "./logs/runs"


class PromptConfig(BaseModel):
    base_path: str = "./prompts/system/base.md"
    safety_path: str = "./prompts/system/safety.md"


class MCPServerConfig(BaseModel):
    """Configuration for a single MCP server connection (stdio or Streamable HTTP)."""

    model_config = ConfigDict(hide_input_in_errors=True)

    name: str
    enabled: bool = True
    transport: Literal["stdio", "streamable_http"] = "stdio"
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    env_passthrough: list[str] = Field(default_factory=list)
    cwd: str | None = None
    url: str | None = None
    headers_env: dict[str, str] = Field(default_factory=dict)
    allow_private_network: bool = False
    timeout_seconds: float = Field(default=15.0, gt=0)
    tool_name_prefix: bool = True
    # Fail-closed: if allowed_tools is empty AND denied_tools is also empty,
    # the server is treated as locked down (zero tools registered).
    # To expose tools you MUST list them explicitly in allowed_tools.
    # Set allowed_tools: ["*"] only as a deliberate opt-in to register everything.
    allowed_tools: list[str] = Field(default_factory=list)
    denied_tools: list[str] = Field(default_factory=list)

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("MCP server name must be non-empty")
        return cleaned

    @field_validator("env_passthrough")
    @classmethod
    def _validate_env_passthrough(cls, values: list[str]) -> list[str]:
        cleaned_list: list[str] = []
        for idx, raw_key in enumerate(values):
            key = raw_key.strip()
            if not _ENV_KEY_PATTERN.match(key):
                raise ValueError(
                    f"env_passthrough[{idx}] must be a valid environment variable name "
                    f"(matching ^[A-Za-z_][A-Za-z0-9_]*$)"
                )
            cleaned_list.append(key)
        return cleaned_list

    @field_validator("allowed_tools", "denied_tools")
    @classmethod
    def _normalize_tool_lists(cls, values: list[str], info: Any) -> list[str]:
        """Strip whitespace and reject empty entries so a stray space cannot silently
        disable a deny rule (e.g. ' delete_item' vs 'delete_item')."""
        cleaned: list[str] = []
        for idx, raw in enumerate(values):
            name = raw.strip()
            if not name:
                raise ValueError(f"{info.field_name}[{idx}] must be a non-empty tool name")
            if name not in cleaned:
                cleaned.append(name)
        if info.field_name == "allowed_tools":
            wildcard = "*" in cleaned
            if wildcard and len(cleaned) > 1:
                raise ValueError(
                    "allowed_tools must not mix '*' with explicit tool names; "
                    "use either ['*'] or an explicit allowlist"
                )
        return cleaned

    @field_validator("headers_env")
    @classmethod
    def _validate_headers_env(cls, mapping: dict[str, str]) -> dict[str, str]:
        cleaned: dict[str, str] = {}
        for header_name, raw_env_key in mapping.items():
            clean_header = header_name.strip()
            if not clean_header:
                raise ValueError("headers_env header name must be non-empty")
            env_key = raw_env_key.strip()
            if not _ENV_KEY_PATTERN.match(env_key):
                raise ValueError(
                    f"headers_env['{clean_header}'] must be a valid environment variable name "
                    f"(matching ^[A-Za-z_][A-Za-z0-9_]*$), not a literal value or '${{VAR}}' expression"
                )
            cleaned[clean_header] = env_key
        return cleaned


class MCPConfig(BaseModel):
    """Declarative MCP client configuration."""

    servers: list[MCPServerConfig] = Field(default_factory=list)


class SecurityConfig(BaseModel):
    """Runtime security controls at the API boundary."""

    # Allow callers to append extra instructions to the system prompt via API.
    # Disabled by default: even a benign-looking append can shadow or override
    # the safety layer. Enable only if callers are trusted (e.g. internal services
    # calling with a fixed, reviewed system_append value).
    allow_api_system_append: bool = False
    # Allow API callers to pick the provider per request. Disabled by default:
    # provider choice controls which model AND which base_url receives the
    # prompt, so it is a privileged parameter like system_append.
    allow_api_provider_override: bool = False
    # Accepted API keys (Authorization: Bearer / X-API-Key). Each entry is an
    # opaque secret; the list is compared with hmac.compare_digest.
    api_keys: list[str] = Field(default_factory=list)
    # Fail-closed: the HTTP API refuses to start when require_auth is True and
    # api_keys is empty. Set to False only for local development.
    require_auth: bool = True

    @field_validator("api_keys")
    @classmethod
    def _normalize_api_keys(cls, values: list[str]) -> list[str]:
        """Strip whitespace, reject blank entries, and drop unexpanded placeholders.

        A leftover ``${VAR}`` literal means the YAML/env expansion never resolved
        (the env var was unset). Keeping it would turn a publicly known string into
        a valid credential, so such an entry is treated as "no key configured"
        rather than as a key — the service then fails closed at startup.
        """
        cleaned: list[str] = []
        for raw in values:
            key = raw.strip()
            # Blank entries are dropped rather than rejected: `cp .env.example .env`
            # leaves MINI_AGENT_API_KEY= empty, which expands to "". Failing here
            # would crash every CLI command with a pydantic traceback instead of
            # the actionable "configure a key" error raised by create_app().
            if not key:
                continue
            if "${" in key:
                # Unexpanded placeholder: not a credential, drop it.
                logger.warning(f"Dropping unexpanded env placeholder: {raw!r}")
                continue
            if key not in cleaned:
                cleaned.append(key)
        return cleaned


class AppConfig(BaseModel):
    default_provider: str = "openai"
    providers: dict[str, ProviderConfig] = Field(
        default_factory=lambda: {
            "openai": ProviderConfig(
                type="openai_compatible",
                model="gpt-4o-mini",
            )
        }
    )
    tools: ToolsConfig = Field(default_factory=ToolsConfig)
    sandbox: SandboxConfig = Field(default_factory=SandboxConfig)
    budget: BudgetConfig = Field(default_factory=BudgetConfig)
    context: ContextConfig = Field(default_factory=ContextConfig)
    audit: AuditConfig = Field(default_factory=AuditConfig)
    prompts: PromptConfig = Field(default_factory=PromptConfig)
    mcp: MCPConfig = Field(default_factory=MCPConfig)
    security: SecurityConfig = Field(default_factory=SecurityConfig)


def _expand_env_vars(value: Any) -> Any:
    """Recursively expand ${VAR} and ${VAR:-default} placeholders in YAML values."""
    if isinstance(value, str):
        def _replace(match: re.Match[str]) -> str:
            var_name = match.group(1)
            default_val = match.group(2)
            env_val = os.environ.get(var_name)
            if env_val is not None:
                return env_val
            if default_val is not None:
                return default_val
            return match.group(0)

        return _ENV_PATTERN.sub(_replace, value)
    if isinstance(value, list):
        return [_expand_env_vars(item) for item in value]
    if isinstance(value, dict):
        return {k: _expand_env_vars(v) for k, v in value.items()}
    return value


def _parse_dotenv_value(raw: str) -> str:
    """Parse a single .env value, stripping surrounding quotes and inline comments."""
    val = raw.strip()
    if not val:
        return ""
    if val[0] in ("'", '"'):
        quote = val[0]
        end_idx = 1
        escaped = False
        while end_idx < len(val):
            ch = val[end_idx]
            if quote == '"' and ch == "\\" and not escaped:
                escaped = True
                end_idx += 1
                continue
            if ch == quote and not escaped:
                inner = val[1:end_idx]
                if quote == '"':
                    inner = (
                        inner.replace('\\"', '"')
                        .replace("\\n", "\n")
                        .replace("\\t", "\t")
                        .replace("\\\\", "\\")
                    )
                return inner
            escaped = False
            end_idx += 1
        return val[1:].strip()

    # Unquoted value: strip inline comment preceded by whitespace
    comment_match = re.search(r"\s+#", val)
    if comment_match:
        val = val[: comment_match.start()]
    return val.strip()


def load_dotenv_if_present(
    env_path: str | Path | None = None,
    *,
    extra_paths: Sequence[str | Path] | None = None,
) -> list[Path]:
    """Load KEY=VALUE pairs from local .env file(s) without overwriting os.environ.

    When ``env_path`` is omitted, checks ``Path.cwd() / ".env"`` and any ``extra_paths``
    in order (skipping duplicates). Existing environment variables always take precedence.
    """
    candidates: list[Path] = []
    if env_path is not None:
        candidates.append(Path(env_path))
    else:
        candidates.append(Path.cwd() / ".env")
        if extra_paths:
            candidates.extend(Path(p) for p in extra_paths)

    loaded: list[Path] = []
    seen: set[Path] = set()
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
        except OSError:
            resolved = candidate
        if resolved in seen:
            continue
        seen.add(resolved)
        if not candidate.is_file():
            continue

        for raw_line in candidate.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[len("export ") :].lstrip()
            if "=" not in line:
                continue
            key, raw_val = line.split("=", 1)
            key = key.strip()
            if not _ENV_KEY_PATTERN.match(key):
                continue
            if key in os.environ:
                continue
            os.environ[key] = _parse_dotenv_value(raw_val)

        loaded.append(resolved)
    return loaded


def load_config(path: str | Path = "config.yaml") -> AppConfig:
    """Load AppConfig from a YAML file with .env auto-loading, env expansion, and safe defaults."""
    config_path = Path(path)
    load_dotenv_if_present(extra_paths=[config_path.resolve().parent / ".env"])

    if not config_path.exists():
        if str(path) == "config.yaml":
            return AppConfig()
        raise FileNotFoundError(f"Configuration file not found: {config_path}")

    raw_text = config_path.read_text(encoding="utf-8")
    raw_data = yaml.safe_load(raw_text)
    if raw_data is None:
        return AppConfig()
    if not isinstance(raw_data, dict):
        raise ValueError(f"Expected YAML mapping in {config_path}, got {type(raw_data).__name__}")

    expanded = _expand_env_vars(raw_data)
    return AppConfig.model_validate(expanded)


__all__ = [
    "AppConfig",
    "AuditConfig",
    "BudgetConfig",
    "ContextConfig",
    "MCPConfig",
    "MCPServerConfig",
    "PromptConfig",
    "ProviderConfig",
    "SandboxConfig",
    "SecurityConfig",
    "ToolsConfig",
    "WebSearchConfig",
    "load_config",
    "load_dotenv_if_present",
]
