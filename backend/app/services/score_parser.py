"""
Minimal score parser for standard tennis-style score strings.

Supports formats like:
  "8-4"           → 1 set, games 8-4
  "6-3 4-6 10-7"  → 3 sets, games summed
  "6-3, 4-6, 10-7" → comma-separated variant
  {"display": "8-4"} → extracts display string first

Returns None on parse failure (non-fatal).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple


@dataclass
class ParsedScore:
    sets: List[Tuple[int, int]]  # (team_a_games, team_b_games) per set
    team_a_sets_won: int
    team_b_sets_won: int
    team_a_games: int
    team_b_games: int


def _is_match_tiebreak_set(a: int, b: int) -> bool:
    """Regular-format 3rd-set match tiebreak should count as a set only, no games."""
    return (a, b) in ((1, 0), (0, 1))


def parse_score(score_json: Optional[Dict[str, Any]]) -> Optional[ParsedScore]:
    """Parse a score_json blob into structured set/game counts.

    Returns None if the score cannot be parsed.
    """
    if not score_json:
        return None

    raw: Optional[str] = None
    if isinstance(score_json, str):
        raw = score_json
    elif isinstance(score_json, dict):
        if "sets" in score_json and isinstance(score_json["sets"], list):
            return _parse_structured_sets(score_json["sets"])
        raw = str(score_json.get("actual") or score_json.get("display") or score_json.get("score") or "")
    if not raw or not raw.strip():
        return None

    cleaned = re.sub(r"\(\s*RET\s*\)", "", raw, flags=re.IGNORECASE).strip()
    return _parse_score_string(cleaned)


def validate_score_for_duration(score_text: str, duration_minutes: int) -> Tuple[bool, Optional[str]]:
    """Validate user-entered score text against the match scoring format.

    Duration mapping:
      <=35  -> PRO_SET_4
      <=60  -> PRO_SET_8
      >60   -> REGULAR (best-of-3 with 3rd set match tiebreak 1-0)
    """
    sets = _parse_sets_from_raw(score_text)
    if not sets:
        return False, "Invalid score format. Use scores like '8-6' or '6-4, 7-5'."

    modes = scoring_modes_for_duration(duration_minutes)
    if modes == ["PRO_SET_4"]:
        if not _is_valid_pro_set_4_match(sets):
            return False, ("Invalid score for 4-game pro set. Allowed set scores: 4-0, 4-1, 4-2, 5-3, or 5-4.")
        return True, None

    if modes == ["PRO_SET_8", "REGULAR"]:
        if _is_valid_pro_set_8_match(sets) or _is_valid_regular_match(sets):
            return True, None
        return False, (
            "Invalid score for this match. Allowed scores are either: "
            "8-game pro set (8-0 through 8-6, 9-7, 9-8) "
            "or regular scoring (6-0..6-4, 7-5, 7-6; if split, third set is 1-0)."
        )

    if modes == ["PRO_SET_8"]:
        if not _is_valid_pro_set_8_match(sets):
            return False, ("Invalid score for 8-game pro set. Allowed set scores: 8-0 through 8-6, plus 9-7 or 9-8.")
        return True, None

    # REGULAR
    if not _is_valid_regular_match(sets):
        return False, (
            "Invalid score for regular scoring. "
            "Use two sets with scores 6-0..6-4, 7-5, or 7-6; "
            "if sets are split, add a third set of 1-0."
        )
    return True, None


_PRO_SET_8 = [(8, loser) for loser in range(0, 7)] + [(9, 7), (9, 8)]
_PRO_SET_4 = [(4, 0), (4, 1), (4, 2), (5, 3), (5, 4)]
_REGULAR_SET = [(6, loser) for loser in range(0, 5)] + [(7, 5), (7, 6)]


def is_waterfall_match(match_type: Optional[str] = None, match_code: Optional[str] = None) -> bool:
    """Both Waterfall rounds are pro sets. Bracket and round robin are not.

    The draw code is authoritative when a row was stored with the wrong type.
    Scheduled duration, weekday, and start time do not choose the format.
    """
    if (match_type or "").upper() == "WF":
        return True
    code = (match_code or "").upper()
    return code.startswith("WF_") or "_WF_" in code


def scoring_mode_for_match_type(match_type: Optional[str] = None, match_code: Optional[str] = None) -> str:
    """Waterfall is an 8-game pro set. Every other match is best of three sets."""
    if is_waterfall_match(match_type, match_code):
        return "PRO_SET_8"
    return "REGULAR"


def validate_score_for_match_type(
    score_text: str,
    match_type: Optional[str] = None,
    match_code: Optional[str] = None,
) -> Tuple[bool, Optional[str]]:
    """Validate a winning score for the match's stage, not its scheduled duration."""
    sets = _parse_sets_from_raw(score_text)
    if not sets:
        return False, "Invalid score format. Use scores like '8-6' or '6-4, 7-5'."

    if scoring_mode_for_match_type(match_type, match_code) == "PRO_SET_8":
        if not _is_valid_pro_set_8_match(sets):
            return False, (
                "Invalid score for 8-game pro set. Allowed set scores: 8-0 through 8-6, plus 9-7 or 9-8."
            )
        return True, None

    if not _is_valid_regular_match(sets):
        return False, (
            "Invalid score for regular scoring. "
            "Use two sets with scores 6-0..6-4, 7-5, or 7-6; "
            "if sets are split, add a third set of 1-0."
        )
    return True, None


