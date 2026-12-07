import json

import pytest

from trader_api_mcp.execution.state import ExecutionJournal
from trader_api_mcp.models import ExecutionResult, ExecutionState


def test_invalid_result_does_not_replace_existing_journal_state(tmp_path):
    path = tmp_path / "journal.json"
    journal = ExecutionJournal(path)
    original = ExecutionResult(
        intent_id="original", operation="market_order", state=ExecutionState.UNKNOWN,
        message="Pending reconciliation",
    )
    journal.results["original"] = original
    path.write_text(json.dumps({"version": 1, "intents": {}, "results": {"bad": {}}}))

    with pytest.raises(RuntimeError, match="cannot be loaded safely"):
        journal.load()

    assert journal.results == {"original": original}


@pytest.mark.parametrize("collection", ["intents", "results"])
def test_non_object_record_is_not_silently_dropped(tmp_path, collection):
    path = tmp_path / "journal.json"
    journal = ExecutionJournal(path)
    payload = {"version": 1, "intents": {}, "results": {}}
    payload[collection] = {"unresolved": None}
    original = json.dumps(payload)
    path.write_text(original, encoding="utf-8")

    with pytest.raises(RuntimeError, match="cannot be loaded safely"):
        journal.load()

    assert path.read_text(encoding="utf-8") == original
