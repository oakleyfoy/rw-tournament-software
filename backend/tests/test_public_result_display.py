"""Public draw text uses the stored final result, not bracket advancement."""

from types import SimpleNamespace

from app.routes.public import _public_match_status, _public_score_display
from app.services.score_parser import display_match_result


def test_winner_first_score_stays_with_the_winner_for_either_side():
    team_one = {"display": "8-3", "actual": "8-3", "entry": "winner"}
    team_two = {"display": "8-5", "actual": "8-5", "entry": "winner"}
    assert display_match_result(team_one) == "8-3"
    assert display_match_result(team_two) == "8-5"


def test_historical_team_position_score_flips_when_the_right_side_won():
    assert display_match_result({"display": "3-8"}) == "8-3"
    assert display_match_result("4-6, 6-4, 3-6") == "6-4, 4-6, 6-3"


def test_default_and_retirement_keep_the_recorded_score():
    assert display_match_result(
        {"display": "DEFAULT", "actual": "8-0", "entry": "winner"}
    ) == "Default Win 8-0"
    assert display_match_result({"display": "DEFAULT", "entry": "winner"}) == "Default Win"
    assert display_match_result(
        {"display": "4-1 (RET)", "actual": "4-1", "entry": "winner"}
    ) == "4-1 Retired"
    assert display_match_result("Retired") == "Retired"


def test_draw_status_follows_the_stored_final_result():
    finalized = SimpleNamespace(runtime_status="FINAL", status="scheduled")
    assert _public_match_status(finalized, True) == "FINAL"
    assert _public_score_display(
        {"display": "8-4", "actual": "8-4", "entry": "winner"},
        final=True,
    ) == "8-4"

    advanced_only = SimpleNamespace(
        runtime_status="SCHEDULED",
        status="scheduled",
        winner_team_id=12,
    )
    assert _public_match_status(advanced_only, True) == "SCHEDULED"
    assert _public_score_display({"display": "8-4"}, final=False) is None

    reversed_match = SimpleNamespace(runtime_status="SCHEDULED", status="scheduled")
    assert _public_match_status(reversed_match, True) == "SCHEDULED"
