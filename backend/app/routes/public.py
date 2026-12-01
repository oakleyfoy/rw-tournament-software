"""
Public read-only API endpoints.

No auth required. Used by public-facing bracket/waterfall pages.
"""

import logging
import re
from typing import Any, Dict, List, Optional, Tuple, Union

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel
from sqlmodel import Session, select

from app.database import get_session
from app.models.event import Event
from app.models.match import Match
from app.models.match_assignment import MatchAssignment
from app.models.player import Player
from app.models.schedule_slot import ScheduleSlot
from app.models.schedule_version import ScheduleVersion
from app.models.team import Team
from app.models.team_photo import TeamOfficialPhoto
from app.models.team_player import TeamPlayer
from app.models.tournament import Tournament
from app.services.assignment_ownership import load_owned_matches_for_version
from app.services.court_assignment_mode import is_preassigned
from app.services.draw_plan_rules import pool_config
from app.services.score_parser import display_match_result

logger = logging.getLogger(__name__)

router = APIRouter()


# ── Response models ──────────────────────────────────────────────────────


class MatchBox(BaseModel):
    match_id: int
    match_number: int
    court_label: Optional[str] = None
    start_time_local: Optional[str] = None
    status: str  # UNSCHEDULED | SCHEDULED | IN_PROGRESS | FINAL
    score_display: Optional[str] = None
    top_line: str
    line1: str
    line2: str
    notes: Optional[str] = None
    winner_team_id: Optional[int] = None
    team_a_id: Optional[int] = None
    team_b_id: Optional[int] = None
    team_a_photo_version: Optional[str] = None
    team_b_photo_version: Optional[str] = None


class WaterfallRow(BaseModel):
    loser_box: Optional[MatchBox] = None
    center_box: MatchBox
    winner_box: Optional[MatchBox] = None
    winner_dest: Optional[str] = None
    loser_dest: Optional[str] = None
    r2_winner_team_name: Optional[str] = None
    r2_loser_team_name: Optional[str] = None
    # WF→four brackets: each destination box lists Winner-to / Loser-to lines; expose
    # both teams once the corresponding R2 match is FINAL (legacy fields above = winner
    # of each R2 track only, which hid Div II / IV names).
    r2_winner_bracket_winner_name: Optional[str] = None
    r2_winner_bracket_loser_name: Optional[str] = None
    r2_loser_bracket_winner_name: Optional[str] = None
    r2_loser_bracket_loser_name: Optional[str] = None


class WaterfallResponse(BaseModel):
    tournament_name: str
    event_name: str
    rows: List[WaterfallRow]
    division_type: str = "bracket"  # "bracket" or "roundrobin"
    show_court_info: bool = True


class BracketMatchBox(BaseModel):
    match_id: int
    match_code: str
    match_type: str  # MAIN | CONSOLATION
    round_index: int
    sequence_in_round: int
    top_line: str
    line1: str
    line2: str
    status: str
    score_display: Optional[str] = None
    court_label: Optional[str] = None
    day_display: Optional[str] = None
    time_display: Optional[str] = None
    source_match_a_id: Optional[int] = None
    source_match_b_id: Optional[int] = None
    team_a_id: Optional[int] = None
    team_b_id: Optional[int] = None
    winner_team_id: Optional[int] = None
    team_a_photo_version: Optional[str] = None
    team_b_photo_version: Optional[str] = None


class BracketResponse(BaseModel):
    tournament_name: str
    event_name: str
    division_label: str
    division_code: str
    main_matches: List[BracketMatchBox]
    consolation_matches: List[BracketMatchBox]
    show_court_info: bool = True


class DivisionItem(BaseModel):
    code: str
    label: str


class PublicEventItem(BaseModel):
    event_id: int
    name: str
    category: str
    team_count: int
    has_waterfall: bool
    has_round_robin: bool = False
    divisions: List[DivisionItem] = []
    round_robin_divisions: List[DivisionItem] = []


class NotPublishedResponse(BaseModel):
    status: str = "NOT_PUBLISHED"
    message: str = "Schedule not published yet."


class PublicDrawsListResponse(BaseModel):
    tournament_name: str
    events: List[PublicEventItem]


# ── Helpers ──────────────────────────────────────────────────────────────


def _public_match_status(match: Match, assigned: bool) -> str:
    """Draw status from the stored match, not from who advanced.

    Desk finalization records runtime_status=FINAL and leaves Match.status
    as scheduled. A stored final result is what makes the card complete.
    """
    runtime = (match.runtime_status or "").upper()
    lifecycle = (match.status or "").upper()
    if runtime == "FINAL" or lifecycle in {"FINAL", "COMPLETE"}:
        return "FINAL"
    if runtime == "IN_PROGRESS":
        return "IN_PROGRESS"
    if lifecycle == "CANCELLED":
        return "CANCELLED"
    if assigned or lifecycle == "SCHEDULED":
        return "SCHEDULED"
    return "UNSCHEDULED"


def _public_score_display(score_json: Optional[Any], *, final: bool) -> Optional[str]:
    if not final or not score_json:
        return None
    return display_match_result(score_json) or _format_score(score_json)


def _format_score(score_json: Optional[Dict[str, Any]]) -> Optional[str]:
    """Convert score_json dict to display string like '8-4' or '6-3 6-4'."""
    if not score_json:
        return None
    if isinstance(score_json, str):
        return score_json
    if isinstance(score_json, dict):
        if "display" in score_json:
            return str(score_json["display"])
        if "sets" in score_json and isinstance(score_json["sets"], list):
            return " ".join(f"{s.get('a', 0)}-{s.get('b', 0)}" for s in score_json["sets"])
        if "a" in score_json and "b" in score_json:
            return f"{score_json['a']}-{score_json['b']}"
        if "score" in score_json:
            return str(score_json["score"])
    return str(score_json) if score_json else None


def _is_retired_score(score_json: Optional[Dict[str, Any]]) -> bool:
    if not score_json:
        return False
    if isinstance(score_json, dict):
        return "(RET" in str(score_json.get("display") or "").upper()
    if isinstance(score_json, str):
        return "(RET" in score_json.upper()
    return False


def _format_time(time_str: Optional[str]) -> Optional[str]:
    """Convert HH:MM:SS to 12-hour format like '9:00 AM'."""
    if not time_str:
        return None
    try:
        parts = time_str.split(":")
        h = int(parts[0])
        m = int(parts[1]) if len(parts) > 1 else 0
        ampm = "AM" if h < 12 else "PM"
        h12 = h % 12 or 12
        return f"{h12}:{m:02d} {ampm}"
    except (ValueError, IndexError):
        return time_str


def _format_day_date(day_date) -> Optional[str]:
    """Format a date as 'Friday \u2022 2/20/26'."""
    if not day_date:
        return None
    try:
        weekdays = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
        wd = weekdays[day_date.weekday()]
        short_year = day_date.year % 100
        return f"{wd} \u2022 {day_date.month}/{day_date.day}/{short_year:02d}"
    except Exception:
        return str(day_date)


def _format_court(court_label: Optional[str]) -> Optional[str]:
    """Ensure court label has 'Court' prefix."""
    if not court_label:
        return None
    label = court_label.strip()
    if label.lower().startswith("court"):
        return label
    return f"Court {label}"


def _get_public_version(session: Session, tournament_id: int) -> Optional[ScheduleVersion]:
    """Return the explicitly published schedule version, or None."""
    tournament = session.get(Tournament, tournament_id)
    if not tournament or not tournament.public_schedule_version_id:
        return None
    version = session.get(ScheduleVersion, tournament.public_schedule_version_id)
    if version and version.status != "final" and (not version.notes or version.notes != "Desk Draft"):
        logger.warning(
            "public_schedule_version_id %d points to non-final version (status=%s)",
            tournament.public_schedule_version_id,
            version.status,
        )
    return version


def _public_show_court_info(tournament: Tournament) -> bool:
    mode = str(getattr(tournament, "desk_management_mode", "") or "").strip().lower()
    return mode != "checkin_management"


def _slot_for_match(match: Match, assignment_map: Dict[int, Any], slot_map: Dict[int, Any]):
    assignment = assignment_map.get(match.id) if match is not None and match.id is not None else None
    if not assignment:
        return None
    return slot_map.get(assignment.slot_id)


def _match_show_scheduled_court(
    tournament: Tournament,
    event: Optional[Event],
    match: Match,
    assignment_map: Dict[int, Any],
    slot_map: Dict[int, Any],
) -> bool:
    """Court is visible when the tournament already shows courts, or this match is preassigned.

    Dynamic check-in matches keep the scheduled court hidden so a leftover slot court
    is not treated as the court players should report to.
    """
    if _public_show_court_info(tournament):
        return True
    slot = _slot_for_match(match, assignment_map, slot_map)
    if slot is None:
        return False
    has_court = bool(getattr(slot, "court_label", None) or getattr(slot, "court_number", None))
    if not has_court:
        return False
    return is_preassigned(event, getattr(slot, "day_date", None))


def _official_photo_versions(session: Session, tournament_id: int) -> Dict[int, str]:
    """Version string for each team that already has an official photo.

    The same stamp the teams page publishes, so a new or replaced photo
    shows up on the next draw refresh.
    """
    photos = session.exec(
        select(TeamOfficialPhoto).where(TeamOfficialPhoto.tournament_id == tournament_id)
    ).all()
    versions: Dict[int, str] = {}
    for photo in photos:
        if photo.team_id is None or not photo.storage_key:
            continue
        versions[photo.team_id] = (
            photo.updated_at.isoformat() if photo.updated_at else photo.storage_key
        )
    return versions