def default_score_for_match_type(match_type: Optional[str] = None, match_code: Optional[str] = None) -> str:
    """Winner-perspective default. Waterfall is 8-0. Bracket and round robin are 6-0, 6-0."""
    if scoring_mode_for_match_type(match_type, match_code) == "PRO_SET_8":
        return "8-0"
    return "6-0, 6-0"


def random_valid_score_for_match_type(
    match_type: Optional[str],
    *,
    team_a_wins: bool,
    rng,
    match_code: Optional[str] = None,
) -> str:
    """A legal winning score from the selected winner's perspective.

    The first number is the winner's games. `team_a_wins` chooses who receives
    the victory; it does not flip the score line.
    """
    del team_a_wins
    if scoring_mode_for_match_type(match_type, match_code) == "PRO_SET_8":
        return _oriented_set(rng.choice(_PRO_SET_8), True)
    return _random_regular_score(True, rng)


def random_valid_score(duration_minutes: int, *, team_a_wins: bool, rng) -> str:
    """A score the duration validator accepts, oriented to the chosen winner."""
    modes = scoring_modes_for_duration(duration_minutes or 0)
    mode = rng.choice(modes)
    if mode == "PRO_SET_4":
        return _oriented_set(rng.choice(_PRO_SET_4), team_a_wins)
    if mode == "PRO_SET_8":
        return _oriented_set(rng.choice(_PRO_SET_8), team_a_wins)
    return _random_regular_score(team_a_wins, rng)


def _random_regular_score(team_a_wins: bool, rng) -> str:
    first = rng.choice(_REGULAR_SET)
    if rng.random() < 0.75:
        second = rng.choice(_REGULAR_SET)
        if team_a_wins:
            return f"{_oriented_set(first, True)}, {_oriented_set(second, True)}"
        return f"{_oriented_set(first, False)}, {_oriented_set(second, False)}"
    split_first = _oriented_set(first, True)
    split_second = _oriented_set(rng.choice(_REGULAR_SET), False)
    tiebreak = "1-0" if team_a_wins else "0-1"
    return f"{split_first}, {split_second}, {tiebreak}"


def _oriented_set(score: Tuple[int, int], team_a_wins: bool) -> str:
    winner, loser = score
    pair = (winner, loser) if team_a_wins else (loser, winner)
    return f"{pair[0]}-{pair[1]}"


def scoring_modes_for_duration(duration_minutes: int) -> List[str]:
    """Infer acceptable scoring modes from duration.

    35-minute blocks are strictly 4-game pro sets.
    60-minute blocks allow either 8-game pro set or regular sets.
    90+/105+/120+ blocks are regular sets.
    """
    if duration_minutes <= 35:
        return ["PRO_SET_4"]
    if duration_minutes <= 60:
        return ["PRO_SET_8", "REGULAR"]
    return ["REGULAR"]


