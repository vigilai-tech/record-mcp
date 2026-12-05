"""Public HTTP hosting: health check, API-key auth, rate limiting, and MCP over HTTP."""

import hashlib

import pytest
from conftest import example
from starlette.testclient import TestClient

from record_mcp.http import (
    ConfigError,
    PublicGateway,
    RateLimiter,
    build_http_app,
    is_loopback,
    parse_api_keys,
)
from record_mcp.server import build_server

KEY = "test-key-0123456789abcdef"
MCP_HEADERS = {"accept": "application/json, text/event-stream",
               "content-type": "application/json"}


async def _ok(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


def _gateway(**kw) -> TestClient:
    kw.setdefault("api_key_digests", parse_api_keys([KEY]))
    kw.setdefault("limiter", None)
    return TestClient(PublicGateway(_ok, **kw))


def test_health_needs_no_key():
    r = _gateway().get("/healthz")
    assert r.status_code == 200 and r.json() == {"status": "ok"}


@pytest.mark.parametrize("headers", [{}, {"authorization": "Bearer wrong-key-000000000"},
                                     {"authorization": "Basic " + KEY}])
def test_rejects_missing_or_bad_key(headers):
    r = _gateway().post("/mcp", headers=headers)
    assert r.status_code == 401 and "bearer" in r.headers["www-authenticate"].lower()


@pytest.mark.parametrize("headers", [{"authorization": f"Bearer {KEY}"},
                                     {"authorization": f"bearer {KEY}"},
                                     {"x-api-key": KEY}])
def test_accepts_valid_key(headers):
    assert _gateway().post("/mcp", headers=headers).status_code == 200


def test_hashed_key_entries():
    digest = hashlib.sha256(KEY.encode()).hexdigest()
    client = _gateway(api_key_digests=parse_api_keys([f"sha256:{digest}", "# comment", ""]))
    assert client.post("/mcp", headers={"x-api-key": KEY}).status_code == 200


@pytest.mark.parametrize("entries, message", [(["short"], "at least 16"),
                                              (["sha256:abc"], "64 hex")])
def test_bad_key_entries(entries, message):
    with pytest.raises(ConfigError, match=message):
        parse_api_keys(entries)


def test_rate_limit_returns_429_per_key():
    other = "other-key-0123456789abcdef"
    client = _gateway(api_key_digests=parse_api_keys([KEY, other]),
                      limiter=RateLimiter(per_minute=60, burst=2, clock=lambda: 0.0))
    codes = [client.post("/mcp", headers={"x-api-key": KEY}).status_code for _ in range(3)]
    assert codes == [200, 200, 429]
    limited = client.post("/mcp", headers={"x-api-key": KEY})
    assert limited.headers["retry-after"] == "1"
    assert client.post("/mcp", headers={"x-api-key": other}).status_code == 200


def test_rate_limiter_refills():
    now = [0.0]
    limiter = RateLimiter(per_minute=60, burst=1, clock=lambda: now[0])
    assert limiter.check("a") == 0 and limiter.check("a") > 0
    now[0] = 1.0
    assert limiter.check("a") == 0


def test_loopback_detection():
    assert is_loopback("127.0.0.1") and is_loopback("::1") and is_loopback("localhost")
    assert not is_loopback("0.0.0.0") and not is_loopback("10.0.0.5")


def test_mcp_tool_call_over_http(catalog):
    server = build_server(allow_file_input=False, catalog=catalog, max_traces=10)
    app = build_http_app(server, api_key_digests=parse_api_keys([KEY]),
                         allowed_hosts=["testserver"], rate_limit_per_minute=600)
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "check_trace",
                       "arguments": {"trace": example("aml_triage.json"),
                                     "jurisdictions": ["us"]}}}
    with TestClient(app) as client:
        assert client.post("/mcp", json=call, headers=MCP_HEADERS).status_code == 401
        r = client.post("/mcp", json=call, headers={**MCP_HEADERS, "x-api-key": KEY})
    assert r.status_code == 200, r.text
    result = r.json()["result"]
    assert result["structuredContent"]["status"] == "pass"


def test_landing_info_without_auth():
    client = _gateway(info={"name": "record-mcp", "mcp_endpoint": "/mcp"})
    assert client.get("/").json()["mcp_endpoint"] == "/mcp"
    assert client.get("/other").status_code == 401


def test_open_server_needs_no_key():
    assert _gateway(api_key_digests=[]).post("/mcp").status_code == 200


def test_no_auth_env_allows_public_bind(monkeypatch):
    from record_mcp.cli import _parser

    monkeypatch.setenv("RECORD_MCP_NO_AUTH", "1")
    assert _parser().parse_args(["serve"]).no_auth is True
