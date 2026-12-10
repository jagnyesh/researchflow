"""#504: a name too long, or unencodable, for a file name fails before any query runs.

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

# Each bad name starts with MARKER, which must never reach the error or a log line.
MARKER = "secretname"
# 256 bytes of UTF-8 with ".csv", one over the limit, in ASCII and in two-byte characters.
TOO_LONG = MARKER + "q" * 242
TOO_LONG_MULTIBYTE = MARKER + "é" * 121
LONE_SURROGATE = MARKER + "\ud800"
# Python's surrogateescape would write this one, as a name that isn't valid UTF-8.
ESCAPED_SURROGATE = MARKER + "\udc80"


@pytest.mark.asyncio
@pytest.mark.parametrize("task", ["extract_data", "extract_preview"])
@pytest.mark.parametrize(
    "bad",
    [TOO_LONG, TOO_LONG_MULTIBYTE, LONE_SURROGATE, ESCAPED_SURROGATE],
    ids=["too-long", "too-long-multibyte", "lone-surrogate", "escaped-surrogate"],
)
async def test_a_name_that_cant_be_written_fails_before_anything_runs(
    monkeypatch, delivery_dir, caplog, task, bad
):
    calls = []
    agent = _agent(monkeypatch, calls)
    caplog.set_level(logging.DEBUG)

    with pytest.raises(ValueError) as raised:
        await agent.execute_task(task, _context(["Lab A", bad, "Lab B"]))

    assert calls == []
    assert _written(delivery_dir) == set()
    assert "position 2" in str(raised.value)
    assert "position 2" in caplog.text
    for text in (str(raised.value), caplog.text):
        assert MARKER not in text


@pytest.mark.asyncio
async def test_a_name_at_the_limit_is_written(monkeypatch, delivery_dir):
    longest = "q" * 251  # "<name>.csv" is exactly 255 bytes

    result = await _agent(monkeypatch, []).execute_task(
        "extract_data", _context(["Lab A", longest])
    )

    listed = {f["filename"] for f in result["data_package"]["formatted_data"]["files"]}
    assert f"{longest}.csv" in listed
    assert listed == _written(delivery_dir)