def _side_photo_version(
    team_id: Optional[int],
    photo_versions: Optional[Dict[int, str]],
) -> Optional[str]:
    if team_id is None or not photo_versions:
        return None
    return photo_versions.get(team_id)


def _build_match_box(
    match: Match,
    team_map: Dict[int, Team],
    assignment_map: Dict[int, MatchAssignment],
    slot_map: Dict[int, ScheduleSlot],
    all_matches_by_id: Dict[int, Match],
    is_center: bool,
    show_court_info: bool,
    photo_versions: Optional[Dict[int, str]] = None,
) -> MatchBox:
    """Build a MatchBox for a single match."""

    status = _public_match_status(match, match.id in assignment_map)

    # Schedule info
    asgn = assignment_map.get(match.id)
    slot = slot_map.get(asgn.slot_id) if asgn else None
    court_label = slot.court_label if slot else None
    start_time_raw = str(slot.start_time) if slot and slot.start_time else None
    start_time_display = _format_time(start_time_raw)

    # Day/date from slot
    day_display = _format_day_date(slot.day_date) if slot and slot.day_date else None

    # Court label: ensure "Court" prefix
    court_display = _format_court(court_label) if court_label else None

    # Score stays beside the winner. The top line keeps the court, date, and time.
    score_display = _public_score_display(match.score_json, final=status == "FINAL")

    match_num_str = f"Match #{match.id}"
    parts = [match_num_str]
    if court_display or day_display or start_time_display:
        if show_court_info and court_display:
            parts.append(court_display)
        if day_display:
            parts.append(day_display)
        if start_time_display:
            parts.append(start_time_display)
    top_line = " \u2022 ".join(parts)

    # Team lines
    if is_center:
        line1 = _team_full_name(match.team_a_id, match.placeholder_side_a, team_map)
        line2 = _team_full_name(match.team_b_id, match.placeholder_side_b, team_map)
    else:
        line1 = _team_line_for_r2(
            match.team_a_id,
            match.placeholder_side_a,
            match.source_match_a_id,
            match.source_a_role,
            team_map,
            all_matches_by_id,
        )
        line2 = _team_line_for_r2(
            match.team_b_id,
            match.placeholder_side_b,
            match.source_match_b_id,
            match.source_b_role,
            team_map,
            all_matches_by_id,
        )

    # Notes (advancement destination)
    notes = _build_notes(match)

    return MatchBox(
        match_id=match.id,
        match_number=match.id,
        court_label=court_label if show_court_info else None,
        start_time_local=start_time_raw,
        status=status,
        score_display=score_display,
        top_line=top_line,
        line1=line1,
        line2=line2,
        notes=notes,
        winner_team_id=match.winner_team_id,
        team_a_id=match.team_a_id,
        team_b_id=match.team_b_id,
        team_a_photo_version=_side_photo_version(match.team_a_id, photo_versions),
        team_b_photo_version=_side_photo_version(match.team_b_id, photo_versions),
    )


_WATERFALL_SEED_LABEL = re.compile(r"^(?:play\s*)?(?:cons\s+)?seed[\s_-]*\d+$", re.IGNORECASE)
_PUBLIC_FEEDER_CODE = re.compile(r"^(?:[WL]\(R\d+_\d+\)|(?:WINNER|LOSER):.+)$", re.IGNORECASE)


def _is_unresolved_feeder_code(text: str) -> bool:
    """Internal advancement tokens, not a team name or a pool seed."""
    if _PUBLIC_FEEDER_CODE.match(text):
        return True
    upper = text.upper()
    return "WF_R" in upper and " " not in text and "_" in text


def _feeder_match_label(source_match_id: Optional[int], source_role: Optional[str]) -> Optional[str]:
    """Name the actual source match. Never invent a number from the destination."""
    if not source_match_id or not source_role:
        return None
    role = str(source_role).strip().upper()
    if role == "WINNER":
        word = "Winner"
    elif role == "LOSER":
        word = "Loser"
    else:
        return None
    return f"{word} of Match #{source_match_id}"


def _waterfall_public_side(value: Optional[str]) -> str:
    """Waterfall boxes are player-facing, so ranking seeds stay off the draw."""
    text = (value or "").strip()
    if not text or _WATERFALL_SEED_LABEL.match(text):
        return "TBD"
    if _is_unresolved_feeder_code(text):
        return "Opponent TBD"
    return text


def _team_full_name(team_id: Optional[int], placeholder: str, team_map: Dict[int, Team]) -> str:
    """Team name for R1 center boxes — always use full name (with city/state)."""
    if team_id is not None:
        team = team_map.get(team_id)
        if team:
            return team.name
    return _waterfall_public_side(placeholder)


def _team_line_for_r2(
    team_id: Optional[int],
    placeholder: str,
    source_match_id: Optional[int],
    source_role: Optional[str],
    team_map: Dict[int, Team],
    all_matches: Dict[int, Match],
) -> str:
    """Team line for R2 boxes: show actual name or 'Winner/Loser of Match #X'."""
    if team_id is not None:
        team = team_map.get(team_id)
        if team:
            return _public_team_name(team)

    feeder = _feeder_match_label(source_match_id, source_role)
    if feeder:
        return feeder

    return _waterfall_public_side(placeholder)


def _build_notes(match: Match) -> Optional[str]:
    """Build notes text from placeholder info (advancement destinations)."""
    return None


_DIV_ORDER = ("BWW", "BWL", "BLW", "BLL", "B1", "B2", "B3")
_DIV_LABELS = {
    "BWW": "Division I",
    "BWL": "Division II",
    "BLW": "Division III",
    "BLL": "Division IV",
    "B1": "Bracket 1",
    "B2": "Bracket 2",
    "B3": "Bracket 3",
}


def _wf_r2_final_winner_loser_names(
    match: Optional[Match],
    team_map: Dict[int, Team],
) -> Tuple[Optional[str], Optional[str]]:
    """If R2 match is FINAL with both sides filled, return (winner_display, loser_display)."""
    if not match:
        return None, None
    if (match.runtime_status or "").upper() != "FINAL":
        return None, None
    if not match.winner_team_id or match.team_a_id is None or match.team_b_id is None:
        return None, None
    wid = match.winner_team_id
    lid = match.team_b_id if wid == match.team_a_id else match.team_a_id
    wt = team_map.get(wid)
    lt = team_map.get(lid)
    wn = _public_team_name(wt) if wt else None
    ln = _public_team_name(lt) if lt else None
    return wn, ln


def _r2_dest_lines(event_name: str, r2_role: str, r2_seq: int, r2_winner_count: int) -> str:
    """Two-line destination label for an R2 match.

    Returns 'Winner to ... \\n Loser to ...' with the bracket letter
    derived from the R2 match sequence.
    r2_winner_count is the number of R2 winner matches (n/4 for an n-team event).
    """
    if r2_role == "WINNER":
        win_div = _DIV_LABELS["BWW"]
        lose_div = _DIV_LABELS["BWL"]
        letter = chr(ord("A") + r2_seq - 1)
    else:
        win_div = _DIV_LABELS["BLW"]
        lose_div = _DIV_LABELS["BLL"]
        letter = chr(ord("A") + r2_seq - r2_winner_count - 1)

    return f"Winner to {event_name} {win_div} — {letter}\nLoser to {event_name} {lose_div} — {letter}"


def _event_template_type(event: Event) -> Optional[str]:
    raw = getattr(event, "draw_plan_json", None)
    if not raw:
        return None
    try:
        import json as _json

        plan = _json.loads(raw) or {}
    except (TypeError, ValueError):
        return None
    value = plan.get("template_type") if isinstance(plan, dict) else None
    return str(value) if value else None


def _rr_pool_dest_lines(event_name: str, pool_count: int, teams_per_pool: int) -> str:
    """Destination label for WF_TO_POOLS dynamic events."""
    return f"Advances to {event_name} RR pool seeding\n({pool_count} pools × {teams_per_pool} teams)"


# ── Public draws list ────────────────────────────────────────────────────


@router.get(
    "/public/tournaments/{tournament_id}/draws",
    response_model=Union[PublicDrawsListResponse, NotPublishedResponse],
)
def public_draws_list(
    tournament_id: int,
    session: Session = Depends(get_session),
):
    """List events for a tournament, with waterfall availability."""
    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")

    version = _get_public_version(session, tournament_id)
    if not version:
        return NotPublishedResponse()

    events = session.exec(select(Event).where(Event.tournament_id == tournament_id)).all()

    items: List[PublicEventItem] = []
    for e in sorted(events, key=lambda x: (x.category, x.name)):
        wf_count = len(
            session.exec(
                select(Match.id).where(
                    Match.event_id == e.id,
                    Match.schedule_version_id == version.id,
                    Match.match_type == "WF",
                )
            ).all()
        )
        has_wf = wf_count > 0
        rr_count = len(
            session.exec(
                select(Match.id).where(
                    Match.event_id == e.id,
                    Match.schedule_version_id == version.id,
                    Match.match_type == "RR",
                )
            ).all()
        )
        has_rr = rr_count > 0

        divs: List[DivisionItem] = []
        rr_divs: List[DivisionItem] = []
        bracket_codes = session.exec(
            select(Match.match_code).where(
                Match.event_id == e.id,
                Match.schedule_version_id == version.id,
                Match.match_code.isnot(None),
            )
        ).all()

        # Waterfall-to-pools formats (e.g. WF_14) have no bracket divisions —
        # their flights are surfaced as Round Robin pools (A/B/C/D). Don't show
        # Division I–IV buttons for them, even if stale bracket codes linger.
        template_type = None
        if e.draw_plan_json:
            try:
                import json as _json

                template_type = (_json.loads(e.draw_plan_json) or {}).get("template_type")
            except Exception:
                template_type = None
        pools_only_format = template_type in (
            "WF_14_TOP2_BYE",
            "WF_TO_POOLS_DYNAMIC",
            "WF_10_SIX_FOUR",
            "WF_12_RAIN_SIX",
        )

        found = set()
        if not pools_only_format:
            for mc in bracket_codes:
                if not mc:
                    continue
                upper_code = mc.upper()
                for dc in _DIV_ORDER:
                    if f"_{dc}_" in upper_code:
                        found.add(dc)
        for dc in _DIV_ORDER:
            if dc in found:
                divs.append(DivisionItem(code=dc, label=_DIV_LABELS[dc]))
        rr_found = set()
        for mc in bracket_codes:
            if not mc:
                continue
            upper_code = mc.upper()
            if "_RR_" not in upper_code:
                continue
            for pool_code in _POOL_LABELS:
                if f"_{pool_code}_" in upper_code:
                    rr_found.add(pool_code)
        for pool_code, label in _POOL_LABELS.items():
            if pool_code in rr_found:
                rr_divs.append(DivisionItem(code=pool_code, label=label))

        items.append(
            PublicEventItem(
                event_id=e.id,
                name=e.name,
                category=e.category,
                team_count=e.team_count,
                has_waterfall=has_wf,
                has_round_robin=has_rr,
                divisions=divs,
                round_robin_divisions=rr_divs,
            )
        )

    return PublicDrawsListResponse(
        tournament_name=tournament.name,
        events=items,
    )


