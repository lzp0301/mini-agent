"""Network sandbox with strict SSRF defense, DNS+IP validation, and safe redirects."""

from __future__ import annotations

import asyncio
import inspect
import ipaddress
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from urllib.parse import urljoin, urlsplit

import httpx

from mini_agent.sandbox.exceptions import NetworkSandboxError

if TYPE_CHECKING:
    from mini_agent.config import SandboxConfig

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network
DNSResolver = Callable[[str, int], Awaitable[list[str]] | list[str]]

REDIRECT_STATUS_CODES = frozenset({301, 302, 303, 307, 308})
SENSITIVE_REDIRECT_HEADERS = frozenset({"authorization", "proxy-authorization", "cookie"})


@dataclass(slots=True)
class SafeHTTPResponse:
    """Result returned by `NetworkSandbox.safe_request`."""

    status_code: int
    url: str
    headers: dict[str, str]
    body: bytes
    truncated: bool = False
    redirects: list[str] = field(default_factory=list)

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")


async def _default_dns_resolver(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    ips: list[str] = []
    for info in infos:
        sockaddr = info[4]
        raw_ip = sockaddr[0]
        # Strip IPv6 scope/zone identifier if present (e.g. fe80::1%en0)
        clean_ip = raw_ip.split("%", 1)[0]
        if clean_ip not in ips:
            ips.append(clean_ip)
    return ips


def _normalize_host(host: str) -> str:
    return host.strip().lower().rstrip(".")


def _domain_matches(host: str, pattern: str) -> bool:
    norm_host = _normalize_host(host)
    norm_pat = _normalize_host(pattern)
    if norm_pat.startswith("*."):
        norm_pat = norm_pat[2:]
    elif norm_pat.startswith("."):
        norm_pat = norm_pat[1:]
    if not norm_pat:
        return False
    return norm_host == norm_pat or norm_host.endswith("." + norm_pat)


def _same_origin(url_a: str, url_b: str) -> bool:
    pa = urlsplit(url_a)
    pb = urlsplit(url_b)
    port_a = pa.port or (443 if pa.scheme.lower() == "https" else 80)
    port_b = pb.port or (443 if pb.scheme.lower() == "https" else 80)
    return (
        pa.scheme.lower() == pb.scheme.lower()
        and _normalize_host(pa.hostname or "") == _normalize_host(pb.hostname or "")
        and port_a == port_b
    )


class NetworkSandbox:
    """Enforces outbound HTTP/HTTPS SSRF protections.

    Defends against:
    - Non-HTTP(S) schemes (`file://`, `ftp://`, `gopher://`, etc.)
    - Disallowed HTTP methods
    - Domain blocklist / strict domain allowlist
    - Private, loopback, link-local, multicast, unspecified, reserved, non-global IPs
    - IPv4-mapped IPv6 (`::ffff:127.0.0.1`), 6to4, and Teredo embedded addresses
    - Custom blocked CIDRs from `SandboxConfig`
    - Redirect-based SSRF (re-validating every hop manually with `follow_redirects=False`)
    - Response body memory exhaustion (streaming with hard `max_bytes` cap)
    """

    def __init__(
        self,
        config: SandboxConfig,
        resolver: DNSResolver | None = None,
    ) -> None:
        self.config = config
        self._resolver: DNSResolver = resolver or _default_dns_resolver
        self._allowed_methods: frozenset[str] = frozenset(
            m.strip().upper() for m in config.http_allow_methods if m.strip()
        )
        self._blocked_networks: list[IPNetwork] = [
            ipaddress.ip_network(cidr, strict=False) for cidr in config.http_blocked_cidrs
        ]

    def validate_method(self, method: str) -> str:
        """Validate HTTP method against `http_allow_methods`."""
        if not isinstance(method, str) or not method.strip():
            raise NetworkSandboxError("HTTP method must be a non-empty string")
        normalized = method.strip().upper()
        if normalized not in self._allowed_methods:
            raise NetworkSandboxError(
                f"HTTP method '{normalized}' is not allowed (permitted: {sorted(self._allowed_methods)})",
                details={"method": normalized, "allowed": sorted(self._allowed_methods)},
            )
        return normalized

    def _check_single_ip(self, ip: IPAddress, *, original: str) -> None:
        # Unwrap IPv6 transition mechanisms that can smuggle IPv4 internal addresses
        if isinstance(ip, ipaddress.IPv6Address):
            if ip.ipv4_mapped is not None:
                self._check_single_ip(ip.ipv4_mapped, original=original)
            if ip.sixtofour is not None:
                self._check_single_ip(ip.sixtofour, original=original)
            if ip.teredo is not None:
                server_ip, client_ip = ip.teredo
                self._check_single_ip(server_ip, original=original)
                self._check_single_ip(client_ip, original=original)

        if (
            ip.is_loopback
            or ip.is_private
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
            or not ip.is_global
        ):
            raise NetworkSandboxError(
                f"Target IP '{original}' is blocked by SSRF policy (non-public address)",
                details={"ip": original},
            )

        for net in self._blocked_networks:
            if ip.version == net.version and ip in net:
                raise NetworkSandboxError(
                    f"Target IP '{original}' falls inside blocked CIDR '{net}'",
                    details={"ip": original, "cidr": str(net)},
                )

    def validate_ip(self, ip_str: str) -> None:
        """Validate a single IP string against non-public and configured blocked CIDRs."""
        clean = ip_str.split("%", 1)[0].strip()
        try:
            ip = ipaddress.ip_address(clean)
        except ValueError as exc:
            raise NetworkSandboxError(
                f"Invalid IP address '{ip_str}' returned by resolver",
                details={"ip": ip_str},
            ) from exc
        self._check_single_ip(ip, original=clean)

    def _validate_domain_policy(self, host: str) -> None:
        norm_host = _normalize_host(host)
        if not norm_host:
            raise NetworkSandboxError("URL must contain a valid hostname")

        # Always reject localhost / *.localhost regardless of DNS behavior
        if norm_host == "localhost" or norm_host.endswith(".localhost"):
            raise NetworkSandboxError(
                f"Target hostname '{norm_host}' is blocked (loopback host)",
                details={"host": norm_host},
            )

        for blocked in self.config.http_blocked_domains:
            if _domain_matches(norm_host, blocked):
                raise NetworkSandboxError(
                    f"Target domain '{norm_host}' is explicitly blocked",
                    details={"host": norm_host, "rule": blocked},
                )

        if self.config.http_allowed_domains:
            if not any(_domain_matches(norm_host, allowed) for allowed in self.config.http_allowed_domains):
                raise NetworkSandboxError(
                    f"Target domain '{norm_host}' is not in the allowed domains list",
                    details={"host": norm_host, "allowed_domains": list(self.config.http_allowed_domains)},
                )

    async def _resolve_host(self, host: str, port: int) -> list[str]:
        try:
            result = self._resolver(host, port)
            if inspect.isawaitable(result):
                ips = await result
            else:
                ips = result
        except NetworkSandboxError:
            raise
        except Exception as exc:
            raise NetworkSandboxError(
                f"DNS resolution failed for '{host}': {exc}",
                details={"host": host},
            ) from exc

        if not ips:
            raise NetworkSandboxError(
                f"DNS resolution returned no addresses for '{host}'",
                details={"host": host},
            )
        return list(ips)

    async def validate_url(self, url: str) -> tuple[str, list[str]]:
        """Validate URL scheme, domain policy, and every resolved IP address.

        Returns `(normalized_url, resolved_ips)`.
        """
        if not isinstance(url, str) or not url.strip():
            raise NetworkSandboxError("URL must be a non-empty string")
        if any(ch in url for ch in ("\r", "\n", "\x00")):
            raise NetworkSandboxError("URL contains illegal control characters")

        parsed = urlsplit(url.strip())
        scheme = parsed.scheme.lower()
        if scheme not in ("http", "https"):
            raise NetworkSandboxError(
                f"URL scheme '{scheme or '<empty>'}' is not allowed (only http/https permitted)",
                details={"scheme": scheme, "url": url},
            )

        hostname = parsed.hostname
        if not hostname:
            raise NetworkSandboxError(
                f"URL '{url}' does not contain a valid hostname",
                details={"url": url},
            )

        try:
            port = parsed.port or (443 if scheme == "https" else 80)
        except ValueError as exc:
            raise NetworkSandboxError(f"Invalid port in URL '{url}': {exc}") from exc

        self._validate_domain_policy(hostname)

        # If hostname is an IP literal, validate directly without relying on DNS
        clean_host = hostname.split("%", 1)[0]
        try:
            ipaddress.ip_address(clean_host)
            is_ip_literal = True
        except ValueError:
            is_ip_literal = False

        if is_ip_literal:
            self.validate_ip(clean_host)
            return url.strip(), [clean_host]

        resolved_ips = await self._resolve_host(hostname, port)
        for ip_str in resolved_ips:
            self.validate_ip(ip_str)
        return url.strip(), resolved_ips

    async def safe_request(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        body: str | bytes | None = None,
        timeout: float = 10.0,
        max_bytes: int = 262144,
        client: httpx.AsyncClient | None = None,
    ) -> SafeHTTPResponse:
        """Execute an HTTP request with per-hop SSRF validation and bounded streaming."""
        if max_bytes <= 0:
            raise ValueError("max_bytes must be positive")

        current_method = self.validate_method(method)
        current_url = url.strip()
        current_headers = dict(headers) if headers else {}
        current_body: str | bytes | None = body
        redirects: list[str] = []

        owns_client = client is None
        http_client = (
            httpx.AsyncClient(follow_redirects=False, timeout=timeout)
            if owns_client
            else client
        )

        try:
            max_hops = self.config.max_redirects if self.config.allow_redirects else 0
            for hop in range(max_hops + 1):
                validated_url, _ = await self.validate_url(current_url)
                content = (
                    current_body.encode("utf-8")
                    if isinstance(current_body, str)
                    else current_body
                )
                req = http_client.build_request(
                    method=current_method,
                    url=validated_url,
                    headers=current_headers,
                    content=content,
                    timeout=timeout,
                )
                resp = await http_client.send(req, stream=True, follow_redirects=False)

                if resp.status_code in REDIRECT_STATUS_CODES and "location" in resp.headers:
                    location = resp.headers["location"]
                    await resp.aclose()

                    if not self.config.allow_redirects:
                        raise NetworkSandboxError(
                            f"HTTP redirect from '{validated_url}' blocked (allow_redirects=False)",
                            details={"from": validated_url, "location": location},
                        )
                    if hop >= self.config.max_redirects:
                        raise NetworkSandboxError(
                            f"Exceeded maximum redirects ({self.config.max_redirects})",
                            details={"redirects": redirects + [validated_url]},
                        )

                    next_url = urljoin(validated_url, location)
                    # Strip credentials when crossing origin boundaries
                    if not _same_origin(validated_url, next_url):
                        current_headers = {
                            k: v
                            for k, v in current_headers.items()
                            if k.lower() not in SENSITIVE_REDIRECT_HEADERS
                        }

                    # RFC 9110 redirect method semantics
                    if resp.status_code == 303 or (
                        resp.status_code in (301, 302) and current_method == "POST"
                    ):
                        current_method = self.validate_method("GET")
                        current_body = None

                    redirects.append(validated_url)
                    current_url = next_url
                    continue

                # Non-redirect final response: stream body with strict byte cap
                chunks: list[bytes] = []
                total_read = 0
                truncated = False
                try:
                    async for chunk in resp.aiter_bytes():
                        if not chunk:
                            continue
                        remaining = max_bytes - total_read
                        if len(chunk) > remaining:
                            chunks.append(chunk[:remaining])
                            total_read += remaining
                            truncated = True
                            break
                        chunks.append(chunk)
                        total_read += len(chunk)
                finally:
                    await resp.aclose()

                return SafeHTTPResponse(
                    status_code=resp.status_code,
                    url=validated_url,
                    headers=dict(resp.headers),
                    body=b"".join(chunks),
                    truncated=truncated,
                    redirects=redirects,
                )

            raise NetworkSandboxError(
                f"Exceeded maximum redirects ({self.config.max_redirects})",
                details={"redirects": redirects},
            )
        finally:
            if owns_client:
                await http_client.aclose()
