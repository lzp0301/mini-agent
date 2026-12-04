"""API Key 鉴权测试：fail-closed 启动校验、中间件覆盖、密钥来源优先级与脱敏。

覆盖范围：
1. 无 key / 错误 key 访问 ``/v1/*`` -> 401；
2. 正确 key 经 ``Authorization: Bearer`` 或 ``X-API-Key`` -> 200；
3. 公开路径（``GET /``、``GET /health``）不需要 key，``/docs``/``/openapi.json``/``/redoc`` 需要；
4. ``require_auth=True`` 且 ``api_keys`` 为空 -> ``create_app`` 直接 raise；
5. 未展开的 ``${MINI_AGENT_API_KEY}`` 字面量被当成"没有 key"，绝不可用于通过鉴权；
6. SSE 端点支持 ``?token=``；401 响应体不回显收到的 key；
7. ``require_auth=False`` 显式关闭鉴权后无 key 也能访问。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient
from pydantic import ValidationError

from mini_agent.config import (
    AppConfig,
    AuditConfig,
    PromptConfig,
    SandboxConfig,
    SecurityConfig,
    load_config,
)
from mini_agent.core.models import LLMResponse, Message, Usage
from mini_agent.entry.api import create_app
from mini_agent.providers.base import LLMProvider

PROMPTS_DIR = Path(__file__).resolve().parent.parent / "prompts" / "system"

API_KEY = "test-key-0123456789abcdef0123456789abcdef"
OTHER_KEY = "another-key-fedcba9876543210fedcba9876543210"


class _StaticLLMProvider(LLMProvider):
    """确定性、零网络的 Provider，用于在不调用真实模型的前提下跑通鉴权链路。"""

    name = "static-test"

    async def generate(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> LLMResponse:
        return LLMResponse(
            content="done",
            tool_calls=[],
            usage=Usage(prompt_tokens=1, completion_tokens=1, total_tokens=2),
            finish_reason="stop",
        )


def _make_config(tmp_path: Path, security: SecurityConfig) -> AppConfig:
    ws = tmp_path / "workspace"
    logs = tmp_path / "logs"
    ws.mkdir(parents=True, exist_ok=True)
    logs.mkdir(parents=True, exist_ok=True)
    return AppConfig(
        sandbox=SandboxConfig(workspace_dir=str(ws)),
        audit=AuditConfig(
            log_path=str(logs / "audit.jsonl"),
            runs_dir=str(logs / "runs"),
        ),
        prompts=PromptConfig(
            base_path=str(PROMPTS_DIR / "base.md"),
            safety_path=str(PROMPTS_DIR / "safety.md"),
        ),
        security=security,
    )


def _auth_app(tmp_path: Path, **security_kwargs: Any):
    """构建启用鉴权的 app（默认使用 ``API_KEY``）。"""
    security_kwargs.setdefault("api_keys", [API_KEY])
    cfg = _make_config(tmp_path, SecurityConfig(**security_kwargs))
    return create_app(config=cfg, llm_provider_instance=_StaticLLMProvider())


# ---------------------------------------------------------------------------
# 1-4, 11-12: 中间件鉴权行为
# ---------------------------------------------------------------------------


def test_v1_requires_key(tmp_path: Path) -> None:
    """Case 1: 无 key 访问 /v1/tasks -> 401。"""
    with TestClient(_auth_app(tmp_path)) as client:
        resp = client.get("/v1/tasks/task_does_not_exist")
    assert resp.status_code == 401
    assert resp.json()["detail"] == "Unauthorized"


def test_v1_rejects_wrong_key(tmp_path: Path) -> None:
    """Case 2: 错误 key -> 401（三种来源都必须失败）。"""
    with TestClient(_auth_app(tmp_path)) as client:
        bearer = client.get(
            "/v1/tasks/task_x", headers={"Authorization": f"Bearer {OTHER_KEY}"}
        )
        header = client.get("/v1/tasks/task_x", headers={"X-API-Key": OTHER_KEY})
        # ?token= 只在 SSE 端点上被接受，其它 /v1 路径忽略它
        query = client.get(f"/v1/tasks/task_x?token={API_KEY}")
    assert bearer.status_code == 401
    assert header.status_code == 401
    assert query.status_code == 401, "?token= must only authenticate the SSE endpoint"


def test_bearer_header_authenticates(tmp_path: Path) -> None:
    """Case 3: 正确 key（Authorization: Bearer）-> 200。"""
    with TestClient(_auth_app(tmp_path)) as client:
        resp = client.get("/v1/meta", headers={"Authorization": f"Bearer {API_KEY}"})
    assert resp.status_code == 200
    assert resp.json()["default_provider"]


def test_x_api_key_header_authenticates(tmp_path: Path) -> None:
    """Case 4: 正确 key（X-API-Key）-> 200。"""
    with TestClient(_auth_app(tmp_path)) as client:
        resp = client.get("/v1/meta", headers={"X-API-Key": API_KEY})
    assert resp.status_code == 200


def test_bearer_scheme_is_case_insensitive(tmp_path: Path) -> None:
    """``bearer``/``BEARER`` 小写写法也应被接受（HTTP 头 scheme 大小写不敏感）。"""
    with TestClient(_auth_app(tmp_path)) as client:
        resp = client.get("/v1/meta", headers={"Authorization": f"bearer {API_KEY}"})
    assert resp.status_code == 200


def test_post_task_with_valid_key_completes(tmp_path: Path) -> None:
    """带 key 的 POST /v1/tasks 正常执行（鉴权不干扰业务链路）。"""
    with TestClient(_auth_app(tmp_path)) as client:
        resp = client.post(
            "/v1/tasks",
            json={"prompt": "authenticated task", "wait": True},
            headers={"Authorization": f"Bearer {API_KEY}"},
        )
    assert resp.status_code == 200
    assert resp.json()["status"] == "completed"


def test_health_is_public(tmp_path: Path) -> None:
    """Case 5: /health 无 key -> 200（容器 healthcheck 依赖它）。"""
    with TestClient(_auth_app(tmp_path)) as client:
        resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"


def test_index_is_public(tmp_path: Path) -> None:
    """Case 6: / 无 key -> 200（静态 UI 外壳本身不含秘密）。"""
    with TestClient(_auth_app(tmp_path)) as client:
        resp = client.get("/")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/html")


@pytest.mark.parametrize(
    "path",
    [
        "/health/",          # trailing slash must not widen the public rule
        "/healthx",          # prefix extension
        "/health/extra",     # sub-path
        "/HEALTH",           # case variation
        "/Health",
        "/v1/TASKS",         # case variation on a protected route
        "/V1/meta",
        "/v1/meta/",
        "/v1//meta",
        "/health/../v1/meta",
    ],
)
def test_public_path_rule_is_exact_match(tmp_path: Path, path: str) -> None:
    """Only the exact strings `/` and `/health` are public.

    Guards against a future refactor turning the exact-match set into a
    prefix/startswith check, which would silently open /health* and defeat
    case-sensitive protection.
    """
    with TestClient(_auth_app(tmp_path)) as client:
        resp = client.get(path)
    assert resp.status_code in (401, 404), (
        f"{path!r} must not be publicly reachable, got {resp.status_code}"
    )


def test_unauthorized_response_headers_are_stable(tmp_path: Path) -> None:
    """401 carries a WWW-Authenticate challenge and leaks nothing else."""
    with TestClient(_auth_app(tmp_path)) as client:
        missing = client.get("/v1/meta")
        wrong = client.get("/v1/meta", headers={"Authorization": "Bearer nope"})

    assert missing.status_code == wrong.status_code == 401
    assert missing.content == wrong.content
    assert missing.headers.get("www-authenticate") == "Bearer"
    # No implementation details or key material in the challenge.
    assert API_KEY not in str(missing.headers)
    assert API_KEY not in missing.text


@pytest.mark.parametrize("path", ["/docs", "/openapi.json", "/redoc"])
def test_api_docs_require_key(tmp_path: Path, path: str) -> None:
    """Case 7: /docs、/openapi.json、/redoc 必须鉴权（否则泄露内部接口结构）。"""
    with TestClient(_auth_app(tmp_path)) as client:
        anonymous = client.get(path)
        authorized = client.get(path, headers={"Authorization": f"Bearer {API_KEY}"})
    assert anonymous.status_code == 401, f"{path} must not be public"
    assert authorized.status_code == 200


def test_unauthorized_body_never_echoes_the_presented_key(tmp_path: Path) -> None:
    """Case 11: 401 响应体不包含收到的 key，也不暴露配置了几个 key。"""
    secret_attempt = "s3cr3t-attempt-value-should-never-appear"
    with TestClient(_auth_app(tmp_path)) as client:
        resp = client.get(
            "/v1/meta", headers={"Authorization": f"Bearer {secret_attempt}"}
        )
        header_resp = client.get("/v1/meta", headers={"X-API-Key": secret_attempt})
    for body in (resp.text, header_resp.text):
        assert secret_attempt not in body
        assert API_KEY not in body
    assert resp.json() == {"detail": "Unauthorized"}


def test_require_auth_false_allows_anonymous_access(tmp_path: Path) -> None:
    """Case 12: 显式 require_auth=False 时无 key 也能访问。"""
    cfg = _make_config(tmp_path, SecurityConfig(require_auth=False))
    api_app = create_app(config=cfg, llm_provider_instance=_StaticLLMProvider())
    with TestClient(api_app) as client:
        assert client.get("/v1/meta").status_code == 200
        assert client.post("/v1/tasks", json={"prompt": "anon", "wait": True}).status_code == 200


# ---------------------------------------------------------------------------
# 8-9: fail-closed 启动校验与未展开占位符
# ---------------------------------------------------------------------------


def test_require_auth_without_keys_refuses_to_start(tmp_path: Path) -> None:
    """Case 8: require_auth=True + api_keys=[] -> create_app raise RuntimeError。"""
    cfg = _make_config(tmp_path, SecurityConfig(require_auth=True, api_keys=[]))
    with pytest.raises(RuntimeError) as excinfo:
        create_app(config=cfg, llm_provider_instance=_StaticLLMProvider())

    message = str(excinfo.value)
    assert "MINI_AGENT_API_KEY" in message
    assert "security.api_keys" in message
    assert "require_auth" in message


def test_unexpanded_placeholder_counts_as_no_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Case 9: YAML 里 ``${MINI_AGENT_API_KEY}`` 未展开时等同于没有 key。

    若把字面量 ``"${MINI_AGENT_API_KEY}"`` 当成合法 key，任何知道这个字符串的人都能通过
    鉴权，因此必须视为"未配置"。
    """
    monkeypatch.delenv("MINI_AGENT_API_KEY", raising=False)
    monkeypatch.chdir(tmp_path)  # 避免读到仓库根目录的 .env

    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        "default_provider: openai\n"
        "security:\n"
        "  require_auth: true\n"
        "  api_keys:\n"
        '    - "${MINI_AGENT_API_KEY}"\n',
        encoding="utf-8",
    )

    cfg = load_config(cfg_path)
    assert cfg.security.api_keys == [], "unexpanded placeholder must not become a key"
    assert cfg.security.require_auth is True

    # fail-closed：服务直接拒绝启动，而不是用字面量当 key
    with pytest.raises(RuntimeError):
        create_app(config=cfg, llm_provider_instance=_StaticLLMProvider())

    # 即使绕过启动校验（直接构造一个带字面量的 app），字面量也不能通过鉴权
    literal_app = create_app(
        config=_make_config(
            tmp_path, SecurityConfig(require_auth=True, api_keys=[API_KEY])
        ),
        llm_provider_instance=_StaticLLMProvider(),
    )
    with TestClient(literal_app) as client:
        resp = client.get(
            "/v1/meta", headers={"Authorization": "Bearer ${MINI_AGENT_API_KEY}"}
        )
    assert resp.status_code == 401


