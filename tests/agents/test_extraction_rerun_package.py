"""#503: a rerun of extraction leaves no earlier run's CSV or ZIP in the delivery directory.

Follows ADR 0038. Rows are synthetic; the SQL layer is stubbed and
`FileStorageService` writes to a temporary delivery directory.
"""

import pytest

from tests.agents.test_extraction_csv_package import (  # noqa: F401  (delivery_dir is autouse)
    REQUEST_ID,
    _agent,
    _context,
    _row,
    _Unwritable,
    _written,
    delivery_dir,
)

FIRST_RUN = ["Diagnoses (ICD codes)", "Procedures (CPT, HCPCS codes)", "Lab Results (LOINC codes)"]
EARLIER_ZIP = f"{REQUEST_ID}_data_package.zip"


async def _first_run(monkeypatch, delivery_dir) -> set:
    await _agent(monkeypatch, []).execute_task("extract_data", _context(FIRST_RUN))
    # A download zipped the first package.
    (delivery_dir / REQUEST_ID / EARLIER_ZIP).write_bytes(b"synthetic")
    written = _written(delivery_dir)
    assert {f"{e}.csv" for e in FIRST_RUN} | {"all_data_combined.csv", EARLIER_ZIP} == written
    return written


@pytest.mark.asyncio
async def test_a_successful_rerun_leaves_only_its_own_files(monkeypatch, delivery_dir):
    await _first_run(monkeypatch, delivery_dir)
    agent = _agent(monkeypatch, [])

    # The rerun drops the last element and finds no rows for the second.
    async def element(data_element, patient_ids, time_period):
        return [] if data_element == FIRST_RUN[1] else [_row(data_element)]

    monkeypatch.setattr(agent, "_extract_data_element", element)
    result = await agent.execute_task("extract_data", _context(FIRST_RUN[:2]))

    listed = {f["filename"] for f in result["data_package"]["formatted_data"]["files"]}
    assert listed == {f"{FIRST_RUN[0]}.csv", "all_data_combined.csv"}
    assert _written(delivery_dir) == listed


@pytest.mark.asyncio
async def test_a_rerun_that_fails_writing_leaves_no_earlier_csv(monkeypatch, delivery_dir):
    await _first_run(monkeypatch, delivery_dir)
    agent = _agent(monkeypatch, [])

    # The last element's write fails, so the rerun never reaches all_data_combined.csv.
    async def element(data_element, patient_ids, time_period):
        row = _row(data_element)
        if data_element == FIRST_RUN[-1]:
            return [row, {**row, "value_string": _Unwritable()}]
        return [row]

    monkeypatch.setattr(agent, "_extract_data_element", element)
    with pytest.raises(RuntimeError):
        await agent.execute_task("extract_data", _context(FIRST_RUN))

    assert _written(delivery_dir) == set()


@pytest.mark.asyncio
async def test_a_rerun_that_fails_querying_leaves_no_earlier_csv(monkeypatch, delivery_dir):
    await _first_run(monkeypatch, delivery_dir)
    agent = _agent(monkeypatch, [])

    async def cohort(sql, params):
        raise RuntimeError("synthetic query failure")

    monkeypatch.setattr(agent, "_execute_phenotype_query", cohort)
    with pytest.raises(RuntimeError):
        await agent.execute_task("extract_data", _context(FIRST_RUN))

    assert _written(delivery_dir) == set()


@pytest.mark.asyncio
async def test_a_preview_leaves_the_package_alone(monkeypatch, delivery_dir):
    written = await _first_run(monkeypatch, delivery_dir)

    await _agent(monkeypatch, []).execute_task("extract_preview", _context(FIRST_RUN))

    assert _written(delivery_dir) == written
