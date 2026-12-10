"""#248: only admin and data_steward decide approvals, as the signed-in user.

Real JWTs through the real auth dependency, real (test) database; no
dependency overrides or mocked sessions. The orchestrator is unset, so the
route records the decision through ApprovalService directly.
"""

import uuid

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.api import approvals
from app.database import Approval, ResearchRequest, get_db_session, init_db
from app.security.auth import create_access_token


def _token(email: str, role: str) -> dict:
    token = create_access_token({"sub": email, "user_id": f"USR-{role}", "role": role})
    return {"Authorization": f"Bearer {token}"}


async def _seed(owner_email: str) -> int:
    request_id = f"REQ-TEST-{uuid.uuid4().hex[:8].upper()}"
    async with get_db_session() as session:
        session.add(
            ResearchRequest(
                id=request_id,
                researcher_name="Synthetic Researcher",
                researcher_email=owner_email,
                initial_request="synthetic request text",
                current_state="phenotype_review",
            )
        )
        await session.flush()
        approval = Approval(
            request_id=request_id,
            approval_type="phenotype_sql",
            submitted_by="phenotype_agent",
            approval_data={"sql_query": "SELECT 1"},
            status="pending",
        )
        session.add(approval)
        await session.flush()
        return approval.id


async def _review(approval_id: int) -> tuple[str, str | None]:
    async with get_db_session() as session:
        approval = await session.get(Approval, approval_id)
        return approval.status, approval.reviewed_by


@pytest.fixture
async def setup(monkeypatch):
    await init_db()
    monkeypatch.setattr(approvals, "orchestrator", None)
    owner = f"owner-{uuid.uuid4().hex[:6]}@example.org"
    approval_id = await _seed(owner)

    app = FastAPI()
    app.include_router(approvals.router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client, owner, approval_id


@pytest.mark.asyncio
async def test_a_researcher_cannot_decide_an_approval_even_on_their_own_request(setup):
    client, owner, approval_id = setup

    response = await client.post(
        f"/approvals/{approval_id}/respond",
        json={"decision": "approve"},
        headers=_token(owner, "researcher"),
    )

    assert response.status_code == 403, response.text
    assert await _review(approval_id) == ("pending", None)


@pytest.mark.asyncio
async def test_a_researcher_naming_a_reviewer_cannot_decide_an_approval(setup):
    """The pre-#248 body shape: a researcher approved a gate under someone else's name."""
    client, owner, approval_id = setup

    response = await client.post(
        f"/approvals/{approval_id}/respond",
        json={"decision": "approve", "reviewer": "forged@example.org"},
        headers=_token(owner, "researcher"),
    )

    assert response.status_code == 403, response.text
    assert await _review(approval_id) == ("pending", None)


@pytest.mark.asyncio
async def test_no_token_cannot_decide_an_approval(setup):
    client, _, approval_id = setup

    response = await client.post(f"/approvals/{approval_id}/respond", json={"decision": "approve"})

    assert response.status_code in (401, 403), response.text
    assert await _review(approval_id) == ("pending", None)


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["admin", "data_steward"])
async def test_a_reviewer_role_decides_and_is_recorded_as_the_signed_in_user(setup, role):
    client, _, approval_id = setup
    reviewer = f"{role}-{uuid.uuid4().hex[:6]}@example.org"

    response = await client.post(
        f"/approvals/{approval_id}/respond",
        json={"decision": "reject", "notes": "not specific enough"},
        headers=_token(reviewer, role),
    )

    assert response.status_code == 200, response.text
    assert await _review(approval_id) == ("rejected", reviewer)


@pytest.mark.asyncio
async def test_the_body_cannot_name_the_reviewer(setup):
    client, _, approval_id = setup

    response = await client.post(
        f"/approvals/{approval_id}/respond",
        json={"decision": "approve", "reviewer": "someone-else@example.org"},
        headers=_token("steward@example.org", "data_steward"),
    )

    assert response.status_code == 422, response.text
    assert await _review(approval_id) == ("pending", None)
