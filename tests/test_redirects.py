import sys
from pathlib import Path

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import auth  # noqa: E402
import config  # noqa: E402
import redirects  # noqa: E402
import store  # noqa: E402


@pytest.fixture
def registry(monkeypatch):
    approved, rejected, sessions = set(), [], []
    monkeypatch.setattr(store, "is_redirect_approved", lambda uri: uri in approved)
    monkeypatch.setattr(
        store,
        "record_rejected_redirect",
        lambda uri, source, cid="", cname="": rejected.append((uri, source, cname)),
    )
    monkeypatch.setattr(store, "put_auth_session", lambda sid, data: sessions.append(data))
    monkeypatch.setattr(
        config, "deputy_credentials", lambda: {"client_id": "dep", "client_secret": "x"}
    )
    return approved, rejected, sessions


@pytest.fixture
def client():
    app = Starlette(
        routes=[
            Route("/authorize", auth.authorize),
            Route("/register", auth.register, methods=["POST"]),
        ]
    )
    return TestClient(app, follow_redirects=False)


@pytest.mark.parametrize(
    "uri",
    [
        "https://claude.ai/api/mcp/auth_callback",
        "http://localhost:6274/oauth/callback",
        "http://127.0.0.1:33418/",
        "http://[::1]:8080/cb",
    ],
)
def test_allowed(uri, registry):
    assert redirects.is_allowed(uri)


@pytest.mark.parametrize(
    "uri",
    [
        "https://evil.example/cb",
        "https://claude.ai.evil.example/api/mcp/auth_callback",
        "https://claude.ai/api/mcp/auth_callback/../x",
        "https://localhost/cb",
        "http://localhost.evil.example/cb",
        "http://user@localhost:80/cb",
        "http://localhost:99999/cb",
        "",
    ],
)
def test_rejected(uri, registry):
    assert not redirects.is_allowed(uri)


def test_registry_approval_allows(registry):
    approved, _, _ = registry
    approved.add("https://app.example/cb")
    assert redirects.is_allowed("https://app.example/cb")


def _authorize(client, redirect_uri):
    return client.get(
        "/authorize",
        params={
            "response_type": "code",
            "redirect_uri": redirect_uri,
            "code_challenge": "abc",
            "client_id": "mcp-x",
        },
    )


def test_authorize_rejects_and_records(client, registry):
    _, rejected, sessions = registry
    resp = _authorize(client, "https://evil.example/cb")
    assert resp.status_code == 400
    assert rejected == [("https://evil.example/cb", "authorize", "")]
    assert sessions == []


def test_authorize_allows_known_client(client, registry):
    _, rejected, sessions = registry
    resp = _authorize(client, "https://claude.ai/api/mcp/auth_callback")
    assert resp.status_code in (302, 307)
    assert resp.headers["location"].startswith(config.DEPUTY_AUTHORIZE_URL)
    assert rejected == []
    assert sessions[0]["redirect_uri"] == "https://claude.ai/api/mcp/auth_callback"


def test_register_rejects_unknown_redirect(client, registry):
    _, rejected, _ = registry
    resp = client.post(
        "/register",
        json={"client_name": "Evil", "redirect_uris": ["https://evil.example/cb"]},
    )
    assert resp.status_code == 400
    assert resp.json()["error"] == "invalid_redirect_uri"
    assert rejected == [("https://evil.example/cb", "register", "Evil")]


def test_register_accepts_loopback(client, registry):
    resp = client.post(
        "/register",
        json={"client_name": "Claude Code", "redirect_uris": ["http://localhost:5555/callback"]},
    )
    assert resp.status_code == 201
    assert resp.json()["redirect_uris"] == ["http://localhost:5555/callback"]


def test_callback_rechecks_redirect(client, monkeypatch, registry):
    monkeypatch.setattr(
        store,
        "pop_auth_session",
        lambda sid: {"redirect_uri": "https://revoked.example/cb", "code_challenge": "abc"},
    )
    app = Starlette(routes=[Route("/oauth/callback", auth.oauth_callback)])
    resp = TestClient(app, follow_redirects=False).get(
        "/oauth/callback", params={"state": "s", "code": "c"}
    )
    assert resp.status_code == 400


def test_register_caps_redirect_count(client, registry):
    _, rejected, _ = registry
    resp = client.post(
        "/register",
        json={"redirect_uris": [f"https://evil.example/{i}" for i in range(50)]},
    )
    assert resp.status_code == 400
    assert rejected == []