# ── Public waterfall ─────────────────────────────────────────────────────


@router.get(
    "/public/tournaments/{tournament_id}/events/{event_id}/waterfall",
    response_model=Union[WaterfallResponse, NotPublishedResponse],
)
def public_waterfall(
    tournament_id: int,
    event_id: int,
    version_id: Optional[int] = Query(None),
    session: Session = Depends(get_session),
):
    """
    Public read-only waterfall bracket for an event.

    Returns rows sorted by R1 sequence_in_round, each with:
    - center_box: the WF R1 match
    - winner_box: the WF R2 winner match this R1 feeds into
    - loser_box: the WF R2 loser match this R1 feeds into
    """
    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")

    event = session.get(Event, event_id)
    if not event or event.tournament_id != tournament_id:
        raise HTTPException(status_code=404, detail="Event not found")

    if version_id:
        version = session.get(ScheduleVersion, version_id)
        if not version or version.tournament_id != tournament_id:
            raise HTTPException(status_code=404, detail="Schedule version not found")
    else:
        version = _get_public_version(session, tournament_id)
    if not version:
        return NotPublishedResponse()

    # Load all WF matches for this event + version
    wf_matches = session.exec(
        select(Match).where(
            Match.event_id == event_id,
            Match.schedule_version_id == version.id,
            Match.match_type == "WF",
        )
    ).all()

    if not wf_matches:
        return WaterfallResponse(
            tournament_name=tournament.name,
            event_name=event.name,
            rows=[],
        )

    rr_exists = (
        len(
            session.exec(
                select(Match.id).where(
                    Match.event_id == event_id,
                    Match.schedule_version_id == version.id,
                    Match.match_type == "RR",
                )
            ).all()
        )
        > 0
    )
    div_type = "roundrobin" if rr_exists else "bracket"

    all_matches_by_id = {m.id: m for m in wf_matches}

    # Separate R1 and R2
    r1_matches = sorted(
        [m for m in wf_matches if m.round_index == 1],
        key=lambda m: (m.sequence_in_round or 0, m.id),
    )
    r2_matches = [m for m in wf_matches if m.round_index == 2]

    # Bye R1 matches (top seeds that advance with no opponent) are pre-bound
    # directly onto an R2 side by team id — they carry no source_match link.
    def _is_bye_r1(m: Match) -> bool:
        return "_BYE" in (m.match_code or "").upper() or (
            m.team_b_id is None and (m.placeholder_side_b or "").strip().upper() == "BYE"
        )

    bye_r1_by_team: Dict[int, Match] = {
        m.winner_team_id: m for m in r1_matches if _is_bye_r1(m) and m.winner_team_id is not None
    }

    # Build R1→R2 mappings.
    # For each R2 match, resolve the R1 match feeding each side — either the
    # source_match (WINNER/LOSER of an R1 match) or, for a bye, the R1 bye match
    # whose winner is pre-bound onto that side.  Feeders are recorded in bracket
    # side order (A then B) so the display can place them top-to-bottom.
    r1_to_winner: Dict[int, Match] = {}
    r1_to_loser: Dict[int, Match] = {}
    r2_ordered_feeders: Dict[int, List[Match]] = {}

    for r2 in r2_matches:
        role = r2.source_a_role or r2.source_b_role
        feeders: List[Match] = []
        for src_id, side_team_id in [
            (r2.source_match_a_id, r2.team_a_id),
            (r2.source_match_b_id, r2.team_b_id),
        ]:
            feeder: Optional[Match] = None
            if src_id and src_id in all_matches_by_id:
                feeder = all_matches_by_id[src_id]
            elif side_team_id and side_team_id in bye_r1_by_team:
                feeder = bye_r1_by_team[side_team_id]
            if feeder is None:
                continue
            feeders.append(feeder)
            if role == "LOSER":
                r1_to_loser[feeder.id] = r2
            else:
                r1_to_winner[feeder.id] = r2
        r2_ordered_feeders[r2.id] = feeders

    # Load teams
    team_ids = set()
    for m in wf_matches:
        if m.team_a_id:
            team_ids.add(m.team_a_id)
        if m.team_b_id:
            team_ids.add(m.team_b_id)

    teams = session.exec(select(Team).where(Team.id.in_(list(team_ids)))).all() if team_ids else []
    team_map = {t.id: t for t in teams}

    # Load assignments + slots for schedule info
    assignments = session.exec(
        select(MatchAssignment).where(
            MatchAssignment.schedule_version_id == version.id,
        )
    ).all()
    wf_match_ids = {m.id for m in wf_matches}
    assignment_map = {a.match_id: a for a in assignments if a.match_id in wf_match_ids}

    slot_ids = {a.slot_id for a in assignment_map.values()}
    slots = session.exec(select(ScheduleSlot).where(ScheduleSlot.id.in_(list(slot_ids)))).all() if slot_ids else []
    slot_map = {s.id: s for s in slots}

    # Reorder R1 matches so the two that share the same R2 winner
    # destination are consecutive.  The frontend groups every 2 rows
    # into a visual pair, so this ensures correct advancement display.
    # A bye feeder keeps its bracket side (side A on top, side B on bottom);
    # two real source matches keep the historical sequence ordering.
    paired_r1_ids: set = set()
    ordered_r1: List[Match] = []

    for r2w in sorted(
        [r2 for r2 in r2_matches if (r2.source_a_role or r2.source_b_role) == "WINNER"],
        key=lambda r2: (r2.sequence_in_round or 0, r2.id),
    ):
        feeders = list(r2_ordered_feeders.get(r2w.id, []))
        if not any(_is_bye_r1(f) for f in feeders):
            feeders.sort(key=lambda f: (f.sequence_in_round or 0, f.id))
        for feeder in feeders:
            if feeder.id not in paired_r1_ids:
                ordered_r1.append(feeder)
                paired_r1_ids.add(feeder.id)

    for r1 in r1_matches:
        if r1.id not in paired_r1_ids:
            ordered_r1.append(r1)

    # Build rows
    r2_winner_count = sum(1 for r2 in r2_matches if r2.source_a_role == "WINNER")
    photo_versions = _official_photo_versions(session, tournament_id)
    rows: List[WaterfallRow] = []
    for r1 in ordered_r1:
        center = _build_match_box(
            r1,
            team_map,
            assignment_map,
            slot_map,
            all_matches_by_id,
            is_center=True,
            show_court_info=_match_show_scheduled_court(tournament, event, r1, assignment_map, slot_map),
            photo_versions=photo_versions,
        )

        winner_match = r1_to_winner.get(r1.id)
        winner = (
            _build_match_box(
                winner_match,
                team_map,
                assignment_map,
                slot_map,
                all_matches_by_id,
                is_center=False,
                show_court_info=_match_show_scheduled_court(tournament, event, winner_match, assignment_map, slot_map),
                photo_versions=photo_versions,
            )
            if winner_match
            else None
        )

        loser_match = r1_to_loser.get(r1.id)
        loser = (
            _build_match_box(
                loser_match,
                team_map,
                assignment_map,
                slot_map,
                all_matches_by_id,
                is_center=False,
                show_court_info=_match_show_scheduled_court(tournament, event, loser_match, assignment_map, slot_map),
                photo_versions=photo_versions,
            )
            if loser_match
            else None
        )

        winner_dest = None
        loser_dest = None
        if _event_template_type(event) == "WF_28_BRACKETS_RR":
            ranked_dest = (
                f"Ranked 1–28 into {event.name}\nBrackets 1–3 and Division 4 round robin"
            )
            if winner_match:
                winner_dest = ranked_dest
            if loser_match:
                loser_dest = ranked_dest
        elif div_type == "roundrobin":
            pools_count, teams_per_pool = pool_config(event.team_count or 0)
            rr_dest = _rr_pool_dest_lines(event.name, pools_count, teams_per_pool)
            if winner_match:
                winner_dest = rr_dest
            if loser_match:
                loser_dest = rr_dest
        else:
            if winner_match:
                winner_dest = _r2_dest_lines(
                    event.name,
                    "WINNER",
                    winner_match.sequence_in_round,
                    r2_winner_count,
                )
            if loser_match:
                loser_dest = _r2_dest_lines(
                    event.name,
                    "LOSER",
                    loser_match.sequence_in_round,
                    r2_winner_count,
                )

        r2_ww, r2_wl = _wf_r2_final_winner_loser_names(winner_match, team_map)
        r2_lw, r2_ll = _wf_r2_final_winner_loser_names(loser_match, team_map)
        r2_winner_name = r2_ww
        r2_loser_name = r2_lw

        rows.append(
            WaterfallRow(
                center_box=center,
                winner_box=winner,
                loser_box=loser,
                winner_dest=winner_dest,
                loser_dest=loser_dest,
                r2_winner_team_name=r2_winner_name,
                r2_loser_team_name=r2_loser_name,
                r2_winner_bracket_winner_name=r2_ww,
                r2_winner_bracket_loser_name=r2_wl,
                r2_loser_bracket_winner_name=r2_lw,
                r2_loser_bracket_loser_name=r2_ll,
            )
        )

    waterfall_matches = list(r1_matches) + list(r2_matches)
    response_show_court = _public_show_court_info(tournament) or any(
        _match_show_scheduled_court(tournament, event, match, assignment_map, slot_map) for match in waterfall_matches
    )
    return WaterfallResponse(
        tournament_name=tournament.name,
        event_name=event.name,
        rows=rows,
        division_type=div_type,
        show_court_info=response_show_court,
    )


