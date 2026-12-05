"""Streamable HTTP hosting for a public deployment: API-key auth, rate limiting, health check.

The MCP app itself comes from the SDK (``MCPServer.streamable_http_app``). This module wraps it in
plain ASGI middleware so the same server can sit on the internet:

* ``/healthz`` answers 200 without authentication (load balancer and uptime probes).
* ``GET /`` describes the server and how to connect, without authentication.
* Every other request needs ``Authorization: Bearer <key>`` (or ``X-API-Key: <key>``) when API
  keys are configured. Keys are compared by SHA-256 digest in constant time, and a key file may
  hold digests (``sha256:<hex>``) instead of the keys themselves.
* A per-client token bucket (keyed by API key, else by client IP) answers 429 with Retry-After.

Request bodies are never logged: traces can carry customer and case data.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import math
import os
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterable, MutableMapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

Scope = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[MutableMapping[str, Any]]]
Send = Callable[[MutableMapping[str, Any]], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

HEALTH_PATH = "/healthz"
API_KEYS_ENV = "RECORD_MCP_API_KEYS"
API_KEYS_FILE_ENV = "RECORD_MCP_API_KEYS_FILE"


class ConfigError(ValueError):
    pass


# ── API keys ──────────────────────────────────────────────────────────────────


def _digest(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def parse_api_keys(entries: Iterable[str]) -> list[str]:
    """SHA-256 hex digests for key entries: plain keys, or ``sha256:<hex>`` digests.

    Blank entries and ``#`` comments are ignored.
    """
    digests = []
    for raw in entries:
        entry = raw.strip()
        if not entry or entry.startswith("#"):
            continue
        if entry.startswith("sha256:"):
            hexdigest = entry.removeprefix("sha256:").strip().lower()
            if len(hexdigest) != 64 or any(c not in "0123456789abcdef" for c in hexdigest):
                raise ConfigError("sha256: API key entries must be 64 hex characters")
            digests.append(hexdigest)
        else:
            if len(entry) < 16:
                raise ConfigError("API keys must be at least 16 characters")
            digests.append(_digest(entry))
    return digests


def load_api_keys(cli_file: Path | None = None) -> list[str]:
    """Key digests from $RECORD_MCP_API_KEYS (comma-separated) and a key file (one per line)."""
    entries = os.environ.get(API_KEYS_ENV, "").split(",")
    path = cli_file or (Path(p) if (p := os.environ.get(API_KEYS_FILE_ENV)) else None)
    if path is not None:
        try:
            entries += path.read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            raise ConfigError(f"cannot read API key file {path}: {exc}") from exc
    return parse_api_keys(entries)


def is_loopback(host: str) -> bool:
    if host in ("localhost", ""):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


# ── rate limiting ─────────────────────────────────────────────────────────────


@dataclass
class _Bucket:
    tokens: float
    updated: float


class RateLimiter:
    """Token bucket per client: *per_minute* sustained, up to *burst* at once.

    In-process only: with several replicas, each enforces its own limit, so put a shared limiter
    (API gateway, ingress) in front for a strict global quota.
    """

    def __init__(self, per_minute: int, burst: int | None = None, max_clients: int = 50_000,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.rate = per_minute / 60.0
        self.burst = float(burst or max(1, per_minute // 2))
        self.max_clients = max_clients
        self.clock = clock
        self._buckets: OrderedDict[str, _Bucket] = OrderedDict()

    def check(self, client: str) -> float:
        """0 when the request may proceed, else the seconds to wait."""
        now = self.clock()
        bucket = self._buckets.pop(client, None) or _Bucket(self.burst, now)
        bucket.tokens = min(self.burst, bucket.tokens + (now - bucket.updated) * self.rate)
        bucket.updated = now
        self._buckets[client] = bucket  # most recently used last
        while len(self._buckets) > self.max_clients:
            self._buckets.popitem(last=False)
        if bucket.tokens >= 1:
            bucket.tokens -= 1
            return 0.0
        return (1 - bucket.tokens) / self.rate


# ── middleware ────────────────────────────────────────────────────────────────


class PublicGateway:
    """ASGI middleware: health check, then API-key auth, then rate limiting."""

    def __init__(self, app: ASGIApp, *, api_key_digests: list[str],
                 limiter: RateLimiter | None, info: dict[str, Any] | None = None) -> None:
        self.app = app
        self.info = info
        self.digests = [bytes.fromhex(d) for d in api_key_digests]
        self.limiter = limiter

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)  # lifespan
            return
        if scope["path"] == HEALTH_PATH and scope["method"] in ("GET", "HEAD"):
            await _json(send, 200, {"status": "ok"})
            return
        if scope["path"] == "/" and scope["method"] in ("GET", "HEAD") and self.info:
            await _json(send, 200, self.info)
            return

        client = _client_ip(scope)
        if self.digests:
            key_id = self._authenticate(scope)
            if key_id is None:
                await _json(send, 401, {"error": "missing or invalid API key"},
                            [(b"www-authenticate", b'Bearer realm="record-mcp"')])
                return
            client = f"key:{key_id}"
            scope.setdefault("state", {})["client_id"] = client

        if self.limiter is not None:
            wait = self.limiter.check(client)
            if wait > 0:
                await _json(send, 429, {"error": "rate limit exceeded"},
                            [(b"retry-after", str(math.ceil(wait)).encode())])
                return
        await self.app(scope, receive, send)

    def _authenticate(self, scope: Scope) -> str | None:
        """A short id for the matching key, or None."""
        headers = dict(scope.get("headers") or [])
        token = None
        auth = headers.get(b"authorization", b"").decode("latin-1")
        if auth[:7].lower() == "bearer ":
            token = auth[7:].strip()
        elif b"x-api-key" in headers:
            token = headers[b"x-api-key"].decode("latin-1").strip()
        if not token:
            return None
        presented = hashlib.sha256(token.encode("utf-8")).digest()
        match = None
        for digest in self.digests:  # no early exit: constant time in the number of keys
            if hmac.compare_digest(presented, digest):
                match = digest
        return match.hex()[:12] if match is not None else None


def _client_ip(scope: Scope) -> str:
    # uvicorn rewrites scope["client"] from X-Forwarded-For for trusted proxies only
    # (--forwarded-allow-ips), so this is safe to key on.
    client = scope.get("client")
    return f"ip:{client[0]}" if client else "ip:unknown"


async def _json(send: Send, status: int, body: dict[str, Any],
                headers: list[tuple[bytes, bytes]] | None = None) -> None:
    payload = json.dumps(body).encode()
    await send({
        "type": "http.response.start",
        "status": status,
        "headers": [(b"content-type", b"application/json"),
                    (b"content-length", str(len(payload)).encode()),
                    (b"cache-control", b"no-store"),
                    *(headers or [])],
    })
    await send({"type": "http.response.body", "body": payload})


# ── app factory and runner ────────────────────────────────────────────────────


def build_http_app(
    server: Any,
    *,
    path: str = "/mcp",
    max_body_bytes: int = 16 * 1024 * 1024,
    allowed_hosts: list[str] | None = None,
    api_key_digests: list[str] | None = None,
    rate_limit_per_minute: int = 0,
    rate_limit_burst: int | None = None,
    host: str = "127.0.0.1",
    info: dict[str, Any] | None = None,
) -> ASGIApp:
    """The SDK's stateless Streamable HTTP app wrapped in :class:`PublicGateway`."""
    from mcp.server.transport_security import TransportSecuritySettings

    security = (
        TransportSecuritySettings(enable_dns_rebinding_protection=True,
                                  allowed_hosts=allowed_hosts)
        if allowed_hosts else None
    )
    app = server.streamable_http_app(
        streamable_http_path=path,
        json_response=True,
        stateless_http=True,
        max_request_body_size=max_body_bytes,
        transport_security=security,
        host=host,
    )
    limiter = (RateLimiter(rate_limit_per_minute, rate_limit_burst)
               if rate_limit_per_minute > 0 else None)
    return PublicGateway(app, api_key_digests=api_key_digests or [], limiter=limiter, info=info)


def run_http(app: ASGIApp, *, host: str, port: int, forwarded_allow_ips: str | None) -> None:
    import uvicorn

    uvicorn.run(
        app,
        host=host,
        port=port,
        log_level="info",
        proxy_headers=True,
        forwarded_allow_ips=forwarded_allow_ips or "127.0.0.1",
        server_header=False,
    )
