"""#303: a request state rebuilt from the database keeps the phenotype warnings.

phenotype_agent stores `warnings` and `recommendations` in `FeasibilityReport`. The state
rebuilt from the row (after a restart, when the checkpointer no longer holds it) dropped
both, so the reviewer at the G2 gate saw an approval card with no warnings. Real
`WorkflowPersistence` and the real (test) SQLite database; no mocks. All data is synthetic.
"""

import uuid

import pytest

from app.agents.phenotype_agent import PhenotypeValidationAgent
from app.database import ResearchRequest, get_db_session, init_db
from app.langchain_orchestrator.persistence import WorkflowPersistence

WARNINGS = [
    {
        "type": "low_cohort",
        "message": "Estimated cohort (3) smaller than requested minimum (10)",
        "suggestion": "Consider broadening inclusion criteria",
    }
]
RECOMMENDATIONS = [
    {"type": "broaden_criteria", "suggestion": "Consider broadening inclusion criteria"},
    {"type": "extend_time_period", "suggestion": "Consider extending the time period"},
]


async def _seed_request(request_id: str) -> None:
    await init_db()
    async with get_db_session() as session:
        session.add(
            ResearchRequest(
                id=request_id,
                researcher_name="Synthetic Researcher",
                researcher_email="r303@example.test",
                initial_request="synthetic",
                current_state="phenotype_review",
            )
        )


@pytest.mark.asyncio
async def test_rebuilt_state_carries_the_stored_warnings_and_recommendations():
    request_id = f"REQ-303-{uuid.uuid4().hex[:8].upper()}"
    await _seed_request(request_id)
    await PhenotypeValidationAgent()._save_feasibility_report(
        request_id,
        {
            "feasible": False,
            "feasibility_score": 0.4,
            "estimated_cohort_size": 3,
            "phenotype_sql": "SELECT 1",
            "warnings": WARNINGS,
            "recommendations": RECOMMENDATIONS,
        },
    )

    state = await WorkflowPersistence().load_workflow_state(request_id)

    assert state["warnings"] == WARNINGS
    assert state["recommendations"] == RECOMMENDATIONS


@pytest.mark.asyncio
async def test_rebuilt_state_without_a_report_has_empty_lists():
    request_id = f"REQ-303-{uuid.uuid4().hex[:8].upper()}"
    await _seed_request(request_id)

    state = await WorkflowPersistence().load_workflow_state(request_id)

    assert state["warnings"] == []
    assert state["recommendations"] == []