# ── Public bracket ──────────────────────────────────────────────────────

_CODE_TO_DIV = dict(_DIV_LABELS)

_ROUND_LABELS = {1: "Quarterfinal", 2: "Semifinal", 3: "Final"}


def _bracket_team_line(
    team_id: Optional[int],
    placeholder: Optional[str],
    source_match_id: Optional[int],
    source_role: Optional[str],
    team_map: Dict[int, Team],
    match_map: Dict[int, Match],
) -> str:
    if team_id:
        team = team_map.get(team_id)
        if team:
            return _public_team_name(team)
    feeder = _feeder_match_label(source_match_id, source_role)
    if feeder:
        return feeder
    if placeholder:
        return _waterfall_public_side(placeholder)
    return "TBD"


def _build_bracket_box(
    match: Match,
    team_map: Dict[int, Team],
    assignment_map: Dict[int, Any],
    slot_map: Dict[int, Any],
    match_map: Dict[int, Match],
    show_court_info: bool,
    photo_versions: Optional[Dict[int, str]] = None,
) -> BracketMatchBox:
    status = _public_match_status(match, match.id in assignment_map)
    asgn = assignment_map.get(match.id)
    slot = slot_map.get(asgn.slot_id) if asgn else None
    court_label = slot.court_label if slot else None
    start_time_raw = str(slot.start_time) if slot and slot.start_time else None
    start_time_display = _format_time(start_time_raw)
    day_display = _format_day_date(slot.day_date) if slot and slot.day_date else None
    court_display = _format_court(court_label) if court_label else None
    score_display = _public_score_display(match.score_json, final=status == "FINAL")

    match_num_str = f"Match #{match.id}"
    parts = [match_num_str]
    if court_display or day_display or start_time_display:
        if show_court_info and court_display:
            parts.append(court_display)
        if day_display:
            parts.append(day_display)
        if start_time_display:
            parts.append(start_time_display)
    top_line = " \u2022 ".join(parts)

    line1 = _bracket_team_line(
        match.team_a_id,
        match.placeholder_side_a,
        match.source_match_a_id,
        match.source_a_role,
        team_map,
        match_map,
    )
    line2 = _bracket_team_line(
        match.team_b_id,
        match.placeholder_side_b,
        match.source_match_b_id,
        match.source_b_role,
        team_map,
        match_map,
    )

    return BracketMatchBox(
        match_id=match.id,
        match_code=match.match_code or "",
        match_type=match.match_type or "MAIN",
        round_index=match.round_index or 0,
        sequence_in_round=match.sequence_in_round or 0,
        top_line=top_line,
        line1=line1,
        line2=line2,
        status=status,
        score_display=score_display,
        court_label=court_display if show_court_info else None,
        day_display=day_display,
        time_display=start_time_display,
        source_match_a_id=match.source_match_a_id,
        source_match_b_id=match.source_match_b_id,
        team_a_id=match.team_a_id,
        team_b_id=match.team_b_id,
        winner_team_id=match.winner_team_id,
        team_a_photo_version=_side_photo_version(match.team_a_id, photo_versions),
        team_b_photo_version=_side_photo_version(match.team_b_id, photo_versions),
    )


@router.get(
    "/public/tournaments/{tournament_id}/events/{event_id}/bracket/{division_code}",
    response_model=Union[BracketResponse, NotPublishedResponse],
)
def public_bracket(
    tournament_id: int,
    event_id: int,
    division_code: str,
    version_id: Optional[int] = Query(None),
    session: Session = Depends(get_session),
):
    """Public read-only bracket for a division (BWW, BWL, BLW, BLL)."""
    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")

    event = session.get(Event, event_id)
    if not event:
        raise HTTPException(status_code=404, detail="Event not found")

    if version_id:
        version = session.get(ScheduleVersion, version_id)
        if not version or version.tournament_id != tournament_id:
            raise HTTPException(status_code=404, detail="Schedule version not found")
    else:
        version = _get_public_version(session, tournament_id)
    if not version:
        return NotPublishedResponse()
    show_court_info = _public_show_court_info(tournament)

    from app.services.draw_plan_engine import (
        repair_bracket_placeholder_source_wiring,
        repair_existing_drop_in_wiring,
    )

    wiring_changed = False
    if repair_existing_drop_in_wiring(session, version.id, event_id):
        wiring_changed = True
    if repair_bracket_placeholder_source_wiring(session, version.id, event_id):
        wiring_changed = True
    if wiring_changed:
        session.commit()

    div_upper = division_code.upper()
    div_label = _CODE_TO_DIV.get(div_upper, division_code)

    bracket_matches = session.exec(
        select(Match).where(
            Match.event_id == event_id,
            Match.schedule_version_id == version.id,
            Match.match_code.contains(f"_{div_upper}_"),
        )
    ).all()

    if not bracket_matches:
        return BracketResponse(
            tournament_name=tournament.name,
            event_name=event.name,
            division_label=div_label,
            division_code=div_upper,
            main_matches=[],
            consolation_matches=[],
            show_court_info=show_court_info,
        )

    match_map = {m.id: m for m in bracket_matches}

    team_ids = set()
    for m in bracket_matches:
        if m.team_a_id:
            team_ids.add(m.team_a_id)
        if m.team_b_id:
            team_ids.add(m.team_b_id)
    teams = session.exec(select(Team).where(Team.id.in_(list(team_ids)))).all() if team_ids else []
    team_map = {t.id: t for t in teams}

    assignments = session.exec(
        select(MatchAssignment).where(
            MatchAssignment.schedule_version_id == version.id,
        )
    ).all()
    bracket_ids = {m.id for m in bracket_matches}
    assignment_map = {a.match_id: a for a in assignments if a.match_id in bracket_ids}
    slot_ids = {a.slot_id for a in assignment_map.values()}
    slots = session.exec(select(ScheduleSlot).where(ScheduleSlot.id.in_(list(slot_ids)))).all() if slot_ids else []
    slot_map = {s.id: s for s in slots}

    main_matches = []
    consolation_matches = []

    photo_versions = _official_photo_versions(session, tournament_id)
    for m in sorted(bracket_matches, key=lambda m: (m.round_index or 0, m.sequence_in_round or 0)):
        box = _build_bracket_box(
            m,
            team_map,
            assignment_map,
            slot_map,
            match_map,
            show_court_info=_match_show_scheduled_court(tournament, event, m, assignment_map, slot_map),
            photo_versions=photo_versions,
        )
        if (m.match_type or "").upper() == "CONSOLATION":
            consolation_matches.append(box)
        else:
            main_matches.append(box)

    response_show_court = _public_show_court_info(tournament) or any(
        box.court_label for box in [*main_matches, *consolation_matches]
    )
    return BracketResponse(
        tournament_name=tournament.name,
        event_name=event.name,
        division_label=div_label,
        division_code=div_upper,
        main_matches=main_matches,
        consolation_matches=consolation_matches,
        show_court_info=response_show_court,
    )


# ── Public round robin ──────────────────────────────────────────────────

_POOL_LABELS = {
    "POOLA": "Division I",
    "POOLB": "Division II",
    "POOLC": "Division III",
    "POOLD": "Division IV",
    "POOLE": "Division V",
    "POOLF": "Division VI",
    "POOLG": "Division VII",
    "POOLH": "Division VIII",
    "POOLI": "Division IX",
    "DIV4": "Division 4",
}


def _safe_int_field(value: Any, default: int = 0) -> int:
    """Coerce DB values for sorting/display (handles str/int mix in production rows)."""
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _rr_pool_code_for_match(match_code: Optional[str]) -> Optional[str]:
    """Resolve the pool code for a pool round-robin match (see rr_match_codes)."""
    from app.services.rr_match_codes import rr_pool_code_for_match

    return rr_pool_code_for_match(match_code)


# Temporary live-display override for the current women's Jekyll RR board.
# The tournament director requested RR rounds 1 and 2 to appear swapped on
# the public draws page for this one event, without changing scores/teams.
_PUBLIC_RR_SWAP_FIRST_TWO_ROUNDS: set[tuple[int, int]] = {
    (5, 12),
}


