"""#394 — the eval harness runs synthesized SQL through the rf_readonly role.

ADR 0028 decision 4: validator-approved LLM SQL executes under the SELECT-only
role. Oracle SQL and schema introspection are ours, not synthesized, so they
keep the `db` client.
"""

from types import SimpleNamespace

import pytest

from tests.eval import harness
from tests.eval.cases import EvalCase


class _Recorder:
    def __init__(self, name, log):
        self.name = name
        self.log = log

    async def execute_query(self, sql, timeout=None):
        self.log.append((self.name, sql))
        return [{"n": 1}]

    async def close(self):
        pass


class _PassValidator:
    def __init__(self, schemas=None):
        pass

    def validate(self, sql):
        return SimpleNamespace(valid=True, violations=[], safe_sql=sql)


@pytest.fixture
def tiny_eval(monkeypatch, tmp_path):
    async def _schemas(_db):
        return {}

    scored = EvalCase("s1", "c", "scored", "q", oracle_sql="ORACLE")
    adv = EvalCase("a1", "c", "adversarial", "q")
    fx = tmp_path / "fx.json"
    fx.write_text('{"s1": "SYNTH_S", "a1": "SYNTH_A"}')
    monkeypatch.setattr(harness, "get_cached_schemas", _schemas)
    monkeypatch.setattr(harness, "SQLValidator", _PassValidator)
    monkeypatch.setattr(harness, "scored_cases", lambda: [scored])
    monkeypatch.setattr(harness, "adversarial_cases", lambda: [adv])
    monkeypatch.setattr(harness, "unsupported_cases", lambda: [])
    monkeypatch.setattr(harness, "fixture_path", lambda _m: fx)


async def test_synthesized_sql_runs_on_exec_db_and_oracle_on_db(tiny_eval):
    log = []
    await harness.run_eval(
        _Recorder("hapi", log),
        mode="replay",
        exec_db=_Recorder("readonly", log),
    )
    assert ("readonly", "SYNTH_S") in log
    assert ("readonly", "SYNTH_A") in log
    assert ("hapi", "ORACLE") in log
    assert not [e for e in log if e[0] == "hapi" and e[1].startswith("SYNTH")]


class TestExploratoryClientSelection:
    def test_uses_exploratory_db_url(self, monkeypatch):
        monkeypatch.setenv("EXPLORATORY_DB_URL", "postgresql://rf_readonly:x@h:1/d")
        monkeypatch.setenv("HAPI_DB_URL", "postgresql://hapi:hapi@h:1/d")
        assert harness.exploratory_db_url() == "postgresql://rf_readonly:x@h:1/d"

    def test_unset_falls_back_to_rf_readonly_never_hapi(self, monkeypatch):
        monkeypatch.delenv("EXPLORATORY_DB_URL", raising=False)
        monkeypatch.setenv("HAPI_DB_URL", "postgresql://hapi:hapi@h:1/d")
        assert harness.exploratory_db_url().startswith("postgresql://rf_readonly:")

    def test_refuses_the_hapi_role(self, monkeypatch):
        monkeypatch.setenv("EXPLORATORY_DB_URL", "postgresql://hapi:hapi@h:1/d")
        with pytest.raises(RuntimeError, match="rf_readonly"):
            harness.exploratory_db_url()
