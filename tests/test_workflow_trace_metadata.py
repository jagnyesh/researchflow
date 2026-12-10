"""The FullWorkflow trace carries a state count derived from the declared lifecycle (#453).

Asserts on the run the tracer is handed, not on a live LangSmith trace: a fake
client records what ``run`` would send, so no network or LLM call happens.
"""

from unittest.mock import MagicMock

import pytest
from langsmith import tracing_context

from app.database.workflow_states import WorkflowState
from app.langchain_orchestrator.langgraph_workflow import FullWorkflow


class _StubGraph:
    async def ainvoke(self, initial_state, config=None):
        return {**initial_state, "current_state": "complete"}


@pytest.mark.asyncio
async def test_trace_metadata_total_states_is_the_registry_count():
    workflow = object.__new__(FullWorkflow)  # skip agent wiring; run() needs only these two
    workflow.compiled_graph = _StubGraph()
    workflow.persistence = None

    client = MagicMock()
    with tracing_context(enabled=True, client=client):
        await workflow.run({"request_id": "REQ-453", "current_state": "new_request"})

    sent = [c.kwargs for c in client.create_run.call_args_list]
    full = [s for s in sent if s.get("name") == "ResearchFlow_FullWorkflow"]
    assert full, f"no FullWorkflow run reached the client: {sent}"
    assert full[0]["extra"]["metadata"]["total_states"] == len(WorkflowState)