def test_unexpanded_placeholder_is_dropped_by_validator() -> None:
    """``SecurityConfig`` 直接把未展开占位符过滤掉（不依赖 YAML 加载路径）。"""
    assert SecurityConfig(api_keys=["${MINI_AGENT_API_KEY}"]).api_keys == []
    # 任何残留的 "${...}" 表达式都不是合法凭据，一并丢弃；正常 key 保留
    assert SecurityConfig(
        api_keys=["${MISSING_VAR:-}", f"  {API_KEY}  "]
    ).api_keys == [API_KEY]


def test_expanded_env_var_is_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """环境变量存在时 ``${MINI_AGENT_API_KEY}`` 正常展开为可用 key。"""
    monkeypatch.setenv("MINI_AGENT_API_KEY", API_KEY)
    monkeypatch.chdir(tmp_path)

    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        "default_provider: openai\n"
        "security:\n"
        "  api_keys:\n"
        '    - "${MINI_AGENT_API_KEY}"\n',
        encoding="utf-8",
    )
    cfg = load_config(cfg_path)
    assert cfg.security.api_keys == [API_KEY]

    api_app = create_app(config=cfg, llm_provider_instance=_StaticLLMProvider())
    with TestClient(api_app) as client:
        assert client.get(
            "/v1/meta", headers={"Authorization": f"Bearer {API_KEY}"}
        ).status_code == 200


