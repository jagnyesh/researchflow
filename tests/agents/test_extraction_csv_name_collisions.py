"""#499: two data elements that would write the same CSV fail before any query runs.

Extends ADR 0038's up-front name check. Rows are synthetic; the SQL layer is
stubbed and `FileStorageService` writes to a temporary delivery directory.
"""

import logging

import pytest

from tests.agents.test_extraction_csv_package import (  # noqa: F401  (delivery_dir is autouse)
    _agent,
    _context,
    _written,
    delivery_dir,
)

DEMOGRAPHICS_FORM_LABEL = "Demographics (age, gender, race)"


@pytest.mark.asyncio
@pytest.mark.parametrize("task", ["extract_data", "extract_preview"])
@pytest.mark.parametrize(
    "elements, expected",
    [
        ([DEMOGRAPHICS_FORM_LABEL, "Lab B", "Demographics"], "positions 1 and 3"),
        # The requirements agent's fallback list names a lowercase "demographics".
        ([DEMOGRAPHICS_FORM_LABEL, "demographics"], "positions 1 and 2"),
        (["Lab B", "all_data_combined"], "position 2"),
        (["Lab B", "ALL_DATA_COMBINED"], "position 2"),
        (["Lab A", "Lab B", "lab a"], "positions 1 and 3"),
        # The same name, composed and decomposed, as macOS's filesystem matches them.
        (["Café", "Café"], "positions 1 and 2"),
    ],
    ids=[
        "demographics",
        "demographics-lowercase",
        "combined",
        "combined-case",
        "case",
        "unicode-normalization",
    ],
)
async def test_elements_that_write_one_file_fail_before_anything_runs(
    monkeypatch, delivery_dir, caplog, task, elements, expected
):
    calls = []
    agent = _agent(monkeypatch, calls)
    caplog.set_level(logging.DEBUG)

    with pytest.raises(ValueError) as raised:
        await agent.execute_task(task, _context(elements))

    assert calls == []
    assert _written(delivery_dir) == set()
    assert expected in str(raised.value)
    assert expected in caplog.text
    for text in (str(raised.value), caplog.text):
        for name in elements:
            if name != "Lab B":
                assert name.lower() not in text.lower()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "elements",
    [
        # The demographic elements share Demographics.csv by design.
        [DEMOGRAPHICS_FORM_LABEL, "Family name", "date of birth"],
        # An LLM-normalized "Demographics" with no form label beside it writes it alone.
        ["Demographics", "Lab A"],
        # A repeated name is one element: extraction keys its rows by name.
        ["Lab A", "Lab A"],
    ],
    ids=["demographic-group", "demographics-alone", "repeated-name"],
)
async def test_elements_that_dont_collide_still_extract(monkeypatch, delivery_dir, elements):
    result = await _agent(monkeypatch, []).execute_task("extract_data", _context(elements))

    listed = [f["filename"] for f in result["data_package"]["formatted_data"]["files"]]
    assert len(listed) == len(set(listed)), listed
    assert set(listed) == _written(delivery_dir)