def _parse_structured_sets(sets_list: list) -> Optional[ParsedScore]:
    sets: List[Tuple[int, int]] = []
    a_sets = 0
    b_sets = 0
    a_games = 0
    b_games = 0
    for s in sets_list:
        if isinstance(s, dict):
            a_raw = s.get("a", s.get("team_a", 0))
            b_raw = s.get("b", s.get("team_b", 0))
        elif isinstance(s, (list, tuple)) and len(s) >= 2:
            a_raw, b_raw = s[0], s[1]
        else:
            # Unrecognized set shape — skip rather than crash the caller.
            continue
        try:
            a = int(a_raw or 0)
            b = int(b_raw or 0)
        except (TypeError, ValueError):
            continue
        sets.append((a, b))
        if not _is_match_tiebreak_set(a, b):
            a_games += a
            b_games += b
        if a > b:
            a_sets += 1
        elif b > a:
            b_sets += 1
    return ParsedScore(
        sets=sets,
        team_a_sets_won=a_sets,
        team_b_sets_won=b_sets,
        team_a_games=a_games,
        team_b_games=b_games,
    )


def _parse_score_string(raw: str) -> Optional[ParsedScore]:
    """Parse strings like '8-4', '6-3 4-6 10-7', '6-3, 4-6, 10-7'."""
    sets = _parse_sets_from_raw(raw)

    if not sets:
        return None

    a_sets = sum(1 for a, b in sets if a > b)
    b_sets = sum(1 for a, b in sets if b > a)
    game_sets = [(a, b) for a, b in sets if not _is_match_tiebreak_set(a, b)]
    a_games = sum(a for a, _ in game_sets)
    b_games = sum(b for _, b in game_sets)

    return ParsedScore(
        sets=sets,
        team_a_sets_won=a_sets,
        team_b_sets_won=b_sets,
        team_a_games=a_games,
        team_b_games=b_games,
    )


def _parse_sets_from_raw(raw: str) -> Optional[List[Tuple[int, int]]]:
    """Parse text into list of (a,b) set scores."""
    normalized = raw.replace(",", " ").strip()
    parts = normalized.split()
    sets: List[Tuple[int, int]] = []
    for part in parts:
        pair = part.split("-")
        if len(pair) != 2:
            return None
        try:
            a = int(pair[0])
            b = int(pair[1])
        except ValueError:
            return None
        if a < 0 or b < 0:
            return None
        sets.append((a, b))
    return sets if sets else None


def _is_valid_pro_set_8(score: Tuple[int, int]) -> bool:
    a, b = score
    if a == b:
        return False
    winner = max(a, b)
    loser = min(a, b)
    if winner == 8 and 0 <= loser <= 6:
        return True
    return winner == 9 and loser in (7, 8)


def _is_valid_pro_set_4(score: Tuple[int, int]) -> bool:
    a, b = score
    if a == b:
        return False
    winner = max(a, b)
    loser = min(a, b)
    if winner == 4 and 0 <= loser <= 2:
        return True
    return winner == 5 and loser in (3, 4)


def _is_valid_regular_set(score: Tuple[int, int]) -> bool:
    a, b = score
    if a == b:
        return False
    winner = max(a, b)
    loser = min(a, b)
    if winner == 6 and 0 <= loser <= 4:
        return True
    return winner == 7 and loser in (5, 6)


def _is_valid_pro_set_8_match(sets: List[Tuple[int, int]]) -> bool:
    return len(sets) == 1 and _is_valid_pro_set_8(sets[0])


def _is_valid_pro_set_4_match(sets: List[Tuple[int, int]]) -> bool:
    return len(sets) == 1 and _is_valid_pro_set_4(sets[0])


def _is_valid_regular_match(sets: List[Tuple[int, int]]) -> bool:
    if len(sets) not in (2, 3):
        return False

    first_two = sets[:2]
    if not all(_is_valid_regular_set(s) for s in first_two):
        return False

    a_first_two = sum(1 for a, b in first_two if a > b)
    b_first_two = sum(1 for a, b in first_two if b > a)

    if len(sets) == 2:
        # Straight-sets only for two-set submission.
        return not (a_first_two == 1 and b_first_two == 1)

    third = sets[2]
    if third not in ((1, 0), (0, 1)):
        return False
    # Third set only valid when first two are split.
    return a_first_two == 1 and b_first_two == 1