def test_api_keys_are_stripped_and_blank_entries_dropped() -> None:
    """key 会 strip；纯空白条目被丢弃而不是报错。

    Blank entries are the normal result of `cp .env.example .env` leaving
    MINI_AGENT_API_KEY empty. Rejecting them at config-load time would crash
    every CLI command with a pydantic traceback instead of the actionable
    "configure a key" error from create_app(). Fail-closed is preserved: an
    all-blank list becomes [] and create_app refuses to start.
    """
    assert SecurityConfig(api_keys=["  padded-key  "]).api_keys == ["padded-key"]
    assert SecurityConfig(api_keys=["dup", " dup "]).api_keys == ["dup"]
    assert SecurityConfig(api_keys=["   "]).api_keys == []
    assert SecurityConfig(api_keys=["", "  ", "real"]).api_keys == ["real"]


def test_multiple_keys_all_work(tmp_path: Path) -> None:
    """配置多个 key 时任一命中即通过。"""
    api_app = _auth_app(tmp_path, api_keys=[API_KEY, OTHER_KEY])
    with TestClient(api_app) as client:
        for key in (API_KEY, OTHER_KEY):
            resp = client.get("/v1/meta", headers={"X-API-Key": key})
            assert resp.status_code == 200, key


# ---------------------------------------------------------------------------
# 10: SSE 端点的 ?token= 妥协
# ---------------------------------------------------------------------------