def _public_rr_display_round(
    tournament_id: int,
    event_id: int,
    round_index: Optional[int],
) -> int:
    round_value = _safe_int_field(round_index, 0)
    if (tournament_id, event_id) in _PUBLIC_RR_SWAP_FIRST_TWO_ROUNDS:
        if round_value == 1:
            return 2
        if round_value == 2:
            return 1
    return round_value


class RRMatchBox(BaseModel):
    match_id: int
    match_code: str
    round_index: int
    line1: str
    line2: str
    status: str
    score_display: Optional[str] = None
    court_label: Optional[str] = None
    day_display: Optional[str] = None
    time_display: Optional[str] = None
    winner_name: Optional[str] = None
    team_a_id: Optional[int] = None
    team_b_id: Optional[int] = None
    winner_team_id: Optional[int] = None
    team_a_photo_version: Optional[str] = None
    team_b_photo_version: Optional[str] = None


class RRPool(BaseModel):
    pool_code: str
    pool_label: str
    matches: List[RRMatchBox]


class RRStandingsRow(BaseModel):
    team_id: int
    team_display: str
    wins: int = 0
    losses: int = 0
    sets_won: int = 0
    sets_lost: int = 0
    games_won: int = 0
    games_lost: int = 0
    played: int = 0


class RRPoolStandings(BaseModel):
    pool_code: str
    pool_label: str
    rows: List[RRStandingsRow]


class RoundRobinResponse(BaseModel):
    tournament_name: str
    event_name: str
    pools: List[RRPool]
    standings: List[RRPoolStandings] = []
    tiebreaker_note: str = (
        "*Tie breakers are determined in this order: "
        "1) W/L 2) Sets Lost (lowest) 3) Total Game Differential (highest to lowest)."
    )
    show_court_info: bool = True


_CD_PLACEMENT_POOL_CODE = "CD_PLACEMENT"
_WF10_PLACEMENT_POOL_CODE = "WF10_PLACEMENT"

_WF10_POOL_ORDER = ("POOLA", "POOLB", "FUN", "POOLC", _WF10_PLACEMENT_POOL_CODE)
_RAIN_POOL_ORDER = (
    "RAINA",
    "RAINB",
    "TOPFUN",
    "TOP_PLACE",
    "RAINC",
    "RAIND",
    "BOTFUN",
    "BOT_PLACE",
)


def _pool_display_sort_key(pool_code: str) -> tuple:
    if pool_code in _RAIN_POOL_ORDER:
        return (0, _RAIN_POOL_ORDER.index(pool_code))
    if pool_code in _WF10_POOL_ORDER:
        return (0, _WF10_POOL_ORDER.index(pool_code))
    if pool_code == _CD_PLACEMENT_POOL_CODE:
        return (2, 0)
    return (1, pool_code)


def _build_rr_match_box(
    m: Match,
    team_map: Dict[int, Team],
    assignment_map: Dict[int, Any],
    slot_map: Dict[int, Any],
    display_round_index: int,
    include_court: bool = True,
    photo_versions: Optional[Dict[int, str]] = None,
) -> RRMatchBox:
    loss_sunday = (getattr(m, "placement_type", None) or "") == "WF10_LOSS_PLACE" or (
        "LOSS_SUN" in (m.match_code or "").upper()
    )
    line1 = _rr_team_line(m.team_a_id, m.placeholder_side_a, team_map, loss_sunday=loss_sunday)
    line2 = _rr_team_line(m.team_b_id, m.placeholder_side_b, team_map, loss_sunday=loss_sunday)

    status = _public_match_status(m, m.id in assignment_map)
    # Keep a stored score visible in the payload. The card paints it only
    # after the match is final, so a reversal drops the winner treatment.
    score_display = _public_score_display(m.score_json, final=bool(m.score_json))

    winner_name = None
    if m.winner_team_id:
        wt = team_map.get(m.winner_team_id)
        if wt:
            winner_name = wt.display_name or wt.name

    court_display = None
    day_display = None
    time_display = None
    a = assignment_map.get(m.id)
    if a:
        slot = slot_map.get(a.slot_id)
        if slot:
            court_display = f"Court {slot.court_number}" if slot.court_number else None
            if slot.day_date:
                from datetime import date as date_type

                dd = slot.day_date
                if isinstance(dd, str):
                    dd = date_type.fromisoformat(dd)
                day_display = dd.strftime("%A, %B %d, %Y")
            if slot.start_time:
                st = slot.start_time
                if isinstance(st, str):
                    parts = st.split(":")
                    h, mi = int(parts[0]), int(parts[1])
                    ampm = "AM" if h < 12 else "PM"
                    h12 = h % 12 or 12
                    time_display = f"{h12}:{mi:02d} {ampm}"
                else:
                    time_display = st.strftime("%I:%M %p").lstrip("0")

    return RRMatchBox(
        match_id=m.id,
        match_code=m.match_code,
        round_index=display_round_index,
        line1=line1,
        line2=line2,
        status=status,
        score_display=score_display,
        court_label=court_display if include_court else None,
        day_display=day_display,
        time_display=time_display,
        winner_name=winner_name,
        team_a_id=m.team_a_id,
        team_b_id=m.team_b_id,
        winner_team_id=m.winner_team_id,
        team_a_photo_version=_side_photo_version(m.team_a_id, photo_versions),
        team_b_photo_version=_side_photo_version(m.team_b_id, photo_versions),
    )


@router.get(
    "/public/tournaments/{tournament_id}/events/{event_id}/roundrobin",
    response_model=Union[RoundRobinResponse, NotPublishedResponse],
)
def public_round_robin(
    tournament_id: int,
    event_id: int,
    version_id: Optional[int] = Query(None),
    session: Session = Depends(get_session),
):
    """Public read-only round robin pools for an event."""
    try:
        return _public_round_robin_impl(tournament_id, event_id, version_id, session)
    except HTTPException:
        raise
    except Exception:
        logger.exception(
            "public_round_robin failed for tournament=%s event=%s version=%s",
            tournament_id,
            event_id,
            version_id,
        )
        raise