def score_supports_winner(score_text: str, *, team_a_wins: bool) -> bool:
    """True when the entered score is a winning result for the selected winner.

    Staff enter the winner's games first. Court position does not change the
    line: Team 2 winning 8-3 is entered as 8-3, not 3-8. `team_a_wins` remains
    for existing callers and is not used to orient the score.
    """
    del team_a_wins
    sets = _parse_sets_from_raw(score_text)
    if not sets:
        return False
    winner_sets = sum(1 for winner, loser in sets if winner > loser)
    loser_sets = sum(1 for winner, loser in sets if loser > winner)
    return winner_sets > loser_sets


def _retired_display(score_json: Any) -> bool:
    if isinstance(score_json, dict):
        display = str(score_json.get("display") or "")
    else:
        display = str(score_json or "")
    return "(RET" in display.upper()


def assign_games_to_teams(
    score_json: Any,
    *,
    winner_team_id: Optional[int],
    team_a_id: Optional[int],
    team_b_id: Optional[int],
) -> Optional[Tuple[int, int, int, int]]:
    """Return sets and games as (team A sets, team B sets, team A games, team B games).

    New scores are stored from the selected winner's perspective and marked
    entry=winner, so the left side belongs to the winner even in a retirement.
    Older non-retired scores still flip only when the set winner disagrees
    with the selected team. Older retired scores stay in their stored order.
    """
    parsed = parse_score(score_json)
    if not parsed:
        return None
    a_sets = parsed.team_a_sets_won
    b_sets = parsed.team_b_sets_won
    a_games = parsed.team_a_games
    b_games = parsed.team_b_games
    winner_entry = isinstance(score_json, dict) and score_json.get("entry") == "winner"
    swap = False
    if winner_entry:
        swap = winner_team_id is not None and winner_team_id == team_b_id
    elif not _retired_display(score_json):
        if winner_team_id == team_a_id and b_sets > a_sets:
            swap = True
        elif winner_team_id == team_b_id and a_sets > b_sets:
            swap = True
    if swap:
        return b_sets, a_sets, b_games, a_games
    return a_sets, b_sets, a_games, b_games


def winner_perspective_text(score_json: Any) -> Optional[str]:
    """Numeric score for the editor, with the winner's games on the left.

    Does not rewrite stored history. DEFAULT becomes its numeric actual score.
    A stored team-position line whose right side won is flipped for display.
    """
    if not score_json:
        return None
    if isinstance(score_json, dict):
        display = str(score_json.get("display") or "")
        actual = str(score_json.get("actual") or "")
        winner_entry = score_json.get("entry") == "winner"
        raw = actual if display.strip().upper() == "DEFAULT" and actual else (actual or display)
    else:
        display = str(score_json)
        winner_entry = False
        raw = display
    cleaned = re.sub(r"\s*\(\s*RET\s*\)", "", raw, flags=re.IGNORECASE).strip()
    if not cleaned or cleaned.upper() == "DEFAULT":
        return None
    if winner_entry or _retired_display(score_json):
        return cleaned
    sets = _parse_sets_from_raw(cleaned)
    if not sets:
        return cleaned
    left = sum(1 for winner, loser in sets if winner > loser)
    right = sum(1 for winner, loser in sets if loser > winner)
    if right <= left:
        return cleaned
    return ", ".join(f"{right_games}-{left_games}" for left_games, right_games in sets)


def display_match_result(score_json: Any) -> Optional[str]:
    """Public text for a stored final result.

    The winner's games stay on the left. Default wins and retirements keep
    their recorded label, plus the numeric score when one was stored. This
    does not look at bracket advancement or choose a winner.
    """
    if not score_json:
        return None
    if isinstance(score_json, dict):
        raw_display = str(score_json.get("display") or "").strip()
    else:
        raw_display = str(score_json).strip()
    upper = raw_display.upper()
    note = None
    if upper in {"DEFAULT", "DEFAULT WIN"}:
        note = "Default Win"
    elif "(RET" in upper or upper == "RETIRED":
        note = "Retired"
    score = winner_perspective_text(score_json)
    if score and score.strip().upper() in {"DEFAULT", "DEFAULT WIN", "RETIRED", "RET"}:
        score = None
    if note == "Default Win":
        return f"Default Win {score}" if score else "Default Win"
    if note == "Retired":
        return f"{score} Retired" if score else "Retired"
    return score
