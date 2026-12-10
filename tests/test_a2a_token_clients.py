"""#233: /a2a/token issues service tokens only to configured clients.

`A2A_CLIENTS` lists `client_id:client_secret` pairs. Unset, no client gets a
token. In production the signing secret must be set and not the dev default,
checked on every sign and verify so every entry point is gated.
"""

import pytest
from httpx import ASGITransport, AsyncClient
from jose import jwt

from app.a2a import auth as a2a_auth

CLIENTS = "agent-x:s3cret-x,agent-y:s3cret-y"  # pragma: allowlist secret


@pytest.fixture
def fake_audit_redis():
    import fakeredis.aioredis

    from app.security import audit_middleware as am

    client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    previous = am._audit_redis
    am.set_audit_redis(client)
    yield client
    am.set_audit_redis(previous)


async def _post_token(body):
    from app.main import app

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.post("/a2a/token", json=body)


@pytest.mark.asyncio
async def test_matching_id_and_secret_no_longer_get_a_token(monkeypatch, fake_audit_redis):
    monkeypatch.setenv("A2A_CLIENTS", CLIENTS)
    response = await _post_token({"client_id": "x", "client_secret": "x"})
    assert response.status_code == 401, response.text


@pytest.mark.asyncio
async def test_a_configured_client_gets_a_token_that_opens_mcp(monkeypatch, fake_audit_redis):
    monkeypatch.setenv("A2A_CLIENTS", CLIENTS)
    response = await _post_token(
        {"client_id": "agent-y", "client_secret": "s3cret-y"}  # pragma: allowlist secret
    )
    assert response.status_code == 200, response.text
    assert a2a_auth.verify_service_token(response.json()["access_token"]) == "agent-y"


@pytest.mark.parametrize(
    "client_id,client_secret",
    [
        ("agent-x", "s3cret-y"),  # another client's secret
        ("agent-x", "agent-x"),  # id == secret
        ("agent-x", ""),
        ("", ""),
        ("unknown", "s3cret-x"),
    ],
)
def test_wrong_credentials_get_no_token(monkeypatch, client_id, client_secret):
    monkeypatch.setenv("A2A_CLIENTS", CLIENTS)
    assert a2a_auth.issue_token(client_id, client_secret) is None


def test_no_configured_clients_means_no_tokens(monkeypatch):
    monkeypatch.delenv("A2A_CLIENTS", raising=False)
    assert a2a_auth.issue_token("agent-x", "agent-x") is None


@pytest.mark.parametrize(
    "claims",
    [
        {"sub": ""},
        {"sub": "  "},
        {},
        {"sub": "agent-x", "exp": "MISSING"},
        {"sub": "agent-x", "exp": None},
        {"sub": "agent-x", "nbf": None},
    ],
)
def test_a_token_without_a_usable_sub_or_exp_is_not_a_principal(monkeypatch, claims):
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    claims = {"exp": 9999999999, **claims}
    if claims["exp"] == "MISSING":
        del claims["exp"]
    token = jwt.encode(claims, a2a_auth.get_a2a_jwt_secret(), algorithm="HS256")
    assert a2a_auth.verify_service_token(token) is None


@pytest.mark.parametrize("value", [None, "devsecret"])
def test_production_refuses_an_unset_or_default_secret(monkeypatch, value):
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("A2A_CLIENTS", CLIENTS)
    if value is None:
        monkeypatch.delenv("A2A_JWT_SECRET", raising=False)
    else:
        monkeypatch.setenv("A2A_JWT_SECRET", value)

    with pytest.raises(RuntimeError, match="A2A_JWT_SECRET"):
        a2a_auth.issue_token("agent-x", "s3cret-x")
    with pytest.raises(RuntimeError, match="A2A_JWT_SECRET"):
        a2a_auth.verify_service_token("any.token.value")


def test_production_accepts_a_real_secret(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("A2A_CLIENTS", CLIENTS)
    monkeypatch.setenv("A2A_JWT_SECRET", "a-real-secret-value")  # pragma: allowlist secret
    token = a2a_auth.issue_token("agent-x", "s3cret-x")
    assert a2a_auth.verify_service_token(token) == "agent-x"


@pytest.mark.asyncio
async def test_production_startup_refuses_an_unset_secret(monkeypatch):
    from app import main

    async def no_db():
        return None

    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.delenv("A2A_JWT_SECRET", raising=False)
    monkeypatch.setattr(main, "init_db", no_db)
    monkeypatch.setattr(main, "assert_encryption_key_present_if_production", lambda: None)
    monkeypatch.setattr(main, "get_jwt_secret_key", lambda: "a-real-jwt-secret")
    with pytest.raises(RuntimeError, match="A2A_JWT_SECRET"):
        async with main.lifespan(main.app):
            pass