def _public_round_robin_impl(
    tournament_id: int,
    event_id: int,
    version_id: Optional[int],
    session: Session,
):
    """Public read-only round robin pools for an event."""
    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")
    event = session.get(Event, event_id)
    if not event:
        raise HTTPException(status_code=404, detail="Event not found")

    if version_id:
        version = session.get(ScheduleVersion, version_id)
        if not version or version.tournament_id != tournament_id:
            raise HTTPException(status_code=404, detail="Schedule version not found")
    else:
        version = _get_public_version(session, tournament_id)
    if not version:
        return NotPublishedResponse()
    show_court_info = _public_show_court_info(tournament)

    from app.services.rr_match_codes import (
        WF10_PLACEMENT_POOL_CODE,
        is_public_rr_pool_match_code,
        is_wf10_sunday_placement_code,
        rain_placement_bucket,
    )
    from app.services.wf_10_advancement import event_uses_wf10
    from app.services.wf_12_rain_advancement import is_rain_event
    from app.services.wf_14_consolation import event_uses_wf14

    is_wf14 = event_uses_wf14(session, event_id, version.id)
    is_wf10 = event_uses_wf10(session, event_id, version.id)
    is_rain = is_rain_event(event)

    def _pool_label(pool_code: str) -> str:
        if is_rain:
            rain_labels = {
                "RAINA": "Division I · Group A",
                "RAINB": "Division I · Group B",
                "RAINC": "Division II · Group C",
                "RAIND": "Division II · Group D",
                "TOPFUN": "Division I Friendly",
                "BOTFUN": "Division II Friendly",
                "TOP_PLACE": "Division I Finals",
                "BOT_PLACE": "Division II Finals",
            }
            if pool_code in rain_labels:
                return rain_labels[pool_code]
        # WF_14 loser flight is one "Division III" split into two pools (C/D),
        # not two separate divisions.
        if is_wf14:
            if pool_code == "POOLC":
                return "Division III \u00b7 Pool C"
            if pool_code == "POOLD":
                return "Division III \u00b7 Pool D"
        if is_wf10 or pool_code in ("FUN", WF10_PLACEMENT_POOL_CODE):
            if pool_code == "POOLA":
                return "Division I"
            if pool_code == "POOLB":
                return "Division II"
            if pool_code == "POOLC":
                return "Pool C"
            if pool_code == "FUN":
                return "Fun Match"
            if pool_code == WF10_PLACEMENT_POOL_CODE:
                return "Sunday Placement"
        return _POOL_LABELS.get(pool_code, pool_code)

    rr_matches = session.exec(
        select(Match).where(
            Match.event_id == event_id,
            Match.schedule_version_id == version.id,
            Match.match_type == "RR",
        )
    ).all()
    # Defensive filter: only true RR pool matches should drive RR cards/standings.
    # Includes standard ``_RR_`` pools and WF_10 WIN_/FUN_/LOSS_ day-tagged RRs.
    rr_matches = [m for m in rr_matches if is_public_rr_pool_match_code(m.match_code)]

    # WF_14 loser-flight pools (C/D) are 3-team round robins encoded as
    # consolation matches. Surface them as additional divisions alongside A/B.
    # The Sunday cross-pool placement matches are not part of a single pool RR.
    all_cons_matches = session.exec(
        select(Match).where(
            Match.event_id == event_id,
            Match.schedule_version_id == version.id,
            Match.match_code.contains("_CONS_", autoescape=True),
        )
    ).all()
    # Sunday cross-pool placement (III#1 vs IV#1, …) is shown as its own round,
    # not folded into a single pool's round robin.
    cross_matches = [m for m in all_cons_matches if "_CONS_SUN_" in (m.match_code or "").upper()]
    cons_pool_matches = [
        m
        for m in all_cons_matches
        if "_CONS_SUN_" not in (m.match_code or "").upper() and _rr_pool_code_for_match(m.match_code) is not None
    ]

    # Placement matches: WF_10 Sunday, or the 12-team rain finals.
    placement_matches = session.exec(
        select(Match).where(
            Match.event_id == event_id,
            Match.schedule_version_id == version.id,
            Match.match_type == "PLACEMENT",
        )
    ).all()
    wf10_sun_matches = [m for m in placement_matches if is_wf10_sunday_placement_code(m.match_code)]
    rain_place_matches = [m for m in placement_matches if rain_placement_bucket(m.match_code)]

    display_matches = (
        list(rr_matches)
        + list(cons_pool_matches)
        + list(cross_matches)
        + list(wf10_sun_matches)
        + list(rain_place_matches)
    )

    if not display_matches:
        return RoundRobinResponse(
            tournament_name=tournament.name,
            event_name=event.name,
            pools=[],
            show_court_info=show_court_info,
        )

    team_ids = set()
    for m in display_matches:
        if m.team_a_id:
            team_ids.add(m.team_a_id)
        if m.team_b_id:
            team_ids.add(m.team_b_id)
    teams = session.exec(select(Team).where(Team.id.in_(list(team_ids)))).all() if team_ids else []
    team_map: Dict[int, Team] = {t.id: t for t in teams}

    rr_ids = {m.id for m in display_matches}
    assignments = (
        session.exec(
            select(MatchAssignment).where(
                MatchAssignment.schedule_version_id == version.id,
                MatchAssignment.match_id.in_(list(rr_ids)),
            )
        ).all()
        if rr_ids
        else []
    )
    assignment_map = {a.match_id: a for a in assignments if a.match_id in rr_ids}
    slot_ids = {a.slot_id for a in assignment_map.values()}
    slots = session.exec(select(ScheduleSlot).where(ScheduleSlot.id.in_(list(slot_ids)))).all() if slot_ids else []
    slot_map = {s.id: s for s in slots}

    pool_matches: Dict[str, List[Match]] = {}
    for m in display_matches:
        pool_key = _rr_pool_code_for_match(m.match_code)
        if not pool_key:
            continue
        pool_matches.setdefault(pool_key, []).append(m)

    photo_versions = _official_photo_versions(session, tournament_id)
    pools: List[RRPool] = []
    for pool_code in sorted(pool_matches.keys(), key=_pool_display_sort_key):
        matches = sorted(
            pool_matches[pool_code],
            key=lambda m: (
                _public_rr_display_round(tournament_id, event_id, m.round_index),
                _safe_int_field(m.sequence_in_round, 0),
                m.match_code or "",
            ),
        )
        boxes: List[RRMatchBox] = []
        for m in matches:
            display_round_index = _public_rr_display_round(
                tournament_id,
                event_id,
                m.round_index,
            )
            try:
                boxes.append(
                    _build_rr_match_box(
                        m,
                        team_map,
                        assignment_map,
                        slot_map,
                        display_round_index,
                        include_court=_match_show_scheduled_court(tournament, event, m, assignment_map, slot_map),
                        photo_versions=photo_versions,
                    )
                )
            except Exception:
                logger.exception(
                    "public_round_robin: failed to build RR box for match %s (%s)",
                    m.id,
                    m.match_code,
                )

        pools.append(
            RRPool(
                pool_code=pool_code,
                pool_label=_pool_label(pool_code),
                matches=boxes,
            )
        )

    # Compute standings per pool from FINAL matches
    from app.services.score_parser import parse_score as _parse_score

    standings_list: List[RRPoolStandings] = []

    def _compute_pool_standings(pool_code: str) -> RRPoolStandings:
        matches_in_pool = pool_matches[pool_code]

        pool_team_ids: set = set()
        for m in matches_in_pool:
            if m.team_a_id:
                pool_team_ids.add(m.team_a_id)
            if m.team_b_id:
                pool_team_ids.add(m.team_b_id)

        rows_data: Dict[int, dict] = {}
        for tid in pool_team_ids:
            rows_data[tid] = {
                "wins": 0,
                "losses": 0,
                "sets_won": 0,
                "sets_lost": 0,
                "games_won": 0,
                "games_lost": 0,
                "played": 0,
            }
        for m in matches_in_pool:
            rt = (m.runtime_status or "SCHEDULED").upper()
            if rt != "FINAL":
                continue
            if not m.team_a_id or not m.team_b_id or not m.winner_team_id:
                continue
            a_id, b_id = m.team_a_id, m.team_b_id
            if m.winner_team_id == a_id:
                rows_data[a_id]["wins"] += 1
                rows_data[b_id]["losses"] += 1
            else:
                rows_data[b_id]["wins"] += 1
                rows_data[a_id]["losses"] += 1
            rows_data[a_id]["played"] += 1
            rows_data[b_id]["played"] += 1

            try:
                parsed = _parse_score(m.score_json)
            except Exception:
                parsed = None
            if parsed:
                a_sets_won = parsed.team_a_sets_won
                b_sets_won = parsed.team_b_sets_won
                a_games = parsed.team_a_games
                b_games = parsed.team_b_games

                retired = _is_retired_score(m.score_json)
                # If score orientation conflicts with winner side, interpret as winner-first score entry.
                # Retired matches stay literal to entered score orientation.
                if not retired and m.winner_team_id == a_id and b_sets_won > a_sets_won:
                    a_sets_won, b_sets_won = b_sets_won, a_sets_won
                    a_games, b_games = b_games, a_games
                elif not retired and m.winner_team_id == b_id and a_sets_won > b_sets_won:
                    a_sets_won, b_sets_won = b_sets_won, a_sets_won
                    a_games, b_games = b_games, a_games

                rows_data[a_id]["sets_won"] += a_sets_won
                rows_data[a_id]["sets_lost"] += b_sets_won
                rows_data[b_id]["sets_won"] += b_sets_won
                rows_data[b_id]["sets_lost"] += a_sets_won
                rows_data[a_id]["games_won"] += a_games
                rows_data[a_id]["games_lost"] += b_games
                rows_data[b_id]["games_won"] += b_games
                rows_data[b_id]["games_lost"] += a_games

        def _disp(tid: int) -> str:
            t = team_map.get(tid)
            return _public_team_name(t) if t else f"Team {tid}"

        base_sorted_rows = sorted(
            rows_data.items(),
            key=lambda item: (
                -item[1]["wins"],
                item[1]["sets_lost"],
                -(item[1]["games_won"] - item[1]["games_lost"]),
                _disp(item[0]),
            ),
        )
        sorted_rows = base_sorted_rows
        if is_rain and pool_code in ("RAINA", "RAINB", "RAINC", "RAIND"):
            from app.services.wf_12_rain_advancement import order_pool_teams

            seeds = {
                tid: team_map[tid].seed if team_map.get(tid) and team_map[tid].seed is not None else 9999
                for tid in pool_team_ids
            }
            ordered_ids = order_pool_teams(list(pool_team_ids), matches_in_pool, seeds)
            rank = {tid: index for index, tid in enumerate(ordered_ids)}
            sorted_rows = sorted(rows_data.items(), key=lambda item: rank.get(item[0], 99))

        return RRPoolStandings(
            pool_code=pool_code,
            pool_label=_pool_label(pool_code),
            rows=[RRStandingsRow(team_id=tid, team_display=_disp(tid), **r) for tid, r in sorted_rows],
        )

    for pool_code in sorted(pool_matches.keys(), key=_pool_display_sort_key):
        if pool_code in ("TOPFUN", "BOTFUN"):
            continue
        try:
            standings_list.append(_compute_pool_standings(pool_code))
        except Exception:
            logger.exception("public_round_robin: failed to compute standings for pool %s", pool_code)

    # Cross-pool placement round (III#1 vs IV#1, …) — appended as its own
    # section beneath Divisions III/IV. Not scored as a pool.
    if cross_matches:
        cross_boxes = []
        for m in sorted(
            cross_matches,
            key=lambda m: (_safe_int_field(m.sequence_in_round, 0), m.match_code or ""),
        ):
            try:
                cross_boxes.append(
                    _build_rr_match_box(
                        m,
                        team_map,
                        assignment_map,
                        slot_map,
                        _safe_int_field(m.round_index, 1) or 1,
                        include_court=_match_show_scheduled_court(tournament, event, m, assignment_map, slot_map),
                        photo_versions=photo_versions,
                    )
                )
            except Exception:
                logger.exception(
                    "public_round_robin: failed to build cross-placement box for match %s (%s)",
                    m.id,
                    m.match_code,
                )
        pools.append(
            RRPool(
                pool_code=_CD_PLACEMENT_POOL_CODE,
                pool_label="Division III Placement (Pool C vs Pool D)",
                matches=cross_boxes,
            )
        )

    # WF_10 Sunday placement (winners cross + losers place) — own section.
    if wf10_sun_matches:
        sun_boxes = []
        for m in sorted(
            wf10_sun_matches,
            key=lambda m: (_safe_int_field(m.sequence_in_round, 0), m.match_code or ""),
        ):
            try:
                sun_boxes.append(
                    _build_rr_match_box(
                        m,
                        team_map,
                        assignment_map,
                        slot_map,
                        _safe_int_field(m.round_index, 1) or 1,
                        include_court=_match_show_scheduled_court(tournament, event, m, assignment_map, slot_map),
                        photo_versions=photo_versions,
                    )
                )
            except Exception:
                logger.exception(
                    "public_round_robin: failed to build WF10 Sunday box for match %s (%s)",
                    m.id,
                    m.match_code,
                )
        pools.append(
            RRPool(
                pool_code=_WF10_PLACEMENT_POOL_CODE,
                pool_label=_pool_label(_WF10_PLACEMENT_POOL_CODE),
                matches=sun_boxes,
            )
        )

    if rain_place_matches:
        for bucket in ("TOP_PLACE", "BOT_PLACE"):
            bucket_matches = [m for m in rain_place_matches if rain_placement_bucket(m.match_code) == bucket]
            if not bucket_matches:
                continue
            place_boxes = []
            for m in sorted(
                bucket_matches,
                key=lambda m: (_safe_int_field(m.sequence_in_round, 0), m.match_code or ""),
            ):
                try:
                    place_boxes.append(
                        _build_rr_match_box(
                            m,
                            team_map,
                            assignment_map,
                            slot_map,
                            _safe_int_field(m.round_index, 1) or 1,
                            include_court=_match_show_scheduled_court(tournament, event, m, assignment_map, slot_map),
                            photo_versions=photo_versions,
                        )
                    )
                except Exception:
                    logger.exception(
                        "public_round_robin: failed to build rain final box for match %s (%s)",
                        m.id,
                        m.match_code,
                    )
            pools.append(
                RRPool(
                    pool_code=bucket,
                    pool_label=_pool_label(bucket),
                    matches=place_boxes,
                )
            )
        pools.sort(key=lambda pool: _pool_display_sort_key(pool.pool_code))

    response_show_court = _public_show_court_info(tournament) or any(
        box.court_label for pool in pools for box in pool.matches
    )
    rain_tiebreaker = (
        "*Group order: wins, then head-to-head when two teams are tied, then game difference, then seed. "
        "Friendly matches do not count."
    )
    return RoundRobinResponse(
        tournament_name=tournament.name,
        event_name=event.name,
        pools=pools,
        standings=standings_list,
        show_court_info=response_show_court,
        **({"tiebreaker_note": rain_tiebreaker} if is_rain else {}),
    )


