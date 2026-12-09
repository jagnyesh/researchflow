"""
Integration test: verify audit middleware is installed in the FastAPI app
and that the drain task starts in lifespan (Sprint 6.1 Phase 2.2 - Issue #1).
"""

import os
import json
import pytest
import fakeredis.aioredis

# Disable orchestrator boot for fast app startup in tests.
os.environ["ENABLE_ORCHESTRATOR"] = "false"

from app.security import audit_middleware as am


@pytest.fixture
async def fake_audit_redis():
    client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    previous = am._audit_redis
    am.set_audit_redis(client)
    yield client
    am.set_audit_redis(previous)
    await client.aclose()


@pytest.mark.asyncio
async def test_audit_middleware_is_installed_on_app():
    """Sanity check: app.user_middleware contains the audit middleware."""
    from app.main import app

    middleware_funcs = []
    for mw in app.user_middleware:
        # FastAPI/Starlette stores middleware as Middleware(cls, **kwargs)
        # For @app.middleware('http') decorated functions, kwargs has 'dispatch'
        kwargs = getattr(mw, "kwargs", {}) or {}
        dispatch = kwargs.get("dispatch")
        if dispatch is not None:
            middleware_funcs.append(dispatch)

    assert (
        am.audit_middleware in middleware_funcs
    ), f"audit_middleware not found in app.user_middleware: {middleware_funcs}"


@pytest.mark.asyncio
async def test_a2a_token_endpoint_is_reachable_through_middleware(fake_audit_redis, monkeypatch):
    """Bootstrap: /a2a/token is the credential-issuance endpoint. Default-deny
    + middleware-side service-token decode would 401 every caller because the
    caller has no token yet — this test guards against that regression.
    """
    from httpx import AsyncClient, ASGITransport
    from app.main import app

    monkeypatch.setenv("A2A_CLIENTS", "agent-x:agent-x-secret")  # pragma: allowlist secret
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # A client configured in A2A_CLIENTS (#233)
        response = await client.post(
            "/a2a/token",
            json={
                "client_id": "agent-x",
                "client_secret": "agent-x-secret",
            },  # pragma: allowlist secret
        )
    assert response.status_code == 200, f"got {response.status_code}: {response.text}"
    assert "access_token" in response.json()


@pytest.mark.asyncio
async def test_phi_route_enqueues_pre_and_post_via_real_app(fake_audit_redis):
    """Hit a real PHI route on app.main:app and assert pre+post events."""
    from datetime import timedelta
    from httpx import AsyncClient, ASGITransport
    from app.main import app
    from app.security.auth import create_access_token

    token = create_access_token(
        {"sub": "user@example.com", "user_id": "user-7", "role": "researcher"},
        expires_delta=timedelta(minutes=5),
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get(
            "/research/",
            headers={"authorization": f"Bearer {token}"},
        )

    assert response.status_code == 200
    queue_len = await fake_audit_redis.llen(am.AUDIT_QUEUE_KEY)
    assert queue_len == 2
    pre = json.loads(await fake_audit_redis.lpop(am.AUDIT_QUEUE_KEY))
    post = json.loads(await fake_audit_redis.lpop(am.AUDIT_QUEUE_KEY))
    assert pre["event_type"] == "PHI_ACCESS_REQUESTED"
    assert pre["user_id"] == "user-7"
    assert post["event_type"] == "PHI_ACCESS_COMPLETED"
    assert post["status_code"] == 200


@pytest.mark.asyncio
async def test_sql_query_route_is_removed(fake_audit_redis):
    """#234, ADR 0037: no route runs caller-supplied SQL against the HAPI database."""
    from datetime import timedelta
    from httpx import AsyncClient, ASGITransport
    from app.main import app
    from app.security.auth import create_access_token

    token = create_access_token(
        {"sub": "admin@example.com", "user_id": "admin-1", "role": "admin"},
        expires_delta=timedelta(minutes=5),
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/sql_query",
            json={"sql": "SELECT 1"},
            headers={"authorization": f"Bearer {token}"},
        )

    assert response.status_code in (404, 405)