def test_sse_accepts_token_query_param(tmp_path: Path) -> None:
    """Case 10: SSE 端点 ``?token=<正确key>`` 能连上并收到事件。"""
    with TestClient(_auth_app(tmp_path)) as client:
        submit = client.post(
            "/v1/tasks",
            json={"prompt": "sse auth", "wait": True},
            headers={"Authorization": f"Bearer {API_KEY}"},
        )
        assert submit.status_code == 200
        task_id = submit.json()["task_id"]

        with client.stream(
            "GET", f"/v1/tasks/{task_id}/events?token={API_KEY}"
        ) as sse_resp:
            assert sse_resp.status_code == 200
            assert "text/event-stream" in sse_resp.headers["content-type"]
            body = "".join(sse_resp.iter_text())

    event_lines = [line for line in body.splitlines() if line.startswith("event:")]
    data_lines = [line for line in body.splitlines() if line.startswith("data:")]
    assert len(event_lines) >= 2, f"expected SSE events, got body={body!r}"
    first_payload = json.loads(data_lines[0].removeprefix("data:").strip())
    assert first_payload["trace_id"] == task_id


def test_sse_rejects_wrong_token_and_anonymous(tmp_path: Path) -> None:
    """SSE 端点同样 fail-closed：错误 token / 无 token -> 401。"""
    with TestClient(_auth_app(tmp_path)) as client:
        submit = client.post(
            "/v1/tasks",
            json={"prompt": "sse auth negative", "wait": True},
            headers={"X-API-Key": API_KEY},
        )
        task_id = submit.json()["task_id"]
        wrong = client.get(f"/v1/tasks/{task_id}/events?token={OTHER_KEY}")
        anonymous = client.get(f"/v1/tasks/{task_id}/events")
        bearer = client.get(
            f"/v1/tasks/{task_id}/events", headers={"X-API-Key": API_KEY}
        )
    assert wrong.status_code == 401
    assert anonymous.status_code == 401
    # 带 header 的客户端仍然可用（例如 curl / 服务端订阅者）
    assert bearer.status_code == 200