def _rr_team_line(
    team_id: Optional[int],
    placeholder: Optional[str],
    team_map: Dict[int, Team],
    *,
    loss_sunday: bool = False,
) -> str:
    if team_id:
        t = team_map.get(team_id)
        if t:
            return _public_short_team_name(t)
    if placeholder:
        if placeholder.startswith("SEED_"):
            return f"Seed {placeholder[5:]}"
        if placeholder.startswith("ConsL"):
            return f"Cons Seed {placeholder[5:]}"
        # WF_10 winners / losers flight ranks before advancement fills teams.
        if len(placeholder) >= 2 and placeholder[0] == "W" and placeholder[1:].isdigit():
            return f"Winner #{placeholder[1:]}"
        if len(placeholder) >= 2 and placeholder[0] == "L" and placeholder[1:].isdigit():
            # Sunday placement is Pool C standings (#1 vs #2, #3 vs #4).
            if loss_sunday:
                return f"Pool C #{placeholder[1:]}"
            return f"Loser #{placeholder[1:]}"
        # Cross-pool placement slots: A/B (WF_10) or C/D (WF_14).
        if len(placeholder) == 2 and placeholder[0] in ("A", "B", "C", "D") and placeholder[1].isdigit():
            return f"Pool {placeholder[0]} #{placeholder[1]}"
        return placeholder
    return "TBD"


# ── Public schedule ─────────────────────────────────────────────────────


class ScheduleMatchItem(BaseModel):
    match_id: int
    match_number: int
    match_code: str
    stage: str
    event_id: int
    event_name: str
    division_name: Optional[str] = None
    day_index: int
    day_label: str
    scheduled_time: Optional[str] = None
    sort_time: Optional[str] = None  # 24h "HH:MM" for correct chronological sorting
    court_name: Optional[str] = None
    status: str
    team1_display: str
    team2_display: str
    team1_full_name: str
    team2_full_name: str
    score_display: Optional[str] = None
    winner_team_id: Optional[int] = None
    team_a_id: Optional[int] = None
    team_b_id: Optional[int] = None


class ScheduleEventOption(BaseModel):
    event_id: int
    event_name: str


class ScheduleDayOption(BaseModel):
    day_index: int
    label: str


class PublicScheduleResponse(BaseModel):
    status: str = "OK"
    tournament_name: str
    published_version_id: int
    matches: List[ScheduleMatchItem]
    events: List[ScheduleEventOption]
    divisions: List[str]
    days: List[ScheduleDayOption]
    show_court_info: bool = True


_STAGE_MAP = {
    "WF": "WF",
    "RR": "RR",
    "MAIN": "BRACKET",
    "CONSOLATION": "CONS",
    "PLACEMENT": "PLACEMENT",
}


def _derive_division(match_code: str, match_type: str) -> Optional[str]:
    """Extract division name from match code."""
    if match_type == "RR":
        for pool_code, label in _POOL_LABELS.items():
            if f"_{pool_code}_" in match_code.upper():
                return label
        return None
    for div_code, label in _DIV_LABELS.items():
        if f"_{div_code}_" in match_code:
            return label
    return None


def _cap_first(value: str) -> str:
    """Uppercase only the first character, preserving internal casing (e.g. McDonald)."""
    return (value[:1].upper() + value[1:]) if value else value


def _cap_given_name(value: str) -> str:
    words = []
    for word in (value or "").split():
        words.append(_cap_first(word) if word[:1].islower() else word)
    return " ".join(words)


def _cap_partnership(value: str) -> str:
    parts = [_cap_given_name(part.strip()) for part in (value or "").split("/")]
    return " / ".join(part for part in parts if part)


def _schedule_short_player_name(value: Optional[str]) -> str:
    from app.services.person_names import given_name

    return _cap_given_name(given_name(value))


def _schedule_short_team_name(value: Optional[str]) -> str:
    from app.services.person_names import short_partnership

    return _cap_partnership(short_partnership(value))


def _public_short_team_name(team: Team) -> str:
    from app.services.person_names import label_matching_text

    label = label_matching_text(team.display_name, team.name)
    if team.display_name and label == (team.display_name or "").strip():
        return label
    return _cap_partnership(label) or team.display_name or team.name


def _public_team_name(team: Team) -> str:
    return team.name or team.display_name or f"Team {team.id}"


def _schedule_team_line(
    team_id: Optional[int],
    placeholder: Optional[str],
    team_map: Dict[int, Team],
    short: bool = True,
    source_match_id: Optional[int] = None,
    source_role: Optional[str] = None,
) -> str:
    if team_id:
        t = team_map.get(team_id)
        if t:
            if short:
                return _public_short_team_name(t) or t.display_name or t.name
            return t.name
    feeder = _feeder_match_label(source_match_id, source_role)
    if feeder:
        return feeder
    text = (placeholder or "").strip()
    if text and _is_unresolved_feeder_code(text):
        return "Opponent TBD"
    return text or "TBD"


