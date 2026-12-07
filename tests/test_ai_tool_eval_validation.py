from __future__ import annotations

import pytest

from scripts.validate_ai_tool_eval_cases import validate


@pytest.mark.asyncio
async def test_offline_ai_eval_cases_match_registered_server_contract():
    report = await validate()

    assert report["status"] == "PASS"
    assert report["model_call"] is False
    assert report["trading_enabled"] is False
    assert report["missing_tools"] == []
    assert report["missing_prompts"] == []
    assert report["unsafe_cases"] == []
    assert report["argument_tools_without_sequence"] == []
