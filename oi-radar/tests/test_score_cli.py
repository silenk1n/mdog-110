from tools import score_cli
from telegram_bot.commands import cmd_risk, cmd_top
import pytest


class _ScorePool:
    async def fetch(self, _query):
        return [
            {"symbol": "AAAUSDT", "opportunity": 3, "short_build_risk": 9, "control_risk": 1},
            {"symbol": "BBBUSDT", "opportunity": 7, "short_build_risk": 4, "control_risk": 6},
            {"symbol": "CCCUSDT", "opportunity": 5, "short_build_risk": 2, "control_risk": 3},
        ]


def test_score_cli_parser_choices_are_wired():
    assert hasattr(score_cli, "run")
    assert hasattr(score_cli, "_main")


@pytest.mark.asyncio
async def test_cmd_top_uses_requested_limit_in_title():
    text = await cmd_top(_ScorePool(), n=2)

    assert "Top 2" in text
    assert "AAAUSDT" not in text


@pytest.mark.asyncio
async def test_cmd_risk_uses_requested_limit_in_title():
    text = await cmd_risk(_ScorePool(), n=2)

    assert "Top 2" in text
    assert "CCCUSDT" not in text