# ---------------------------------------------------------------------------
# CLI serve：默认只监听回环；显式对外暴露时必须已启用鉴权
# ---------------------------------------------------------------------------


def _serve_config_yaml(tmp_path: Path, *, require_auth: bool, api_keys: list[str]) -> Path:
    ws = tmp_path / "workspace"
    logs = tmp_path / "logs"
    ws.mkdir(parents=True, exist_ok=True)
    logs.mkdir(parents=True, exist_ok=True)
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        yaml.safe_dump(
            {
                "default_provider": "openai",
                "sandbox": {"workspace_dir": str(ws)},
                "audit": {
                    "log_path": str(logs / "audit.jsonl"),
                    "runs_dir": str(logs / "runs"),
                },
                "prompts": {
                    "base_path": str(PROMPTS_DIR / "base.md"),
                    "safety_path": str(PROMPTS_DIR / "safety.md"),
                },
                "security": {"require_auth": require_auth, "api_keys": api_keys},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    return cfg_path


def test_serve_host_option_defaults_to_loopback() -> None:
    """``--host`` 默认必须是 127.0.0.1（不再默认 0.0.0.0）。"""
    from mini_agent.entry.cli import serve

    # typer.Option(...) -> typer.models.OptionInfo; pick the one declared for --host
    host_option = next(
        opt for opt in serve.__defaults__ if "--host" in (opt.param_decls or ())
    )
    assert host_option.default == "127.0.0.1"


def test_serve_refuses_public_bind_without_auth(tmp_path: Path, monkeypatch) -> None:
    """显式 --host 0.0.0.0 且鉴权关闭 -> 拒绝启动（exit code 1）。"""
    import uvicorn
    from typer.testing import CliRunner

    from mini_agent.entry.cli import app as cli_app

    cfg_path = _serve_config_yaml(tmp_path, require_auth=False, api_keys=[])
    started: list[Any] = []
    monkeypatch.setattr(uvicorn, "run", lambda *a, **kw: started.append((a, kw)))

    result = CliRunner().invoke(
        cli_app,
        ["serve", "--config", str(cfg_path), "--host", "0.0.0.0", "--port", "8123"],
    )

    assert result.exit_code == 1, result.stdout
    assert "拒绝启动" in result.stdout
    assert "MINI_AGENT_API_KEY" in result.stdout
    assert started == [], "uvicorn.run must not be reached"


def test_serve_allows_public_bind_with_auth(tmp_path: Path, monkeypatch) -> None:
    """鉴权已启用时，显式对外暴露是允许的（闸门只拦"无鉴权 + 对外"）。"""
    import uvicorn
    from typer.testing import CliRunner

    from mini_agent.entry.cli import app as cli_app

    cfg_path = _serve_config_yaml(tmp_path, require_auth=True, api_keys=[API_KEY])
    started: list[Any] = []
    monkeypatch.setattr(uvicorn, "run", lambda *a, **kw: started.append((a, kw)))

    result = CliRunner().invoke(
        cli_app,
        ["serve", "--config", str(cfg_path), "--host", "0.0.0.0", "--port", "8123"],
    )

    assert result.exit_code == 0, result.stdout
    assert len(started) == 1
    assert started[0][1]["host"] == "0.0.0.0"


def test_serve_loopback_bind_allowed_without_auth(tmp_path: Path, monkeypatch) -> None:
    """本机回环监听不触发闸门（鉴权关闭时仅限本机调试）。"""
    import uvicorn
    from typer.testing import CliRunner

    from mini_agent.entry.cli import app as cli_app

    cfg_path = _serve_config_yaml(tmp_path, require_auth=False, api_keys=[])
    started: list[Any] = []
    monkeypatch.setattr(uvicorn, "run", lambda *a, **kw: started.append((a, kw)))

    result = CliRunner().invoke(cli_app, ["serve", "--config", str(cfg_path)])

    assert result.exit_code == 0, result.stdout
    assert started[0][1]["host"] == "127.0.0.1"


@pytest.mark.parametrize("empty_host", ["", " ", "   "])
def test_serve_empty_host_is_not_treated_as_loopback(
    tmp_path: Path, monkeypatch, empty_host: str
) -> None:
    """``--host ""`` binds 0.0.0.0 in uvicorn, so it must hit the public-exposure gate.

    Regression: an empty host used to be whitelisted as loopback, letting
    `--host "$UNSET_VAR"` start an unauthenticated server on every interface.
    """
    import uvicorn
    from typer.testing import CliRunner

    from mini_agent.entry.cli import _is_loopback_host, app as cli_app

    assert _is_loopback_host(empty_host) is False

    cfg_path = _serve_config_yaml(tmp_path, require_auth=False, api_keys=[])
    started: list[Any] = []
    monkeypatch.setattr(uvicorn, "run", lambda *a, **kw: started.append((a, kw)))

    result = CliRunner().invoke(
        cli_app,
        ["serve", "--config", str(cfg_path), "--host", empty_host, "--port", "8123"],
    )

    assert result.exit_code == 1, result.stdout
    assert "拒绝启动" in result.stdout
    assert started == [], "uvicorn.run must not be reached for an empty host"


def test_serve_disables_uvicorn_access_log(tmp_path: Path, monkeypatch) -> None:
    """SSE passes ?token=<key>, which must never reach the access log."""
    import uvicorn
    from typer.testing import CliRunner

    from mini_agent.entry.cli import app as cli_app

    cfg_path = _serve_config_yaml(tmp_path, require_auth=True, api_keys=[API_KEY])
    started: list[Any] = []
    monkeypatch.setattr(uvicorn, "run", lambda *a, **kw: started.append((a, kw)))

    result = CliRunner().invoke(
        cli_app, ["serve", "--config", str(cfg_path), "--host", "127.0.0.1"]
    )

    assert result.exit_code == 0, result.stdout
    assert started[0][1].get("access_log") is False


# ---------------------------------------------------------------------------
# 审计脱敏：X-API-Key 头必须被脱敏
# ---------------------------------------------------------------------------


def test_redactor_masks_x_api_key_header() -> None:
    """``X-API-Key`` 头在字典键与内联字符串两种形态下都要脱敏。"""
    from mini_agent.audit.redactor import REDACTED, redact_data, redact_string

    assert redact_data({"headers": {"X-API-Key": API_KEY}})["headers"]["X-API-Key"] == REDACTED
    for inline in (
        f"X-API-Key: {API_KEY}",  # canonical header form
        f"X-API-Key {API_KEY}",  # space-separated (log line) form
        f"x-api-key={API_KEY}",  # querystring / key=value form
        f"x_api_key: {API_KEY}",  # underscore env-style form
        f"{{'X-API-Key': '{API_KEY}'}}",  # repr of a header dict
    ):
        redacted = redact_string(inline)
        assert API_KEY not in redacted, f"leaked via {inline!r}: {redacted!r}"
        assert REDACTED in redacted