@router.get(
    "/public/tournaments/{tournament_id}/schedule",
    response_model=Union[PublicScheduleResponse, NotPublishedResponse],
)
def public_schedule(
    tournament_id: int,
    event_id: Optional[int] = Query(None),
    division: Optional[str] = Query(None),
    day: Optional[int] = Query(None),
    search: Optional[str] = Query(None),
    session: Session = Depends(get_session),
):
    """Public read-only schedule for a tournament."""
    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")

    version = _get_public_version(session, tournament_id)
    if not version:
        return NotPublishedResponse()
    show_court_info = _public_show_court_info(tournament)

    all_matches = load_owned_matches_for_version(
        session,
        tournament_id=tournament_id,
        schedule_version_id=version.id,
    )

    if not all_matches:
        return PublicScheduleResponse(
            tournament_name=tournament.name,
            published_version_id=version.id,
            matches=[],
            events=[],
            divisions=[],
            days=[],
            show_court_info=show_court_info,
        )

    # Bulk-load related data
    match_ids = [m.id for m in all_matches]
    assignments = session.exec(
        select(MatchAssignment).where(
            MatchAssignment.schedule_version_id == version.id,
            MatchAssignment.match_id.in_(match_ids),
        )
    ).all()
    assignment_map: Dict[int, MatchAssignment] = {a.match_id: a for a in assignments}

    slot_ids = list({a.slot_id for a in assignments})
    slots = session.exec(select(ScheduleSlot).where(ScheduleSlot.id.in_(slot_ids))).all() if slot_ids else []
    slot_map: Dict[int, ScheduleSlot] = {s.id: s for s in slots}

    team_ids = set()
    for m in all_matches:
        if m.team_a_id:
            team_ids.add(m.team_a_id)
        if m.team_b_id:
            team_ids.add(m.team_b_id)
    teams = session.exec(select(Team).where(Team.id.in_(list(team_ids)))).all() if team_ids else []
    team_map: Dict[int, Team] = {t.id: t for t in teams}

    event_ids = list({m.event_id for m in all_matches})
    events = session.exec(select(Event).where(Event.id.in_(event_ids))).all()
    event_map: Dict[int, Event] = {e.id: e for e in events}

    # Build flat list
    items: List[ScheduleMatchItem] = []
    all_event_options: Dict[int, str] = {}
    all_day_options: Dict[int, str] = {}

    for m in all_matches:
        ev = event_map.get(m.event_id)
        ev_name = ev.name if ev else "Unknown"
        all_event_options[m.event_id] = ev_name

        stage = _STAGE_MAP.get(m.match_type, m.match_type)
        div_name = _derive_division(m.match_code or "", m.match_type or "")

        a = assignment_map.get(m.id)
        slot = slot_map.get(a.slot_id) if a else None

        if slot:
            day_offset = (slot.day_date - tournament.start_date).days + 1
            weekday = slot.day_date.strftime("%A")
            month_day = slot.day_date.strftime("%B %d").replace(" 0", " ")
            day_label = f"{weekday}, {month_day}"
            all_day_options[day_offset] = day_label

            st = slot.start_time
            if isinstance(st, str):
                scheduled_time = _format_time(st)
                sort_time = st[:5] if len(st) >= 5 else st
            else:
                scheduled_time = st.strftime("%I:%M %p").lstrip("0") if st else None
                sort_time = st.strftime("%H:%M") if st else None

            court_name = (
                f"Court {slot.court_label}"
                if slot.court_label
                else (f"Court {slot.court_number}" if slot.court_number else None)
            )
            if court_name and court_name.lower().startswith("court court"):
                court_name = court_name[6:]
            if not _match_show_scheduled_court(tournament, ev, m, assignment_map, slot_map):
                court_name = None
        else:
            day_offset = 0
            day_label = "Unscheduled"
            scheduled_time = None
            sort_time = None
            court_name = None

        status = _public_match_status(m, a is not None)
        score = _public_score_display(m.score_json, final=status == "FINAL")

        t1_display = _schedule_team_line(
            m.team_a_id, m.placeholder_side_a, team_map, short=True,
            source_match_id=m.source_match_a_id, source_role=m.source_a_role,
        )
        t2_display = _schedule_team_line(
            m.team_b_id, m.placeholder_side_b, team_map, short=True,
            source_match_id=m.source_match_b_id, source_role=m.source_b_role,
        )
        t1_full = _schedule_team_line(
            m.team_a_id, m.placeholder_side_a, team_map, short=False,
            source_match_id=m.source_match_a_id, source_role=m.source_a_role,
        )
        t2_full = _schedule_team_line(
            m.team_b_id, m.placeholder_side_b, team_map, short=False,
            source_match_id=m.source_match_b_id, source_role=m.source_b_role,
        )

        items.append(
            ScheduleMatchItem(
                match_id=m.id,
                match_number=m.id,
                match_code=m.match_code or "",
                stage=stage,
                event_id=m.event_id,
                event_name=ev_name,
                division_name=div_name,
                day_index=day_offset,
                day_label=day_label,
                scheduled_time=scheduled_time,
                sort_time=sort_time,
                court_name=court_name,
                status=status,
                team1_display=t1_display,
                team2_display=t2_display,
                team1_full_name=t1_full,
                team2_full_name=t2_full,
                score_display=score,
                winner_team_id=m.winner_team_id,
                team_a_id=m.team_a_id,
                team_b_id=m.team_b_id,
            )
        )

    # Event and day pickers stay complete. Division/bracket choices follow the selected event.
    event_options = sorted(
        [ScheduleEventOption(event_id=eid, event_name=en) for eid, en in all_event_options.items()],
        key=lambda x: x.event_name,
    )
    day_options = sorted(
        [ScheduleDayOption(day_index=di, label=dl) for di, dl in all_day_options.items()],
        key=lambda x: x.day_index,
    )

    filtered = items
    if event_id is not None:
        filtered = [m for m in filtered if m.event_id == event_id]
    division_names = {m.division_name for m in filtered if m.division_name}
    division_order = list(_DIV_LABELS.values()) + list(_POOL_LABELS.values())
    division_list = sorted(
        division_names,
        key=lambda name: (division_order.index(name) if name in division_order else len(division_order), name),
    )

    if division:
        filtered = [m for m in filtered if m.division_name and m.division_name.upper() == division.upper()]
    if day is not None:
        filtered = [m for m in filtered if m.day_index == day]
    if search:
        q = search.lower()
        filtered = [
            m
            for m in filtered
            if q in m.team1_display.lower()
            or q in m.team2_display.lower()
            or q in m.team1_full_name.lower()
            or q in m.team2_full_name.lower()
        ]

    # Sort by day, time (24h), court
    filtered.sort(key=lambda m: (m.day_index, m.sort_time or "", m.court_name or ""))

    response_show_court = _public_show_court_info(tournament) or any(match.court_name for match in filtered)
    return PublicScheduleResponse(
        tournament_name=tournament.name,
        published_version_id=version.id,
        matches=filtered,
        events=event_options,
        divisions=division_list,
        days=day_options,
        show_court_info=response_show_court,
    )


class PublicTeamDirectoryItem(BaseModel):
    team_id: int
    event_id: int
    event_name: str
    seed: Optional[int] = None
    full_name: str
    players: List[str]
    photo_version: Optional[str] = None


class PublicTeamDirectoryResponse(BaseModel):
    status: str = "OK"
    tournament_name: str
    teams: List[PublicTeamDirectoryItem]


def _public_player_names(team: Team, linked_names: List[str]) -> List[str]:
    """Names players can search. Phone numbers and emails are never included."""
    raw = " ".join((team.name or "").split())
    raw = re.sub(r"\s+\(\d+\)$", "", raw).strip()
    if "/" in raw:
        parts = [part.strip() for part in raw.split("/") if part.strip()]
    elif "&" in raw:
        parts = [part.strip() for part in raw.split("&") if part.strip()]
    else:
        parts = [raw] if raw else []
    names: List[str] = []
    for part in parts:
        cleaned = re.sub(r"\s+\(\d+\)$", "", part).strip()
        cleaned = re.sub(r"\s+-\s+[A-Z]{2}$", "", cleaned).strip()
        cleaned = re.sub(r",\s*[^,]+,\s*[A-Z]{2}$", "", cleaned, flags=re.IGNORECASE).strip()
        cleaned = re.sub(
            r",\s*[^,]+,\s*[A-Za-z][A-Za-z]+(?:\s+[A-Za-z]+)?$",
            "",
            cleaned,
        ).strip()
        cleaned = re.sub(r",\s*[A-Z]{2}$", "", cleaned, flags=re.IGNORECASE).strip()
        if cleaned and cleaned not in names:
            names.append(cleaned)
    for extra in linked_names:
        cleaned = " ".join((extra or "").split())
        cleaned = re.sub(r"\s+\(\d+\)$", "", cleaned).strip()
        if cleaned and cleaned not in names:
            names.append(cleaned)
    return names


@router.get(
    "/public/tournaments/{tournament_id}/teams",
    response_model=Union[PublicTeamDirectoryResponse, NotPublishedResponse],
)
def public_team_directory(
    tournament_id: int,
    session: Session = Depends(get_session),
):
    """Searchable public team names and photo versions. No contact details."""
    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")
    version = _get_public_version(session, tournament_id)
    if not version:
        return NotPublishedResponse()

    events = session.exec(select(Event).where(Event.tournament_id == tournament_id)).all()
    event_map = {event.id: event for event in events if event.id is not None}
    event_ids = list(event_map)
    teams = session.exec(select(Team).where(Team.event_id.in_(event_ids))).all() if event_ids else []
    matches = []
    if version.id is not None:
        matches = list(
            session.exec(select(Match).where(Match.schedule_version_id == version.id)).all()
        )
    draw_sizes = {
        event.id: int(event.team_count or 0)
        for event in events
        if event.id is not None
    }
    from app.services.active_roster import visible_roster_teams

    teams = visible_roster_teams(list(teams), matches, draw_sizes)
    team_ids = [team.id for team in teams if team.id is not None]
    links = session.exec(select(TeamPlayer).where(TeamPlayer.team_id.in_(team_ids))).all() if team_ids else []
    player_ids = list({link.player_id for link in links})
    players = session.exec(select(Player).where(Player.id.in_(player_ids))).all() if player_ids else []
    player_names = {player.id: player.full_name for player in players if player.id is not None}
    names_by_team: Dict[int, List[str]] = {}
    for link in links:
        name = player_names.get(link.player_id)
        if name:
            names_by_team.setdefault(link.team_id, []).append(name)
    photos = session.exec(
        select(TeamOfficialPhoto).where(TeamOfficialPhoto.tournament_id == tournament_id)
    ).all()
    photo_versions = {
        photo.team_id: photo.updated_at.isoformat() if photo.updated_at else None
        for photo in photos
    }

    items = []
    for team in teams:
        if team.id is None:
            continue
        event = event_map.get(team.event_id)
        items.append(
            PublicTeamDirectoryItem(
                team_id=team.id,
                event_id=team.event_id,
                event_name=event.name if event else "",
                seed=team.seed,
                full_name=team.name,
                players=_public_player_names(team, names_by_team.get(team.id, [])),
                photo_version=photo_versions.get(team.id),
            )
        )
    items.sort(key=lambda item: (item.event_name, item.full_name))
    return PublicTeamDirectoryResponse(tournament_name=tournament.name, teams=items)


@router.get("/public/tournaments/{tournament_id}/teams/{team_id}/photo")
def public_team_photo(
    tournament_id: int,
    team_id: int,
    session: Session = Depends(get_session),
):
    """Public pages receive the stored thumbnail. The camera file stays in storage."""
    from app.services.team_photo_storage import PhotoStorageUnavailable, display_thumb_response

    if not _get_public_version(session, tournament_id):
        raise HTTPException(status_code=404, detail="Team photo is not available")
    photo = session.exec(
        select(TeamOfficialPhoto).where(
            TeamOfficialPhoto.tournament_id == tournament_id,
            TeamOfficialPhoto.team_id == team_id,
        )
    ).first()
    if not photo or not photo.storage_key:
        raise HTTPException(status_code=404, detail="No official team photo")
    storage_key = photo.storage_key
    session.commit()
    try:
        return display_thumb_response(storage_key)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="No official team photo") from exc
    except PhotoStorageUnavailable as exc:
        raise HTTPException(status_code=503, detail="Team photo is temporarily unavailable") from exc
