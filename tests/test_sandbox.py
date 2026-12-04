"""L1 unit tests for FilesystemSandbox, NetworkSandbox, and SandboxHook."""

from __future__ import annotations

import os
from pathlib import Path

import httpx
import pytest
import respx

from mini_agent.config import SandboxConfig
from mini_agent.core.models import ToolCall
from mini_agent.harness.hooks import HookContext
from mini_agent.sandbox.exceptions import (
    FilesystemSandboxError,
    NetworkSandboxError,
    SandboxViolationError,
)
from mini_agent.sandbox.filesystem import FilesystemSandbox
from mini_agent.sandbox.hook import SandboxHook
from mini_agent.sandbox.network import NetworkSandbox


# ---------------------------------------------------------------------------
# FilesystemSandbox tests
# ---------------------------------------------------------------------------


def test_fs_sandbox_allows_normal_paths(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    sb = FilesystemSandbox(ws, max_file_bytes=1024)

    rel_target = sb.resolve_write("notes/hello.txt")
    assert rel_target == sb.workspace_root / "notes" / "hello.txt"

    rel_target.parent.mkdir(parents=True, exist_ok=True)
    rel_target.write_text("hi", encoding="utf-8")

    assert sb.resolve_read("notes/hello.txt") == rel_target
    # Absolute path inside workspace is also allowed
    assert sb.resolve_read(str(rel_target)) == rel_target


def test_fs_sandbox_blocks_dotdot_traversal(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    outside = tmp_path / "secret.txt"
    outside.write_text("top-secret", encoding="utf-8")
    sb = FilesystemSandbox(ws)

    for bad_path in ("../secret.txt", "a/b/../../../secret.txt", "../../etc/passwd"):
        with pytest.raises(FilesystemSandboxError):
            sb.resolve_read(bad_path)
        with pytest.raises(FilesystemSandboxError):
            sb.resolve_write(bad_path)


def test_fs_sandbox_blocks_absolute_and_prefix_confusion(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    sibling = tmp_path / "ws_evil"
    sibling.mkdir(parents=True)
    (sibling / "data.txt").write_text("nope", encoding="utf-8")
    sb = FilesystemSandbox(ws)

    with pytest.raises(FilesystemSandboxError):
        sb.resolve_read("/etc/passwd")
    with pytest.raises(FilesystemSandboxError):
        sb.resolve_write("/etc/evil.txt")
    # Prefix confusion: /tmp/.../ws_evil must NOT pass /tmp/.../ws check
    with pytest.raises(FilesystemSandboxError):
        sb.resolve_read(str(sibling / "data.txt"))
    # Workspace root itself cannot be read/written as a file
    with pytest.raises(FilesystemSandboxError):
        sb.resolve_read(".")
    with pytest.raises(FilesystemSandboxError):
        sb.resolve_write(".")
    # Null bytes and empty paths
    with pytest.raises(FilesystemSandboxError):
        sb.resolve_read("foo\x00.txt")
    with pytest.raises(FilesystemSandboxError):
        sb.resolve_write("   ")


def test_fs_sandbox_blocks_symlink_escape_file_and_parent(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir(parents=True)
    outside_file = outside_dir / "secret.txt"
    outside_file.write_text("secret", encoding="utf-8")

    sb = FilesystemSandbox(ws)

    # 1. File symlink pointing outside
    file_link = sb.workspace_root / "link_secret.txt"
    os.symlink(outside_file, file_link)
    with pytest.raises(SandboxViolationError):
        sb.resolve_read("link_secret.txt")
    with pytest.raises(SandboxViolationError):
        sb.resolve_write("link_secret.txt")

    # 2. Dangling symlink pointing outside (target does not exist yet)
    dangling_link = sb.workspace_root / "dangling.txt"
    os.symlink(outside_dir / "will_be_created.txt", dangling_link)
    with pytest.raises(SandboxViolationError):
        sb.resolve_write("dangling.txt")
    with pytest.raises(SandboxViolationError):
        sb.resolve_read("dangling.txt")

    # 3. Parent directory symlink pointing outside
    dir_link = sb.workspace_root / "escape_dir"
    os.symlink(outside_dir, dir_link)
    with pytest.raises(SandboxViolationError):
        sb.resolve_read("escape_dir/secret.txt")
    with pytest.raises(SandboxViolationError):
        sb.resolve_write("escape_dir/nested/new_file.txt")

    # 4. Symlink pointing outside then bouncing back with ..
    with pytest.raises(SandboxViolationError):
        sb.resolve_read(f"escape_dir/../workspace/ok.txt")

    # 5. Symlink loop
    loop_a = sb.workspace_root / "loop_a"
    loop_b = sb.workspace_root / "loop_b"
    os.symlink(loop_b, loop_a)
    os.symlink(loop_a, loop_b)
    with pytest.raises(SandboxViolationError):
        sb.resolve_read("loop_a")

    # 6. Symlink strictly inside workspace IS allowed
    inner_file = sb.workspace_root / "real.txt"
    inner_file.write_text("safe", encoding="utf-8")
    inner_link = sb.workspace_root / "safe_link.txt"
    os.symlink(inner_file, inner_link)
    assert sb.resolve_read("safe_link.txt") == inner_file


def test_fs_sandbox_write_size_limit(tmp_path: Path) -> None:
    sb = FilesystemSandbox(tmp_path / "ws", max_file_bytes=16)
    sb.check_write_size(16)
    with pytest.raises(FilesystemSandboxError):
        sb.check_write_size(17)


# ---------------------------------------------------------------------------
# NetworkSandbox tests
# ---------------------------------------------------------------------------


def _make_resolver(mapping: dict[str, list[str]]):
    async def _resolve(host: str, port: int) -> list[str]:
        if host in mapping:
            return mapping[host]
        raise OSError(f"unmapped host {host}")

    return _resolve


@pytest.mark.asyncio
async def test_net_sandbox_blocks_non_http_schemes_and_methods() -> None:
    ns = NetworkSandbox(SandboxConfig(), resolver=_make_resolver({"example.com": ["93.184.216.34"]}))

    for bad_url in (
        "file:///etc/passwd",
        "ftp://example.com/a.txt",
        "gopher://127.0.0.1:6379/_INFO",
        "javascript:alert(1)",
        "example.com/no-scheme",
    ):
        with pytest.raises(NetworkSandboxError):
            await ns.validate_url(bad_url)

    assert ns.validate_method("get") == "GET"
    # Default http_allow_methods is now GET-only (fail-closed): POST is denied
    with pytest.raises(NetworkSandboxError):
        ns.validate_method("POST")
    with pytest.raises(NetworkSandboxError):
        ns.validate_method("DELETE")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_url",
    [
        "http://127.0.0.1/admin",
        "http://127.0.1.1:8080/",
        "http://localhost/secret",
        "http://sub.localhost/secret",
        "http://10.0.0.1/internal",
        "http://172.16.0.1/internal",
        "http://172.31.255.254/internal",
        "http://192.168.1.1/router",
        "http://169.254.169.254/latest/meta-data/",
        "http://0.0.0.0/",
        "http://[::1]/",
        "http://[fe80::1]/",
        "http://[fc00::1]/",
        "http://[::ffff:127.0.0.1]/",
        "http://[::ffff:169.254.169.254]/latest/meta-data/",
    ],
)
async def test_net_sandbox_blocks_ssrf_ips_and_localhost(bad_url: str) -> None:
    ns = NetworkSandbox(SandboxConfig(), resolver=_make_resolver({}))
    with pytest.raises(NetworkSandboxError):
        await ns.validate_url(bad_url)


@pytest.mark.asyncio
async def test_net_sandbox_checks_all_dns_resolved_ips() -> None:
    resolver = _make_resolver(
        {
            "public.example.com": ["93.184.216.34"],
            "dual.attacker.com": ["93.184.216.34", "10.0.0.5"],
            "meta.attacker.com": ["169.254.169.254"],
            "v6loop.attacker.com": ["::1"],
        }
    )
    ns = NetworkSandbox(SandboxConfig(), resolver=resolver)

    url, ips = await ns.validate_url("https://public.example.com/ok")
    assert url == "https://public.example.com/ok"
    assert ips == ["93.184.216.34"]

    # Even if first IP is public, second private IP MUST cause rejection
    with pytest.raises(NetworkSandboxError):
        await ns.validate_url("https://dual.attacker.com/data")
    with pytest.raises(NetworkSandboxError):
        await ns.validate_url("http://meta.attacker.com/")
    with pytest.raises(NetworkSandboxError):
        await ns.validate_url("http://v6loop.attacker.com/")


@pytest.mark.asyncio
async def test_net_sandbox_domain_allowlist_and_blocklist() -> None:
    resolver = _make_resolver(
        {
            "api.good.com": ["93.184.216.34"],
            "sub.api.good.com": ["93.184.216.34"],
            "evil.good.com": ["93.184.216.34"],
            "other.com": ["93.184.216.34"],
        }
    )
    cfg = SandboxConfig(
        http_allowed_domains=["api.good.com"],
        http_blocked_domains=["evil.good.com"],
    )
    ns = NetworkSandbox(cfg, resolver=resolver)

    await ns.validate_url("https://api.good.com/v1")
    await ns.validate_url("https://sub.api.good.com/v1")

    with pytest.raises(NetworkSandboxError):
        await ns.validate_url("https://other.com/v1")
    with pytest.raises(NetworkSandboxError):
        await ns.validate_url("https://evil.good.com/v1")


@pytest.mark.asyncio
async def test_net_sandbox_blocks_302_redirect_to_internal_ssrf() -> None:
    resolver = _make_resolver({"public.example.com": ["93.184.216.34"]})
    ns = NetworkSandbox(SandboxConfig(), resolver=resolver)

    with respx.mock(assert_all_mocked=True) as mock_router:
        mock_router.get("https://public.example.com/bounce").mock(
            return_value=httpx.Response(
                302,
                headers={"Location": "http://169.254.169.254/latest/meta-data/"},
            )
        )
        async with httpx.AsyncClient(follow_redirects=False) as client:
            with pytest.raises(NetworkSandboxError, match="blocked"):
                await ns.safe_request("GET", "https://public.example.com/bounce", client=client)


@pytest.mark.asyncio
async def test_net_sandbox_blocks_redirect_to_file_and_max_redirects() -> None:
    resolver = _make_resolver(
        {
            "public.example.com": ["93.184.216.34"],
            "hop.example.com": ["93.184.216.34"],
        }
    )
    ns = NetworkSandbox(SandboxConfig(max_redirects=2), resolver=resolver)

    with respx.mock(assert_all_mocked=True) as mock_router:
        mock_router.get("https://public.example.com/to-file").mock(
            return_value=httpx.Response(301, headers={"Location": "file:///etc/passwd"})
        )
        mock_router.get("https://hop.example.com/1").mock(
            return_value=httpx.Response(302, headers={"Location": "https://hop.example.com/2"})
        )
        mock_router.get("https://hop.example.com/2").mock(
            return_value=httpx.Response(302, headers={"Location": "https://hop.example.com/3"})
        )
        mock_router.get("https://hop.example.com/3").mock(
            return_value=httpx.Response(302, headers={"Location": "https://hop.example.com/4"})
        )
        async with httpx.AsyncClient(follow_redirects=False) as client:
            with pytest.raises(NetworkSandboxError, match="scheme"):
                await ns.safe_request("GET", "https://public.example.com/to-file", client=client)

            with pytest.raises(NetworkSandboxError, match="maximum redirects"):
                await ns.safe_request("GET", "https://hop.example.com/1", client=client)


@pytest.mark.asyncio
async def test_net_sandbox_safe_redirect_strips_auth_and_caps_response_bytes() -> None:
    resolver = _make_resolver(
        {
            "origin-a.example.com": ["93.184.216.34"],
            "origin-b.example.com": ["93.184.216.35"],
        }
    )
    ns = NetworkSandbox(SandboxConfig(), resolver=resolver)
    captured_headers: dict[str, str] = {}

    def _second_hop(request: httpx.Request) -> httpx.Response:
        captured_headers.update(dict(request.headers))
        return httpx.Response(200, content=b"A" * 500, headers={"Content-Type": "text/plain"})

    with respx.mock(assert_all_mocked=True) as mock_router:
        mock_router.get("https://origin-a.example.com/start").mock(
            return_value=httpx.Response(
                302,
                headers={"Location": "https://origin-b.example.com/final"},
            )
        )
        mock_router.get("https://origin-b.example.com/final").mock(side_effect=_second_hop)

        async with httpx.AsyncClient(follow_redirects=False) as client:
            resp = await ns.safe_request(
                "GET",
                "https://origin-a.example.com/start",
                headers={"Authorization": "Bearer secret", "X-Custom": "keep"},
                max_bytes=100,
                client=client,
            )

    assert resp.status_code == 200
    assert resp.url == "https://origin-b.example.com/final"
    assert resp.redirects == ["https://origin-a.example.com/start"]
    assert len(resp.body) == 100
    assert resp.truncated is True
    # Cross-origin redirect must strip Authorization while preserving benign headers
    assert "authorization" not in {k.lower() for k in captured_headers}
    assert captured_headers.get("x-custom") == "keep"


# ---------------------------------------------------------------------------
# SandboxHook tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sandbox_hook_enforces_fs_and_net_rules(tmp_path: Path) -> None:
    cfg = SandboxConfig(workspace_dir=str(tmp_path / "ws"), max_file_bytes=32)
    fs = FilesystemSandbox(cfg.workspace_dir, max_file_bytes=cfg.max_file_bytes)
    net = NetworkSandbox(cfg, resolver=_make_resolver({"ok.example.com": ["93.184.216.34"]}))
    hook = SandboxHook(fs_sandbox=fs, net_sandbox=net, config=cfg)

    assert hook.priority == 10

    # Deny traversal on read_file
    d1 = await hook.before_tool(
        HookContext(
            trace_id="t1",
            tool_call=ToolCall(id="c1", name="read_file", arguments={"path": "../../etc/passwd"}),
        )
    )
    assert d1.action == "deny"

    # Deny oversized write_file
    d2 = await hook.before_tool(
        HookContext(
            trace_id="t1",
            tool_call=ToolCall(
                id="c2",
                name="write_file",
                arguments={"path": "big.txt", "content": "X" * 64},
            ),
        )
    )
    assert d2.action == "deny"

    # Deny SSRF on http_request
    d3 = await hook.before_tool(
        HookContext(
            trace_id="t1",
            tool_call=ToolCall(
                id="c3",
                name="http_request",
                arguments={"method": "GET", "url": "http://169.254.169.254/latest/meta-data"},
            ),
        )
    )
    assert d3.action == "deny"

    # Allow valid http_request
    d4 = await hook.before_tool(
        HookContext(
            trace_id="t1",
            tool_call=ToolCall(
                id="c4",
                name="http_request",
                arguments={"method": "GET", "url": "https://ok.example.com/health"},
            ),
        )
    )
    assert d4.action == "allow"
