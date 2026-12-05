"""
Desk Runtime Console: Staff-only endpoints for live tournament operations.
Now Playing / Up Next, score entry, auto-advancement, working draft management.
"""

import json
import logging
import os
import re
import threading
import time
from datetime import date, datetime, timezone
from datetime import time as dt_time
from typing import Any, Dict, List, Optional, Tuple
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import func, or_
from sqlmodel import Session, select

from app.database import get_session
from app.db_schema_patch import inspect_preassigned_automation_schema
from app.models.court_state import TournamentCourtState
from app.models.event import Event
from app.models.match import Match
from app.models.match_assignment import MatchAssignment
from app.models.match_checkin import MatchCheckIn
from app.models.match_lock import MatchLock
from app.models.match_score_correction import MatchScoreCorrection
from app.models.match_player_checkin import MatchPlayerCheckIn
from app.models.player import Player
from app.models.schedule_slot import ScheduleSlot
from app.models.schedule_version import ScheduleVersion
from app.models.slot_lock import SlotLock
from app.models.team import Team
from app.models.team_player import TeamPlayer
from app.models.temporary_player_lookup import TemporaryPlayerLookup
from app.models.tournament import Tournament
from app.services.advancement_service import apply_advancement_with_details, resolve_all_dependencies
from app.services.assignment_ownership import (
    AssignmentOwnershipError,
    create_owned_assignment,
    validate_assignment_ownership,
)
from app.services.court_assignment_mode import (
    is_preassigned,
    preassigned_court_block_reason,
    preassigned_reservations,
    resolve_court_assignment_mode,
)
from app.services.preassigned_dispatch import (
    OUTCOME_READY_TO_START,
    OUTCOME_WAITING_COURT,
    OUTCOME_WAITING_RELEASE,
    OUTCOME_WAITING_TIME,
    PreassignedSchemaNotReady,
    dispatch_after_court_freed,
    dispatch_court,
    is_opening_waterfall,
    match_fully_checked_in,
    preview_opening_release,
    put_courts_on,
    reevaluate_match,
    release_opening_slot,
)
from app.services.reschedule_engine import (
    RebuildDayConfig as RebuildDayConfigDC,
)
from app.services.reschedule_engine import (
    RescheduleParams,
    apply_rebuild,
    apply_reschedule,
    compute_feasibility,
    compute_rebuild_preview,
    compute_reschedule,
)
from app.services.schedule_slot_availability import (
    CourtSlotUnavailableError,
    all_desk_courts,
    court_display_for_slot,
    court_number_for_named_court,
    current_desk_slot_key,
    desk_operational_slot_keys,
    find_court_slot,
    format_slot_key_time_label,
    format_slot_time_label,
    iter_grid_slots,
    open_court_slot_keys,
    slot_key_for_slot,
    validate_checkin_court_assignment,
)
from app.services.checkin_reset import (
    CheckInResetRejected,
    arm_checkin_reset_if_not_ready,
    checkin_reset_blocks_start,
    clear_checkin_reset_if_ready,
    return_match_to_waiting_checkin,
)
from app.services.sms_automation import SmsAutomationEngine

logger = logging.getLogger(__name__)
_DEBUG_LOG_PATH = r"c:\RW Tournament Software\.cursor\debug.log"
_desk_snapshot_guard = threading.Lock()
_desk_snapshot_build_lock = threading.Lock()
_desk_snapshot_cache: Dict[Tuple[int, int, int], Tuple[float, Any]] = {}
_desk_snapshot_gen = 0


def _bump_desk_snapshot() -> None:
    """Drop cached desk boards after a check-in write."""
    global _desk_snapshot_gen
    with _desk_snapshot_guard:
        _desk_snapshot_gen += 1
        _desk_snapshot_cache.clear()


def _ensure_desk_day_run_table(bind) -> None:
    """Create the dashboard-day table when a deploy started before it existed."""
    from sqlalchemy import inspect, text

    from app.models.desk_day_run import DeskDayRun

    DeskDayRun.__table__.create(bind, checkfirst=True)
    columns = {column["name"] for column in inspect(bind).get_columns("deskdayrun")}
    missing = {
        "simulated_at": "DATETIME",
        "clock_anchor_at": "DATETIME",
        "clock_frozen": "BOOLEAN DEFAULT 0",
    }
    pending = [(name, column_type) for name, column_type in missing.items() if name not in columns]
    if not pending:
        return
    with bind.begin() as conn:
        for name, column_type in pending:
            conn.execute(text(f"ALTER TABLE deskdayrun ADD COLUMN {name} {column_type}"))


def _dashboard_day_states(session: Session, version_id: Optional[int]) -> List["DashboardDayState"]:
    if version_id is None:
        return []
    from sqlalchemy.exc import OperationalError

    from app.services.dashboard_progression import day_states

    _ensure_desk_day_run_table(session.get_bind())
    try:
        runs = day_states(session, version_id)
    except OperationalError:
        session.rollback()
        _ensure_desk_day_run_table(session.get_bind())
        runs = day_states(session, version_id)
    from app.services.dashboard_progression import clock_reading, ensure_clock_anchor

    measured_at = datetime.utcnow()
    repaired = False
    states: List[DashboardDayState] = []
    for run in runs:
        day_value = run.day_date
        started_at = run.started_at
        if ensure_clock_anchor(run, measured_at):
            session.add(run)
            repaired = True
        simulated, _measured = clock_reading(run, measured_at)
        states.append(
            DashboardDayState(
                day_date=day_value.isoformat() if hasattr(day_value, "isoformat") else str(day_value),
                started=True,
                paused=bool(run.paused),
                started_at=started_at.isoformat() if hasattr(started_at, "isoformat") else None,
                simulated_at=simulated.isoformat() if hasattr(simulated, "isoformat") else None,
                clock_frozen=bool(getattr(run, "clock_frozen", False)),
                server_now=measured_at.isoformat() + "Z",
            )
        )
    if repaired:
        session.commit()
    return states


def _desk_simulation_allowed(tournament: Tournament) -> bool:
    from app.services.result_simulator import simulation_allowed

    return simulation_allowed(tournament)


def _desk_trophy_pending(session: Session, tournament_id: int, version_id: int) -> int:
    from app.services.trophy import pending_award_count

    matches = session.exec(select(Match).where(Match.schedule_version_id == version_id)).all()
    return pending_award_count(session, tournament_id, matches)


def _arrived_team_ids(session: Session, version_id: Optional[int]) -> List[int]:
    if version_id is None:
        return []
    from app.services.dashboard_progression import arrived_team_ids

    return arrived_team_ids(session, version_id)


def _progress_started_days(session: Session, tournament: Tournament, version: Optional[ScheduleVersion]) -> None:
    if version is None or version.id is None or version.status != "draft":
        return
    try:
        from app.services.dashboard_progression import day_states, progress_version_day

        started = False
        for run in day_states(session, version.id):
            if run.paused:
                continue
            if progress_version_day(session, tournament, version, run.day_date):
                started = True
        if started:
            session.commit()
            _bump_desk_snapshot()
    except Exception:
        logger.exception("dashboard progression failed tournament=%s", getattr(tournament, "id", None))


def _agent_debug_log(hypothesis_id: str, location: str, message: str, data: Dict[str, Any]) -> None:
    try:
        payload = {
            "runId": "pre-fix",
            "hypothesisId": hypothesis_id,
            "location": location,
            "message": message,
            "data": data,
            "timestamp": int(datetime.utcnow().timestamp() * 1000),
        }
        with open(_DEBUG_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(payload, separators=(",", ":")) + "\n")
    except Exception:
        pass


router = APIRouter()


# ── Response models ─────────────────────────────────────────────────────

_STAGE_MAP = {
    "WF": "WF",
    "RR": "RR",
    "MAIN": "BRACKET",
    "CONSOLATION": "CONS",
    "PLACEMENT": "PLACEMENT",
}

_DIV_LABELS = {
    "BWW": "Division I",
    "BWL": "Division II",
    "BLW": "Division III",
    "BLL": "Division IV",
    # 24- and 28-team draws use three numbered brackets instead of WW/WL/LW/LL.
    "B1": "Division I",
    "B2": "Division II",
    "B3": "Division III",
}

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
    # Women's B seeds 25-28. Six matches, four teams.
    "DIV4": "Division IV",
}

MODE_COURT_MANAGEMENT = "court_management"
MODE_CHECKIN_MANAGEMENT = "checkin_management"
ALLOWED_DESK_MODES = {MODE_COURT_MANAGEMENT, MODE_CHECKIN_MANAGEMENT}


def _normalize_lookup_name(value: Optional[str]) -> str:
    raw = (value or "").strip().lower()
    return " ".join(raw.replace(",", " ").split())


def _strip_clone_suffix(value: Optional[str]) -> str:
    raw = " ".join((value or "").strip().split())
    if not raw:
        return ""
    return re.sub(r"\s+\(\d+\)$", "", raw).strip()


def _normalize_lookup_phone(value: Optional[str]) -> Optional[str]:
    digits = "".join(ch for ch in (value or "") if ch.isdigit())
    if not digits:
        return None
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return digits or None


def _normalize_lookup_email(value: Optional[str]) -> Optional[str]:
    email = (value or "").strip().lower()
    return email or None


def _parse_lookup_boolish_header(value: str) -> str:
    return _normalize_lookup_name(value).replace(" ", "_")


def _split_team_player_names(team_name: Optional[str]) -> List[str]:
    raw = (team_name or "").strip()
    if not raw:
        return []
    if "/" in raw:
        parts = [part.strip() for part in raw.split("/") if part.strip()]
    elif "&" in raw:
        parts = [part.strip() for part in raw.split("&") if part.strip()]
    else:
        parts = [raw]
    return parts[:2]


def _short_team_player_name(value: Optional[str]) -> str:
    from app.services.person_names import given_name

    return given_name(value)


def _short_team_display_name(value: Optional[str]) -> str:
    from app.services.person_names import short_partnership

    return short_partnership(value)


def _team_short_name(team: Team) -> str:
    from app.services.person_names import label_matching_text

    return label_matching_text(team.display_name, team.name) or team.display_name or team.name


def _team_full_name(team: Team) -> str:
    return team.name or team.display_name or f"Team {team.id}"


def _lookup_name_keys(value: Optional[str]) -> set[str]:
    """Full-name keys only. City suffixes and Last, First order do not create a new person."""
    from app.services.towel_roster import exact_person_name

    exact = exact_person_name(value)
    if len(exact.split()) < 2:
        return set()
    return {exact}


def _lookup_short_name_key(value: Optional[str]) -> Optional[str]:
    short_name = _short_team_player_name(value)
    normalized = _normalize_lookup_name(short_name)
    return normalized or None


def _person_name_tokens(value: Optional[str]) -> List[str]:
    """Person-name tokens. A city after a full name is ignored, and 'Last, First' is flipped."""
    raw = " ".join((value or "").strip().split())
    if not raw:
        return []
    if "," in raw:
        segments = [segment.strip() for segment in raw.split(",") if segment.strip()]
        if len(segments) >= 2:
            first_words = segments[0].split()
            second_words = segments[1].split()
            if len(first_words) == 1 and second_words:
                raw = f"{second_words[0]} {first_words[0]}"
            elif first_words:
                raw = segments[0]
    return [token for token in _normalize_lookup_name(raw).split() if token]


def _towel_names_compatible(candidate: Optional[str], lookup_name: Optional[str]) -> bool:
    """Same person for a towel only when the full names match. A shared first name is not a match."""
    from app.services.towel_roster import names_are_exact_person_match

    return names_are_exact_person_match(candidate, lookup_name)


def _registered_name_word(token: str) -> str:
    """A name word may contain an apostrophe or hyphen. Anything else is not part of the person."""
    trimmed = token.strip(".,")
    if not trimmed:
        return ""
    letters = [ch for ch in trimmed if ch.isalpha()]
    if not letters or any(ch not in set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ'-’") for ch in trimmed):
        return ""
    return trimmed


def _clean_registered_person(value: Optional[str]) -> Optional[str]:
    """A registered person's name. City suffixes, state codes, and draw placeholders are not people."""
    raw = " ".join((value or "").split())
    if not raw:
        return None
    if "," in raw:
        head = raw.split(",", 1)[0].strip()
        if len(head.split()) >= 2:
            raw = head
    lowered = raw.lower()
    if any(token in lowered for token in ("winner", "loser", "seed", "tbd", "bye", "awaiting")):
        return None
    words = [kept for word in raw.replace("/", " ").split() if (kept := _registered_name_word(word))]
    last_letters = "".join(ch for ch in (words[-1] if words else "") if ch.isalpha())
    if len(words) < 2 or len(last_letters) < 3:
        return None
    return " ".join(words)


def _player_identity_key(value: Optional[str]) -> Optional[str]:
    """Full given name plus surname. First-plus-last would merge Mary Ann Smith with Mary Smith."""
    from app.services.person_names import _norm_tokens

    cleaned = _clean_registered_person(value)
    tokens = _norm_tokens(cleaned or "")
    if len(tokens) < 2 or len(tokens[-1]) < 3:
        return None
    return " ".join(tokens)


def _ambiguous_person_short_names(labels: List[str]) -> set[str]:
    """First names that belong to more than one distinct person (first + last)."""
    identities_by_short: Dict[str, set[str]] = {}
    for label in labels:
        tokens = _person_name_tokens(label)
        if len(tokens) < 2:
            continue
        identities_by_short.setdefault(tokens[0], set()).add(f"{tokens[0]} {tokens[-1]}")
    return {short_name for short_name, identities in identities_by_short.items() if len(identities) > 1}


def _known_person_labels(players: List[Player], teams: List[Team]) -> List[str]:
    labels: List[str] = []
    for player in players:
        labels.extend([player.display_name or "", player.full_name or ""])
    for team in teams:
        for field in (team.display_name, team.name):
            labels.extend(_split_team_player_names(field))
    return labels


def _lookup_row_fits_player(row: TemporaryPlayerLookup, player: Player) -> bool:
    names = [name for name in (player.full_name, player.display_name) if (name or "").strip()]
    if not names:
        return True
    specific = [name for name in names if len(_person_name_tokens(name)) >= 2]
    lookup_name = row.source_name or row.normalized_name
    return any(_towel_names_compatible(name, lookup_name) for name in (specific or names))


def _lookup_row_for_names(
    names: List[str],
    lookup_by_name: Dict[str, TemporaryPlayerLookup],
    unique_lookup_by_short_name: Dict[str, TemporaryPlayerLookup],
    ambiguous_short_names: set[str],
) -> Optional[TemporaryPlayerLookup]:
    for name in names:
        if not (name or "").strip():
            continue
        for alias in _lookup_name_keys(name):
            if len(alias.split()) < 2:
                continue
            row = lookup_by_name.get(alias)
            if row is not None and _towel_names_compatible(name, row.source_name or row.normalized_name):
                return row
    return None


def _active_source_team_keys(session: Session, tournament_id: int) -> set[str]:
    """RW-OS team keys still on the active roster. Copied towel rows from another event are not in this set."""
    from app.services.active_roster import team_is_active

    teams = session.exec(
        select(Team).join(Event, Event.id == Team.event_id).where(Event.tournament_id == tournament_id)
    ).all()
    return {team.source_team_key for team in teams if team.source_team_key and team_is_active(team)}


def _lookup_rows_for_current_roster(
    rows: List[TemporaryPlayerLookup],
    active_keys: set[str],
) -> List[TemporaryPlayerLookup]:
    """Hide towel rows whose RW-OS key belongs to a roster that is no longer on this tournament."""
    return [row for row in rows if not row.source_team_key or row.source_team_key in active_keys]


def _compute_lookup_matched_names(session: Session, tournament_id: int) -> set[str]:
    players = session.exec(select(Player).where(Player.tournament_id == tournament_id)).all()
    matched_names: set[str] = set()
    for player in players:
        for source in (player.display_name, player.full_name):
            for alias in _lookup_name_keys(source):
                matched_names.add(alias)

    from app.services.active_roster import team_is_active

    teams = session.exec(
        select(Team).join(Event, Event.id == Team.event_id).where(Event.tournament_id == tournament_id)
    ).all()
    for team in teams:
        if not team_is_active(team):
            continue
        for field in (team.display_name, team.name):
            for name in _split_team_player_names(field):
                for alias in _lookup_name_keys(name):
                    matched_names.add(alias)
    return matched_names


def _serialize_lookup_items(
    rows: List[TemporaryPlayerLookup],
    matched_names: Optional[set[str]] = None,
) -> List["TemporaryPlayerLookupItem"]:
    return [
        TemporaryPlayerLookupItem(
            id=row.id,
            player_id=row.player_id,
            matched=bool(
                row.player_id
                or (
                    matched_names is not None
                    and any(
                        alias in matched_names for alias in _lookup_name_keys(row.source_name or row.normalized_name)
                    )
                )
            ),
            source_name=row.source_name,
            source_phone=row.source_phone,
            source_email=row.source_email,
            towel_color=row.towel_color,
            report_url=row.report_url,
        )
        for row in rows
        if row.id is not None
    ]


def _resolve_single_lookup_row(
    session: Session,
    tournament_id: int,
    payload: "TemporaryPlayerLookupUpsertRequest",
) -> Dict[str, Optional[str]]:
    source_name = (payload.source_name or "").strip()
    towel_color = (payload.towel_color or "").strip()
    report_url = (payload.report_url or "").strip() or None
    if not source_name:
        raise HTTPException(status_code=400, detail="Player name is required")
    if not towel_color:
        raise HTTPException(status_code=400, detail="Towel color is required")

    resolved_rows = _resolve_lookup_player_ids(
        session,
        tournament_id,
        [
            {
                "source_name": source_name,
                "source_phone": None,
                "source_email": None,
                "towel_color": towel_color,
                "report_url": report_url,
            }
        ],
    )
    if not resolved_rows:
        raise HTTPException(status_code=400, detail="Unable to save towel lookup row")
    return resolved_rows[0]


def _parse_temporary_player_lookup_rows(raw_text: str) -> List[Dict[str, Optional[str]]]:
    lines = [line.rstrip("\r") for line in (raw_text or "").splitlines() if line.strip()]
    if not lines:
        raise HTTPException(status_code=400, detail="Paste the Excel rows including a header row")

    header_cells = [_parse_lookup_boolish_header(cell) for cell in lines[0].split("\t")]
    index_map = {name: idx for idx, name in enumerate(header_cells)}
    name_idx = index_map.get("player_name")
    color_idx = index_map.get("towel_color")
    report_idx = index_map.get("report_url")

    has_header = name_idx is not None and color_idx is not None
    if has_header:
        data_lines = lines[1:]
    else:
        # No header row: assume positional columns Player Name, Towel Color,
        # Report URL (the last is optional). This lets users paste raw Excel
        # rows without first adding a header line.
        name_idx, color_idx, report_idx = 0, 1, 2
        data_lines = lines

    parsed: List[Dict[str, Optional[str]]] = []
    for raw_line in data_lines:
        fields = raw_line.split("\t")

        def _field(idx: Optional[int]) -> Optional[str]:
            if idx is None or idx >= len(fields):
                return None
            value = fields[idx].strip()
            return value or None

        source_name = _field(name_idx)
        towel_color = _field(color_idx)
        if not source_name or not towel_color:
            continue
        parsed.append(
            {
                "source_name": source_name,
                "source_phone": None,
                "source_email": None,
                "towel_color": towel_color,
                "report_url": _field(report_idx),
            }
        )

    if not parsed:
        raise HTTPException(
            status_code=400,
            detail="No valid rows found. Use tab-separated columns: Player Name, Towel Color, optional Report URL.",
        )
    return parsed


def _resolve_lookup_player_ids(
    session: Session,
    tournament_id: int,
    rows: List[Dict[str, Optional[str]]],
) -> List[Dict[str, Optional[str]]]:
    players = session.exec(select(Player).where(Player.tournament_id == tournament_id)).all()
    from app.services.player_identity import resolve_player_identity

    players_by_name: Dict[str, List[int]] = {}
    for player in players:
        if player.id is None:
            continue
        for source in (player.display_name, player.full_name):
            for player_name in _lookup_name_keys(source):
                players_by_name.setdefault(player_name, []).append(player.id)

    from app.services.active_roster import team_is_active

    teams = [
        team
        for team in session.exec(
            select(Team).join(Event, Event.id == Team.event_id).where(Event.tournament_id == tournament_id)
        ).all()
        if team_is_active(team)
    ]
    roster_names = {
        alias
        for team in teams
        for field in (team.display_name, team.name)
        for name in _split_team_player_names(field)
        for alias in _lookup_name_keys(name)
    }

    resolved: List[Dict[str, Optional[str]]] = []
    for row in rows:
        player_id: Optional[int] = None
        normalized_phone = _normalize_lookup_phone(row.get("source_phone"))
        normalized_email = _normalize_lookup_email(row.get("source_email"))
        normalized_names = _lookup_name_keys(row.get("source_name"))
        normalized_name = next(iter(normalized_names), "")

        decision = resolve_player_identity(
            players,
            full_name=row.get("source_name"),
            phone=normalized_phone,
            email=normalized_email,
        )
        player_id = decision.player_id
        if player_id is None and decision.status == "unmatched":
            matched_ids = {
                player_id_match for key in normalized_names for player_id_match in players_by_name.get(key, [])
            }
            if len(matched_ids) == 1:
                player_id = next(iter(matched_ids))

        resolved.append(
            {
                **row,
                "player_id": player_id,
                "normalized_name": normalized_name,
                "normalized_phone": normalized_phone,
                "normalized_email": normalized_email,
                "needs_review": decision.needs_review,
                "identity_status": decision.status if player_id is None else "matched",
                "matched_by_name": bool(
                    player_id is not None
                    or any(key in roster_names for key in normalized_names if len(key.split()) >= 2)
                ),
            }
        )
    return resolved


class DeskScoreCorrection(BaseModel):
    previous_score: Optional[str] = None
    corrected_score: Optional[str] = None
    previous_winner: Optional[str] = None
    corrected_winner: Optional[str] = None
    corrected_at: str
    staff_name: Optional[str] = None


class DeskMatchItem(BaseModel):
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
    sort_time: Optional[str] = None
    court_name: Optional[str] = None
    court_assignment_mode: str = "DYNAMIC_CHECKIN"
    status: str
    team1_id: Optional[int] = None
    team1_display: str
    team2_id: Optional[int] = None
    team2_display: str
    score_display: Optional[str] = None
    score_entry: Optional[str] = None
    score_corrections: List[DeskScoreCorrection] = []
    source_match_a_id: Optional[int] = None
    source_match_b_id: Optional[int] = None
    # Timeline fields
    created_at: Optional[str] = None
    started_at: Optional[str] = None
    completed_at: Optional[str] = None
    winner_display: Optional[str] = None
    winner_team_id: Optional[int] = None
    checkin_reset_pending: bool = False
    court_queued: bool = False
    duration_minutes: int = 0
    team1_defaulted: bool = False
    team2_defaulted: bool = False
    team1_notes: Optional[str] = None
    team2_notes: Optional[str] = None
    # Grid fields for drag-and-drop move
    slot_id: Optional[int] = None
    assignment_id: Optional[int] = None
    court_number: Optional[int] = None
    day_date: Optional[str] = None
    is_opening: bool = False
    championship_final: bool = False
    rr_final_team_ids: List[int] = []
    rr_champion_team_ids: List[int] = []
    rr_runner_up_team_ids: List[int] = []


class BoardCourtSlot(BaseModel):
    court_name: str
    now_playing: Optional[DeskMatchItem] = None
    up_next: Optional[DeskMatchItem] = None
    on_deck: Optional[DeskMatchItem] = None


class SnapshotSlot(BaseModel):
    slot_id: int
    day_date: str
    start_time: str
    end_time: str
    court_number: int
    court_label: str
    block_minutes: int
    is_active: bool = True
    scheduled_active: bool = True
    assigned_match_id: Optional[int] = None


class CourtAvailabilityWindow(BaseModel):
    day_date: str
    court_number: int
    start_time: str
    end_time: str
    kind: str


class PlayerCheckInState(BaseModel):
    player_id: Optional[int] = None
    player_display: str
    checked_in: bool = False
    checked_in_at: Optional[str] = None
    towel_color: Optional[str] = None
    report_url: Optional[str] = None
    phone_e164: Optional[str] = None
    sms_consent: Optional[str] = None
    lineup_slot: Optional[int] = None


class MatchCheckInSideState(BaseModel):
    side: str  # A | B
    team_id: Optional[int] = None
    team_display: str
    team_checked_in: bool = False
    team_checked_in_at: Optional[str] = None
    show_towels: bool = False
    players: List[PlayerCheckInState] = []
    players_checked_in: int = 0
    players_total: int = 0
    side_ready: bool = False
    ready_at: Optional[str] = None


class CheckInMatchItem(BaseModel):
    match_id: int
    match_number: int
    match_code: str
    event_id: Optional[int] = None
    event_name: str
    day_label: str
    scheduled_time: Optional[str] = None
    sort_time: Optional[str] = None
    slot_id: Optional[int] = None
    team1_notes: Optional[str] = None
    team2_notes: Optional[str] = None
    side_a: MatchCheckInSideState
    side_b: MatchCheckInSideState
    match_ready: bool = False
    ready_at: Optional[str] = None
    checkin_enabled: bool = False
    checkin_reset_pending: bool = False
    is_opening_entry: bool = False


class ReadyQueueItem(BaseModel):
    match_id: int
    match_number: int
    match_code: str
    event_name: str
    day_label: str
    scheduled_time: Optional[str] = None
    ready_at: Optional[str] = None
    team1_display: str
    team2_display: str


class ReadyAssignedItem(BaseModel):
    """PREASSIGNED match waiting on release, time, or court (Ready To Go — Assigned Court)."""

    match_id: int
    match_number: int
    match_code: str
    event_name: str
    day_label: str
    scheduled_time: Optional[str] = None
    court_name: Optional[str] = None
    team1_display: str
    team2_display: str
    status_label: str
    waiting_for_court: bool = False
    slot_key: Optional[str] = None
    is_opening: bool = False
    court_queued: bool = False
    dispatch_outcome: str


class OpeningReleaseEventSummaryResponse(BaseModel):
    event_id: int
    event_name: str
    ready_count: int
    awaiting_checkin_count: int
    match_ids: List[int] = []


class OpeningReleasePreviewResponse(BaseModel):
    slot_key: str
    day_date: str
    scheduled_time_label: str
    scheduled_count: int
    ready_count: int
    awaiting_checkin_count: int
    courts_available_count: int
    courts_occupied_count: int
    already_released: bool
    ready_match_ids: List[int] = []
    awaiting_checkin_match_ids: List[int] = []
    events: List[OpeningReleaseEventSummaryResponse] = []
    scope_note: str = ""


def _opening_release_preview_response(preview) -> OpeningReleasePreviewResponse:
    return OpeningReleasePreviewResponse(
        slot_key=preview.slot_key,
        day_date=preview.day_date.isoformat(),
        scheduled_time_label=preview.scheduled_time_label,
        scheduled_count=preview.scheduled_count,
        ready_count=preview.ready_count,
        awaiting_checkin_count=preview.awaiting_checkin_count,
        courts_available_count=preview.courts_available_count,
        courts_occupied_count=preview.courts_occupied_count,
        already_released=preview.already_released,
        ready_match_ids=preview.ready_match_ids,
        awaiting_checkin_match_ids=preview.awaiting_checkin_match_ids,
        events=[
            OpeningReleaseEventSummaryResponse(
                event_id=ev.event_id,
                event_name=ev.event_name,
                ready_count=ev.ready_count,
                awaiting_checkin_count=ev.awaiting_checkin_count,
                match_ids=ev.match_ids,
            )
            for ev in preview.events
        ],
        scope_note=preview.scope_note,
    )


class OpeningReleaseRequest(BaseModel):
    version_id: int
    day_date: str  # YYYY-MM-DD
    slot_key: str
    released_by: Optional[str] = None


class OpeningReleaseResponse(BaseModel):
    slot_key: str
    day_date: str
    already_released: bool
    started_match_ids: List[int] = []
    waiting_match_ids: List[int] = []
    errors: List[str] = []
    preview: OpeningReleasePreviewResponse


class PreassignedAutomationReadinessResponse(BaseModel):
    """Read-only operational check for PREASSIGNED automation schema."""

    ready: bool
    dialect: str
    opening_slot_release_table: bool
    court_dispatch_lock_table: bool
    uq_opening_slot_release_version_day_slot: bool
    uq_court_dispatch_lock_version_day_court: bool
    errors: List[str] = []


class AvailableCourtSlot(BaseModel):
    slot_id: int
    court_name: str
    day_label: str
    scheduled_time: Optional[str] = None
    currently_assigned_match_id: Optional[int] = None


class CheckInCourtWarning(BaseModel):
    court_name: Optional[str] = None
    match_id: Optional[int] = None
    message: str


class CheckInSlotOption(BaseModel):
    slot_key: str
    label: str
    day_label: str
    scheduled_time: Optional[str] = None
    slot_ids: List[int] = []


class DeskSnapshotResponse(BaseModel):
    tournament_id: int
    tournament_name: str
    tournament_timezone: Optional[str] = None
    version_id: int
    version_status: str
    courts: List[str]
    matches: List[DeskMatchItem]
    now_playing_by_court: Dict[str, DeskMatchItem]
    up_next_by_court: Dict[str, DeskMatchItem]
    on_deck_by_court: Dict[str, DeskMatchItem]
    board_by_court: List[BoardCourtSlot]
    slots: List[SnapshotSlot] = []
    court_availability: List[CourtAvailabilityWindow] = []
    management_mode: str = MODE_CHECKIN_MANAGEMENT
    checkin_matches: List[CheckInMatchItem] = []
    ready_queue: List[ReadyQueueItem] = []
    available_courts: List[str] = []
    available_slots: List[AvailableCourtSlot] = []
    checkin_slot_options: List[CheckInSlotOption] = []
    checkin_slot_rows: Dict[str, List[CheckInMatchItem]] = {}
    checkin_board_courts: List[str] = []
    active_checkin_slot_key: Optional[str] = None
    checkin_court_warnings: List[CheckInCourtWarning] = []
    ready_assigned_queue: List[ReadyAssignedItem] = []
    arrival_matches: List[CheckInMatchItem] = []
    dashboard_days: List["DashboardDayState"] = []
    arrived_team_ids: List[int] = []
    simulation_allowed: bool = False
    trophy_pending: int = 0


class DashboardDayState(BaseModel):
    day_date: str
    started: bool = True
    paused: bool = False
    started_at: Optional[str] = None
    simulated_at: Optional[str] = None
    clock_frozen: bool = False
    server_now: Optional[str] = None


class DeskManagementModeResponse(BaseModel):
    tournament_id: int
    version_id: int
    management_mode: str


class DeskManagementModeRequest(BaseModel):
    version_id: int
    management_mode: str


class TeamCheckInRequest(BaseModel):
    version_id: int
    side: str  # A | B
    checked_in: bool


class PlayerCheckInRequest(BaseModel):
    version_id: int
    side: str  # A | B
    player_id: int
    checked_in: bool


class ReadyQueueResponse(BaseModel):
    tournament_id: int
    version_id: int
    management_mode: str
    checkin_matches: List[CheckInMatchItem]
    ready_queue: List[ReadyQueueItem]
    available_courts: List[str]
    available_slots: List[AvailableCourtSlot]
    checkin_slot_options: List[CheckInSlotOption] = []
    checkin_slot_rows: Dict[str, List[CheckInMatchItem]] = {}
    checkin_board_courts: List[str] = []
    active_checkin_slot_key: Optional[str] = None
    checkin_court_warnings: List[CheckInCourtWarning] = []
    ready_assigned_queue: List[ReadyAssignedItem] = []


class TemporaryPlayerLookupItem(BaseModel):
    id: int
    player_id: Optional[int] = None
    matched: bool = False
    source_name: str
    source_phone: Optional[str] = None
    source_email: Optional[str] = None
    towel_color: str
    report_url: Optional[str] = None


class TemporaryPlayerLookupListResponse(BaseModel):
    tournament_id: int
    items: List[TemporaryPlayerLookupItem]


class TemporaryPlayerLookupImportRequest(BaseModel):
    raw_text: str


class TemporaryPlayerLookupUpsertRequest(BaseModel):
    source_name: str
    towel_color: str
    report_url: Optional[str] = None


class TowelExceptionRetryRequest(BaseModel):
    identity: Optional[str] = None


class TowelExceptionAssignRequest(BaseModel):
    identity: str
    towel_color: str


class TowelExceptionMatchRequest(BaseModel):
    identity: str
    rw_id: str


class TemporaryPlayerLookupImportResponse(BaseModel):
    tournament_id: int
    imported_count: int
    matched_count: int
    rejected_names: List[str] = []
    items: List[TemporaryPlayerLookupItem]


class TemporaryPlayerLookupClearResponse(BaseModel):
    tournament_id: int
    deleted_count: int


class AssignReadyMatchRequest(BaseModel):
    version_id: int
    match_id: int
    slot_id: int


class WorkingDraftResponse(BaseModel):
    version_id: int
    version_number: int
    status: str
    notes: Optional[str] = None
    created: bool = False


class FinalizeRequest(BaseModel):
    version_id: int
    score: Optional[str] = None
    winner_team_id: int
    is_default: bool = False
    is_retired: bool = False
    send_automation_texts: bool = True
    include_sms_preview: bool = False


class DownstreamUpdate(BaseModel):
    match_id: int
    slot_filled: str
    team_id: int
    team_name: str
    role: str
    next_day: Optional[str] = None
    next_time: Optional[str] = None
    next_court: Optional[str] = None
    opponent: Optional[str] = None


class AdvancementWarning(BaseModel):
    match_id: int
    reason: str
    detail: Optional[str] = None


class FinalizeResponse(BaseModel):
    match: DeskMatchItem
    downstream_updates: List[DownstreamUpdate]
    warnings: List[AdvancementWarning]
    auto_started: Optional[DeskMatchItem] = None
    sms_preview: Optional["FinalizeSmsPreviewResponse"] = None
    dispatch_errors: List[str] = []


class FinalizeSmsPreviewRecipient(BaseModel):
    team_id: Optional[int] = None
    team_name: Optional[str] = None
    player_id: Optional[int] = None
    player_name: Optional[str] = None
    phone: str
    message: str


class FinalizeSmsPreviewResponse(BaseModel):
    message_type: str
    total_messages: int
    recipients: List[FinalizeSmsPreviewRecipient]
    teams_with_next_match: int = 0
    teams_without_phone: int = 0
    blocked_test_mode: int = 0
    blocked_consent: int = 0
    deduped: int = 0
    redirected: int = 0
    disabled_reason: Optional[str] = None
    test_only: bool = False


class FinalizeSmsSendRequest(BaseModel):
    version_id: int


class FinalizeSmsSendResult(BaseModel):
    phone: str
    team_id: Optional[int] = None
    team_name: Optional[str] = None
    player_id: Optional[int] = None
    player_name: Optional[str] = None
    status: str
    error: Optional[str] = None
    intended_phone: Optional[str] = None
    delivery_phone: Optional[str] = None


class FinalizeSmsSendResponse(BaseModel):
    total: int
    sent: int
    failed: int
    skipped_no_phone: int
    skipped_consent: int = 0
    skipped_dedupe: int = 0
    skipped_test_mode: int = 0
    redirected: int = 0
    message_type: str
    results: List[FinalizeSmsSendResult]


class StatusRequest(BaseModel):
    version_id: int
    status: str
    allow_reopen_final: bool = False
    reset_started_at: bool = False


class StatusResponse(BaseModel):
    match_id: int
    status: str


class ReturnToWaitingCheckInRequest(BaseModel):
    version_id: int


class ReturnToWaitingCheckInResponse(BaseModel):
    match_id: int
    status: str
    previous_status: str


# ── Impact models ────────────────────────────────────────────────────────


class ImpactTarget(BaseModel):
    target_match_number: Optional[int] = None
    target_match_id: Optional[int] = None
    target_slot: Optional[str] = None  # "team_a" or "team_b"
    target_current_team_display: Optional[str] = None
    target_current_team_id: Optional[int] = None
    target_opponent_display: Optional[str] = None
    target_status: Optional[str] = None
    target_stage: Optional[str] = None
    target_event_name: Optional[str] = None
    target_division_name: Optional[str] = None
    target_day_label: Optional[str] = None
    target_time: Optional[str] = None
    target_court: Optional[str] = None
    waiting_on_match_id: Optional[int] = None
    waiting_on_match_number: Optional[int] = None
    waiting_on_role: Optional[str] = None  # WINNER | LOSER
    waiting_on_status: Optional[str] = None
    waiting_on_day_label: Optional[str] = None
    waiting_on_time: Optional[str] = None
    waiting_on_court: Optional[str] = None
    blocked_reason: Optional[str] = None  # SLOT_ALREADY_SET | TARGET_NOT_FOUND
    advanced: Optional[bool] = None  # set when source match is FINAL


class MatchImpactItem(BaseModel):
    match_id: int
    match_number: int
    match_code: str
    stage: str
    status: str
    team1_display: str
    team2_display: str
    team1_id: Optional[int] = None
    team2_id: Optional[int] = None
    winner_team_id: Optional[int] = None
    winner_target: Optional[ImpactTarget] = None
    loser_target: Optional[ImpactTarget] = None
    winner_terminal_label: Optional[str] = None
    loser_terminal_label: Optional[str] = None


class ImpactResponse(BaseModel):
    version_id: int
    impacts: List[MatchImpactItem]


# ── Conflict models ──────────────────────────────────────────────────────

DAILY_MATCH_CAP = 2


class ConflictCheckRequest(BaseModel):
    version_id: int
    action_type: str  # SET_IN_PROGRESS | FINALIZE | MOVE
    match_id: int
    target_slot_id: Optional[int] = None  # required for MOVE


class ConflictItem(BaseModel):
    code: str  # TEAM_ALREADY_PLAYING | DAY_CAP_EXCEEDED
    severity: str = "WARN"
    team_display: str
    message: str
    details: Dict[str, Any] = {}


class ConflictCheckResponse(BaseModel):
    conflicts: List[ConflictItem]


# ── Helpers ─────────────────────────────────────────────────────────────


def _format_score(score_json: Optional[Dict[str, Any]]) -> Optional[str]:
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


def _score_correction_items(session: Session, match_ids: List[int]) -> Dict[int, List[DeskScoreCorrection]]:
    if not match_ids:
        return {}
    rows = session.exec(
        select(MatchScoreCorrection)
        .where(MatchScoreCorrection.match_id.in_(match_ids))
        .order_by(MatchScoreCorrection.created_at.asc())
    ).all()
    grouped: Dict[int, List[DeskScoreCorrection]] = {}
    for row in rows:
        grouped.setdefault(row.match_id, []).append(
            DeskScoreCorrection(
                previous_score=row.previous_score,
                corrected_score=row.corrected_score,
                previous_winner=row.previous_winner_name,
                corrected_winner=row.corrected_winner_name,
                corrected_at=row.created_at.isoformat() if row.created_at else "",
                staff_name=row.created_by_name,
            )
        )
    return grouped


def _normalize_management_mode(value: Optional[str]) -> str:
    mode = (value or MODE_CHECKIN_MANAGEMENT).strip().lower()
    if mode not in ALLOWED_DESK_MODES:
        return MODE_CHECKIN_MANAGEMENT
    return mode


def _is_retired_score(score_json: Optional[Dict[str, Any]]) -> bool:
    if not score_json:
        return False
    if isinstance(score_json, dict):
        return "(RET" in str(score_json.get("display") or "").upper()
    if isinstance(score_json, str):
        return "(RET" in score_json.upper()
    return False


def _status_label_for_ready_assigned(outcome: str) -> str:
    if outcome == OUTCOME_WAITING_COURT:
        return "Waiting for Court"
    if outcome == "waiting_prior":
        return "Waiting for Court"
    if outcome == OUTCOME_WAITING_RELEASE:
        return "Waiting for Release"
    if outcome == OUTCOME_WAITING_TIME:
        return "Waiting for Scheduled Time"
    if outcome == OUTCOME_READY_TO_START:
        return "Ready — Assigned Court"
    return "Ready — Assigned Court"


def _build_ready_assigned_queue(
    session: Session,
    tournament: Tournament,
    version: ScheduleVersion,
    items: List[DeskMatchItem],
) -> List[ReadyAssignedItem]:
    """Designated-court matches stay on the court sheet and do not enter Ready To Go."""
    del session, tournament, version, items
    return []


def _checkin_contact_phone(team, player, lineup_slot):
    """P1 Cell / P2 Cell on the registered team, with the player profile only if that slot is empty."""
    from app.services.player_roster_sync import authoritative_display_phone

    return authoritative_display_phone(team, player, lineup_slot)


def _build_checkin_snapshot(
    session: Session,
    tournament: Tournament,
    version: ScheduleVersion,
    items: List[DeskMatchItem],
) -> tuple[
    List[CheckInMatchItem],
    List[ReadyQueueItem],
    List[str],
    List[AvailableCourtSlot],
    List[CheckInSlotOption],
    Dict[str, List[CheckInMatchItem]],
    List[str],
    Optional[str],
    List[CheckInCourtWarning],
    List[ReadyAssignedItem],
    List[CheckInMatchItem],
]:
    # region agent log
    _agent_debug_log(
        "H4",
        "desk.py:_build_checkin_snapshot:entry",
        "check-in snapshot build entry",
        {
            "tournamentId": tournament.id,
            "versionId": version.id,
            "incomingItemsCount": len(items),
        },
    )
    # endregion
    all_matches = session.exec(select(Match).where(Match.schedule_version_id == version.id)).all()
    match_map = {m.id: m for m in all_matches}
    assignments = session.exec(
        select(MatchAssignment).where(
            MatchAssignment.schedule_version_id == version.id,
        )
    ).all()
    assignment_map = {a.match_id: a for a in assignments}
    assignment_by_slot = {a.slot_id: a for a in assignments}

    slots = session.exec(select(ScheduleSlot).where(ScheduleSlot.schedule_version_id == version.id)).all()
    slot_map = {s.id: s for s in slots}
    sorted_slots = sorted(slots, key=lambda x: (x.day_date, x.start_time, x.court_number, x.id))
    grid_slots = iter_grid_slots(sorted_slots)

    slot_sort_key_by_match_id: Dict[int, tuple] = {}
    for match_id, assignment in assignment_map.items():
        slot = slot_map.get(assignment.slot_id)
        if slot is None:
            continue
        slot_sort_key_by_match_id[match_id] = (
            slot.day_date,
            slot.start_time,
            slot.court_number,
            match_id,
        )

    team_ids: set[int] = set()
    event_ids: set[int] = set()
    for m in all_matches:
        event_ids.add(m.event_id)
        if m.team_a_id:
            team_ids.add(m.team_a_id)
        if m.team_b_id:
            team_ids.add(m.team_b_id)
    team_map = (
        {
            t.id: t
            for t in session.exec(
                select(Team).where(Team.id.in_(list(team_ids)))  # type: ignore[arg-type]
            ).all()
        }
        if team_ids
        else {}
    )
    event_map = (
        {
            e.id: e
            for e in session.exec(
                select(Event).where(Event.id.in_(list(event_ids)))  # type: ignore[arg-type]
            ).all()
        }
        if event_ids
        else {}
    )
    candidates: List[tuple[Match, Optional[MatchAssignment], Optional[ScheduleSlot]]] = []
    arrival_rows: List[tuple[Match, Optional[MatchAssignment], Optional[ScheduleSlot]]] = []
    for m in all_matches:
        a = assignment_map.get(m.id)
        s = slot_map.get(a.slot_id) if a else None
        arrival_rows.append((m, a, s))
        status = (m.runtime_status or "SCHEDULED").upper()
        if status in ("FINAL", "IN_PROGRESS", "PAUSED"):
            continue
        if not a or not s:
            continue
        candidates.append((m, a, s))

    candidates.sort(key=lambda x: (x[2].day_date, x[2].start_time, x[2].court_number, x[0].id))  # type: ignore[union-attr]
    # The dynamic desk still lists only matches that have not started.
    # Arrival check-in keeps every match so a completed player stays in the tournament total.
    eligible = candidates

    eligible_match_ids = [m.id for (m, _a, _s) in eligible]

    from app.services.active_roster import team_is_active

    roster_teams = [
        team
        for team in session.exec(
            select(Team).join(Event, Event.id == Team.event_id).where(Event.tournament_id == tournament.id)
        ).all()
        if team_is_active(team)
    ]
    side_team_ids: set[int] = set()
    for m in all_matches:
        if m.team_a_id:
            side_team_ids.add(m.team_a_id)
        if m.team_b_id:
            side_team_ids.add(m.team_b_id)
    for team in roster_teams:
        if team.id is not None:
            side_team_ids.add(team.id)
            team_map.setdefault(team.id, team)

    team_player_rows = (
        session.exec(
            select(TeamPlayer)
            .where(TeamPlayer.team_id.in_(list(side_team_ids)))  # type: ignore[arg-type]
            .order_by(TeamPlayer.team_id, TeamPlayer.lineup_slot, TeamPlayer.id)
        ).all()
        if side_team_ids
        else []
    )
    players_by_team: Dict[int, List[int]] = {}
    slot_by_team_player: Dict[tuple[int, int], int] = {}
    player_ids: set[int] = set()
    for row in team_player_rows:
        players_by_team.setdefault(row.team_id, []).append(row.player_id)
        player_ids.add(row.player_id)
        if row.lineup_slot in (1, 2):
            slot_by_team_player[(row.team_id, row.player_id)] = int(row.lineup_slot)
    players = (
        session.exec(
            select(Player).where(Player.id.in_(list(player_ids)))  # type: ignore[arg-type]
        ).all()
        if player_ids
        else []
    )
    player_map = {p.id: p for p in players}
    lookup_rows = _lookup_rows_for_current_roster(
        session.exec(
            select(TemporaryPlayerLookup)
            .where(TemporaryPlayerLookup.tournament_id == tournament.id)
            .order_by(TemporaryPlayerLookup.updated_at.desc(), TemporaryPlayerLookup.id.desc())
        ).all(),
        _active_source_team_keys(session, tournament.id),
    )
    lookup_rows_by_player_id: Dict[int, List[TemporaryPlayerLookup]] = {}
    for row in lookup_rows:
        if row.player_id is not None:
            lookup_rows_by_player_id.setdefault(row.player_id, []).append(row)
    lookup_by_name: Dict[str, TemporaryPlayerLookup] = {}
    for row in lookup_rows:
        for alias in _lookup_name_keys(row.source_name or row.normalized_name):
            lookup_by_name.setdefault(alias, row)
    lookup_rows_by_short_name: Dict[str, List[TemporaryPlayerLookup]] = {}
    for row in lookup_rows:
        short_alias = _lookup_short_name_key(row.source_name or row.normalized_name)
        if short_alias:
            lookup_rows_by_short_name.setdefault(short_alias, []).append(row)
    unique_lookup_by_short_name = {
        short_alias: rows[0]
        for short_alias, rows in lookup_rows_by_short_name.items()
        if len({row.id for row in rows if row.id is not None}) == 1
    }
    from app.services.active_roster import team_is_active

    tournament_players = session.exec(select(Player).where(Player.tournament_id == tournament.id)).all()
    tournament_teams = [
        team
        for team in session.exec(
            select(Team).join(Event, Event.id == Team.event_id).where(Event.tournament_id == tournament.id)
        ).all()
        if team_is_active(team)
    ]
    ambiguous_short_names = _ambiguous_person_short_names(
        _known_person_labels(list(tournament_players), tournament_teams)
    )
    from app.services.towel_inventory import load_towel_inventory, slot_towel_index

    towel_by_slot = slot_towel_index(
        load_towel_inventory(session, tournament.id, version_id=version.id if version is not None else None)
    )
    players_by_identity: Dict[str, List[Player]] = {}
    for person in tournament_players:
        if person.id is None:
            continue
        for source in (person.full_name, person.display_name):
            identity = _player_identity_key(source)
            if not identity:
                continue
            bucket = players_by_identity.setdefault(identity, [])
            if all(existing.id != person.id for existing in bucket):
                bucket.append(person)
    roster_repairs: List[int] = []

    team_checkins = session.exec(
        select(MatchCheckIn).where(MatchCheckIn.schedule_version_id == version.id)
    ).all()
    team_checkin_map = {(r.match_id, (r.side or "").upper()): r for r in team_checkins}

    player_checkins = session.exec(
        select(MatchPlayerCheckIn).where(MatchPlayerCheckIn.schedule_version_id == version.id)
    ).all()
    player_checkin_map = {(r.match_id, (r.side or "").upper(), r.player_id): r for r in player_checkins}

    def _to_day_label(d) -> str:
        weekday = d.strftime("%A")
        month_day = d.strftime("%B %d").replace(" 0", " ")
        return f"{weekday}, {month_day}"

    def _to_sched_label(t) -> str:
        if isinstance(t, str):
            hhmm = t[:5] if len(t) >= 5 else t
            parts = hhmm.split(":")
            h, m = int(parts[0]), int(parts[1]) if len(parts) > 1 else 0
            return f"{(h % 12) or 12}:{m:02d} {'AM' if h < 12 else 'PM'}"
        return t.strftime("%I:%M %p").lstrip("0")

    checkin_matches: List[CheckInMatchItem] = []
    arrival_matches: List[CheckInMatchItem] = []

    def _append_checkin_rows(rows, target: List[CheckInMatchItem], fill_partners: bool, opening_entry: bool) -> None:
        for m, a, s in rows:
            match_status = (m.runtime_status or "SCHEDULED").upper()

            def build_side(side: str, team_id: Optional[int], fallback: Optional[str]) -> MatchCheckInSideState:
                side_key = side.upper()
                if fill_partners and not team_id:
                    return MatchCheckInSideState(
                        side=side_key,
                        team_id=None,
                        team_display=_team_display(None, None, team_map),
                    )
                team_row = team_checkin_map.get((m.id, side_key))
                team_checked = bool(team_row and team_row.team_checked_in)
                team_checked_at = team_row.checked_in_at if team_row else None
                show_towels = bool(team_id)

                player_states: List[PlayerCheckInState] = []
                team_obj = team_map.get(team_id) if team_id else None
                side_players = players_by_team.get(team_id or -1, [])
                side_player_times: List[datetime] = []
                slot_name_candidates: List[List[str]] = [[], []]
                source_priority = (
                    team_obj.name if team_obj else None,
                    team_obj.display_name if team_obj else None,
                    _team_display(team_id, fallback, team_map),
                )
                for idx in range(2):
                    for source in source_priority:
                        parts = _split_team_player_names(source)
                        if idx >= len(parts):
                            continue
                        part = parts[idx]
                        if part and part not in slot_name_candidates[idx]:
                            slot_name_candidates[idx].append(part)
                if fill_partners and team_id:
                    linked_identities: set[str] = set()
                    for linked_id in players_by_team.get(team_id, []):
                        linked_person = player_map.get(linked_id)
                        if linked_person is None:
                            continue
                        for source in (linked_person.full_name, linked_person.display_name):
                            linked_key = _player_identity_key(source)
                            if linked_key:
                                linked_identities.add(linked_key)
                    for idx, candidates in enumerate(slot_name_candidates):
                        label = _clean_registered_person(candidates[0] if candidates else None)
                        identity = _player_identity_key(label)
                        if not label or not identity or identity in linked_identities:
                            continue
                        matches = players_by_identity.get(identity, [])
                        if len(matches) > 1:
                            continue
                        if len(matches) == 1 and matches[0].id is not None:
                            resolved_id = matches[0].id
                        else:
                            created = Player(
                                tournament_id=tournament.id,
                                full_name=label,
                                display_name=label,
                            )
                            session.add(created)
                            session.flush()
                            resolved_id = created.id
                            if resolved_id is None:
                                continue
                            player_map[resolved_id] = created
                            players_by_identity[identity] = [created]
                            roster_repairs.append(resolved_id)
                        linked_ids = players_by_team.setdefault(team_id, [])
                        if resolved_id not in linked_ids:
                            session.add(
                                TeamPlayer(
                                    team_id=team_id,
                                    player_id=resolved_id,
                                    lineup_slot=idx + 1,
                                )
                            )
                            linked_ids.append(resolved_id)
                            slot_by_team_player[(team_id, resolved_id)] = idx + 1
                            roster_repairs.append(resolved_id)
                    side_players = list(players_by_team.get(team_id, []))
                for pid in side_players:
                    p = player_map.get(pid)
                    chk = player_checkin_map.get((m.id, side_key, pid))
                    checked = bool(chk and chk.checked_in)
                    checked_at = chk.checked_in_at if chk else None
                    lookup_row = next(
                        (
                            row
                            for row in lookup_rows_by_player_id.get(pid, [])
                            if p is None or _lookup_row_fits_player(row, p)
                        ),
                        None,
                    )
                    if lookup_row is None and p is not None:
                        lookup_row = _lookup_row_for_names(
                            [p.full_name or "", p.display_name or ""],
                            lookup_by_name,
                            unique_lookup_by_short_name,
                            ambiguous_short_names,
                        )
                    if lookup_row is None:
                        slot_index = len(player_states)
                        if slot_index < len(slot_name_candidates):
                            lookup_row = _lookup_row_for_names(
                                slot_name_candidates[slot_index],
                                lookup_by_name,
                                unique_lookup_by_short_name,
                                ambiguous_short_names,
                            )
                    if checked and checked_at:
                        side_player_times.append(checked_at)
                    lineup_slot = slot_by_team_player.get((team_id, pid)) if team_id else None
                    assigned_towel = towel_by_slot.get((team_id, lineup_slot)) if team_id and lineup_slot else None
                    if team_id and lineup_slot:
                        towel_color = assigned_towel.get("towelColor") if assigned_towel else None
                        report_url = assigned_towel.get("reportUrl") if assigned_towel else None
                    elif assigned_towel is not None:
                        towel_color = assigned_towel.get("towelColor")
                        report_url = assigned_towel.get("reportUrl")
                    else:
                        towel_color = lookup_row.towel_color if lookup_row else None
                        report_url = lookup_row.report_url if lookup_row else None
                    player_states.append(
                        PlayerCheckInState(
                            player_id=pid,
                            player_display=(p.display_name or p.full_name) if p else f"Player {pid}",
                            checked_in=checked,
                            checked_in_at=checked_at.isoformat() if checked_at else None,
                            towel_color=towel_color,
                            report_url=report_url,
                            phone_e164=_checkin_contact_phone(team_obj, p, slot_by_team_player.get((team_id, pid)) if team_id else None),
                            sms_consent=p.sms_consent_status if p else None,
                            lineup_slot=slot_by_team_player.get((team_id, pid)) if team_id else None,
                        )
                    )

                represented_names: set[str] = set()
                for state in player_states:
                    represented_names.update(_lookup_name_keys(state.player_display))
                if (fill_partners or not player_states) and len(player_states) < 2:
                    for slot_offset, slot_candidates in enumerate(slot_name_candidates, start=1):
                        slot_keys: set[str] = set()
                        for name in slot_candidates:
                            slot_keys.update(_lookup_name_keys(name))
                        if represented_names.intersection(slot_keys):
                            continue
                        lookup_row = _lookup_row_for_names(
                            slot_candidates,
                            lookup_by_name,
                            unique_lookup_by_short_name,
                            ambiguous_short_names,
                        )
                        fallback_name = slot_candidates[0] if slot_candidates else None
                        if not fallback_name:
                            continue
                        if fill_partners and (lookup_row is None or lookup_row.player_id is None):
                            continue
                        represented_names.update(_lookup_name_keys(fallback_name))
                        fallback_player_id = lookup_row.player_id if lookup_row else None
                        fallback_player = player_map.get(fallback_player_id) if fallback_player_id is not None else None
                        fallback_checkin = (
                            player_checkin_map.get((m.id, side_key, fallback_player_id))
                            if fallback_player_id is not None
                            else None
                        )
                        fallback_checked = bool(fallback_checkin and fallback_checkin.checked_in)
                        fallback_checked_at = fallback_checkin.checked_in_at if fallback_checkin else None
                        if fallback_checked and fallback_checked_at:
                            side_player_times.append(fallback_checked_at)
                        assigned_towel = towel_by_slot.get((team_id, slot_offset)) if team_id else None
                        if assigned_towel is not None:
                            towel_color = assigned_towel.get("towelColor")
                            report_url = assigned_towel.get("reportUrl")
                        else:
                            towel_color = lookup_row.towel_color if lookup_row else None
                            report_url = lookup_row.report_url if lookup_row else None
                        player_states.append(
                            PlayerCheckInState(
                                player_id=fallback_player_id,
                                player_display=fallback_name,
                                checked_in=fallback_checked,
                                checked_in_at=fallback_checked_at.isoformat() if fallback_checked_at else None,
                                towel_color=towel_color,
                                report_url=report_url,
                                phone_e164=_checkin_contact_phone(
                                    team_obj,
                                    fallback_player,
                                    slot_by_team_player.get((team_id, fallback_player_id)) if team_id and fallback_player_id else None,
                                ),
                                sms_consent=fallback_player.sms_consent_status if fallback_player else None,
                                lineup_slot=slot_by_team_player.get((team_id, fallback_player_id)) if team_id and fallback_player_id else None,
                            )
                        )

                players_total = len(side_players) or len([p for p in player_states if p.player_id is not None])
                players_checked = len([p for p in player_states if p.checked_in])
                side_ready = team_checked or (players_total > 0 and players_checked == players_total)
                ready_at_dt: Optional[datetime] = None
                if team_checked and team_checked_at:
                    ready_at_dt = team_checked_at
                elif side_ready and side_player_times:
                    ready_at_dt = max(side_player_times)

                return MatchCheckInSideState(
                    side=side_key,
                    team_id=team_id,
                    team_display=_team_display(team_id, fallback, team_map),
                    team_checked_in=team_checked,
                    team_checked_in_at=team_checked_at.isoformat() if team_checked_at else None,
                    show_towels=show_towels,
                    players=player_states,
                    players_checked_in=players_checked,
                    players_total=players_total,
                    side_ready=side_ready,
                    ready_at=ready_at_dt.isoformat() if ready_at_dt else None,
                )

            side_a = build_side("A", m.team_a_id, m.placeholder_side_a)
            side_b = build_side("B", m.team_b_id, m.placeholder_side_b)
            ready = side_a.side_ready and side_b.side_ready
            ready_at_vals = [d for d in [side_a.ready_at, side_b.ready_at] if d]
            ready_at = max(ready_at_vals) if ready_at_vals else None

            ev = event_map.get(m.event_id)
            event_name = ev.name if ev else "Unknown"
            target.append(
                CheckInMatchItem(
                    match_id=m.id,
                    match_number=m.id,
                    match_code=m.match_code or "",
                    event_id=m.event_id,
                    event_name=event_name,
                    day_label=_to_day_label(s.day_date) if s is not None else "Unscheduled",
                    scheduled_time=_to_sched_label(s.start_time) if s is not None else None,
                    sort_time=s.start_time.strftime("%H:%M") if s is not None else None,
                    slot_id=s.id if s is not None else None,
                    team1_notes=getattr(team_map.get(m.team_a_id), "notes", None) if m.team_a_id else None,
                    team2_notes=getattr(team_map.get(m.team_b_id), "notes", None) if m.team_b_id else None,
                    side_a=side_a,
                    side_b=side_b,
                    match_ready=ready,
                    ready_at=ready_at,
                    checkin_enabled=bool(
                        m.team_a_id and m.team_b_id and match_status not in ("IN_PROGRESS", "PAUSED", "FINAL")
                    ),
                    checkin_reset_pending=bool(getattr(m, "checkin_reset_pending", False)),
                    is_opening_entry=opening_entry,
                )
            )


    _append_checkin_rows(eligible, checkin_matches, False, False)
    opening_rows = [
        row
        for row in arrival_rows
        if is_opening_waterfall(row[0])
        and not row[0].source_match_a_id
        and not row[0].source_match_b_id
        and (row[0].team_a_id or row[0].team_b_id)
    ]
    _append_checkin_rows(opening_rows, arrival_matches, True, True)
    if roster_repairs:
        session.commit()

    ready_items: List[ReadyQueueItem] = []
    for cm in checkin_matches:
        if not cm.match_ready:
            continue
        m = match_map.get(cm.match_id)
        if not m:
            continue
        status = (m.runtime_status or "SCHEDULED").upper()
        if status in ("IN_PROGRESS", "PAUSED", "FINAL"):
            continue
        ready_slot = slot_map.get(cm.slot_id) if cm.slot_id is not None else None
        ready_event = event_map.get(m.event_id)
        if ready_slot is not None and is_preassigned(ready_event, ready_slot.day_date):
            # Preassigned matches already have a court. Check-in does not put them
            # in the dynamic ready-for-court queue.
            continue
        if bool(getattr(m, "court_queued", False)):
            continue
        ready_items.append(
            ReadyQueueItem(
                match_id=cm.match_id,
                match_number=cm.match_number,
                match_code=cm.match_code,
                event_name=cm.event_name,
                day_label=cm.day_label,
                scheduled_time=cm.scheduled_time,
                ready_at=cm.ready_at,
                team1_display=cm.side_a.team_display,
                team2_display=cm.side_b.team_display,
            )
        )
    ready_items.sort(key=lambda x: (x.ready_at or "9999", x.day_label, x.scheduled_time or "", x.match_id))

    active_courts = {m.court_name for m in items if m.court_name and (m.status in ("IN_PROGRESS", "PAUSED"))}
    closed_courts = {
        f"Court {s.court_label}" if not s.court_label.lower().startswith("court") else s.court_label
        for s in session.exec(
            select(TournamentCourtState).where(
                TournamentCourtState.tournament_id == tournament.id,
                TournamentCourtState.is_closed == True,  # noqa: E712
            )
        ).all()
    }

    # Keep Open Courts aligned to the same active board block used operationally.
    slot_key_by_match_id: Dict[int, str] = {}
    for match_id, assignment in assignment_map.items():
        slot = slot_map.get(assignment.slot_id)
        if not slot:
            continue
        slot_key_by_match_id[match_id] = slot_key_for_slot(slot)

    waiting_slot_keys = {
        slot_key_for_slot(slot_map[cm.slot_id])
        for cm in checkin_matches
        if not cm.match_ready and cm.slot_id is not None and cm.slot_id in slot_map
    }
    ready_slot_keys = {slot_key_by_match_id[r.match_id] for r in ready_items if r.match_id in slot_key_by_match_id}
    playing_slot_keys = {
        slot_key_by_match_id[m.match_id]
        for m in items
        if m.match_id in slot_key_by_match_id and m.status in ("IN_PROGRESS", "PAUSED")
    }
    ordered_slot_keys: List[str] = []
    seen_slot_keys: set[str] = set()
    for s in grid_slots:
        key = slot_key_for_slot(s)
        if key in seen_slot_keys:
            continue
        ordered_slot_keys.append(key)
        seen_slot_keys.add(key)
    activity_slot_keys = desk_operational_slot_keys(
        ordered_slot_keys,
        playing_keys=playing_slot_keys,
        ready_keys=ready_slot_keys,
        waiting_keys=waiting_slot_keys,
        grid_slots=grid_slots,
    )
    active_slot_key = (
        activity_slot_keys[0] if activity_slot_keys else (ordered_slot_keys[0] if ordered_slot_keys else None)
    )

    checkin_match_map = {cm.match_id: cm for cm in checkin_matches}
    slot_options_by_key: Dict[str, CheckInSlotOption] = {}
    slot_match_ids_by_key: Dict[str, List[int]] = {}
    for s in sorted_slots:
        key = f"{s.day_date.isoformat()}|{s.start_time.strftime('%H:%M')}"
        if key not in slot_options_by_key:
            day_label = _to_day_label(s.day_date)
            scheduled_time = _to_sched_label(s.start_time)
            slot_options_by_key[key] = CheckInSlotOption(
                slot_key=key,
                day_label=day_label,
                scheduled_time=scheduled_time,
                label=f"{s.day_date.isoformat()} {scheduled_time}",
                slot_ids=[],
            )
            slot_match_ids_by_key[key] = []
        slot_options_by_key[key].slot_ids.append(s.id)
        slot_assignment = assignment_by_slot.get(s.id)
        if slot_assignment and slot_assignment.match_id not in slot_match_ids_by_key[key]:
            slot_match_ids_by_key[key].append(slot_assignment.match_id)

    checkin_slot_options = list(slot_options_by_key.values())
    checkin_slot_rows: Dict[str, List[CheckInMatchItem]] = {}
    for option in checkin_slot_options:
        rows = [
            checkin_match_map[mid] for mid in slot_match_ids_by_key.get(option.slot_key, []) if mid in checkin_match_map
        ]
        rows.sort(key=lambda x: (x.match_number, x.match_id))
        checkin_slot_rows[option.slot_key] = rows

    assignable_slot_keys = activity_slot_keys or ([active_slot_key] if active_slot_key else [])
    playing_key_counts: Dict[str, int] = {}
    for playing_item in items:
        if playing_item.status not in ("IN_PROGRESS", "PAUSED"):
            continue
        playing_key = slot_key_by_match_id.get(playing_item.match_id)
        if playing_key:
            playing_key_counts[playing_key] = playing_key_counts.get(playing_key, 0) + 1
    current_board_key = current_desk_slot_key(
        assignable_slot_keys,
        playing_key_counts=playing_key_counts,
        ready_keys=ready_slot_keys,
    )
    if current_board_key:
        active_slot_key = current_board_key
    checkin_board_courts = all_desk_courts(
        tournament.court_names or [],
        grid_slots,
        extra_courts=active_courts,
    )
    checkin_board_court_set = set(checkin_board_courts)
    available_slots: List[AvailableCourtSlot] = []
    used_court: set[str] = set()

    def _append_available_slot(slot: ScheduleSlot) -> None:
        court_name = court_display_for_slot(slot)
        if court_name in used_court:
            return
        if court_name not in checkin_board_court_set:
            return
        if court_name in active_courts or court_name in closed_courts:
            return
        a = assignment_by_slot.get(slot.id)
        # A match that has not started does not take the court off this board.
        available_slots.append(
            AvailableCourtSlot(
                slot_id=slot.id,
                court_name=court_name,
                day_label=_to_day_label(slot.day_date),
                scheduled_time=_to_sched_label(slot.start_time),
                currently_assigned_match_id=a.match_id if a else None,
            )
        )
        used_court.add(court_name)

    # Follow the hour staff are checking in, then the one slot after it.
    # A ready 8:30 match keeps 8:30 as the start. Waiting-only 9:00 shows 9:00 and 10:00.
    open_anchor = current_board_key
    if not playing_slot_keys:
        open_activity = set(ready_slot_keys) | set(waiting_slot_keys)
        for key in ordered_slot_keys:
            if key in open_activity:
                open_anchor = key
                break
    for key in open_court_slot_keys(ordered_slot_keys, open_anchor):
        for s in grid_slots:
            if slot_key_for_slot(s) == key:
                _append_available_slot(s)

    available_courts = [s.court_name for s in available_slots]
    checkin_court_warnings: List[CheckInCourtWarning] = []
    seen_warning_keys: set[tuple] = set()

    def _add_warning(court_name: Optional[str], match_id: Optional[int], message: str) -> None:
        key = (court_name, match_id, message)
        if key in seen_warning_keys:
            return
        seen_warning_keys.add(key)
        checkin_court_warnings.append(CheckInCourtWarning(court_name=court_name, match_id=match_id, message=message))

    for assignment in assignments:
        slot = slot_map.get(assignment.slot_id)
        assigned_match = match_map.get(assignment.match_id)
        status = (assigned_match.runtime_status or "SCHEDULED").upper() if assigned_match else "SCHEDULED"
        if slot is None:
            _add_warning(
                None,
                assignment.match_id,
                (
                    f"Match {assignment.match_id} is still assigned to a court slot that was "
                    "removed from the Schedule Grid."
                ),
            )
            continue
        court_name = court_display_for_slot(slot)
        if status in ("IN_PROGRESS", "PAUSED") and court_name not in checkin_board_court_set:
            time_label = (
                format_slot_key_time_label(active_slot_key)
                if active_slot_key
                else format_slot_time_label(slot.start_time)
            )
            _add_warning(
                court_name,
                assignment.match_id,
                (f"{court_name} has an in-progress match but is not available for the {time_label} schedule slot."),
            )
    ready_assigned_queue = _build_ready_assigned_queue(session, tournament, version, items)

    # region agent log
    _agent_debug_log(
        "H5",
        "desk.py:_build_checkin_snapshot:return",
        "check-in snapshot build return summary",
        {
            "checkinMatchesCount": len(checkin_matches),
            "readyQueueCount": len(ready_items),
            "readyAssignedCount": len(ready_assigned_queue),
            "slotOptionsCount": len(checkin_slot_options),
            "slotRowsKeysCount": len(checkin_slot_rows.keys()),
            "slotOptionsPreview": [
                {
                    "slotKey": opt.slot_key,
                    "label": opt.label,
                    "slotIdsCount": len(opt.slot_ids or []),
                    "rowsCount": len(checkin_slot_rows.get(opt.slot_key, [])),
                }
                for opt in checkin_slot_options[:6]
            ],
        },
    )
    # endregion
    return (
        checkin_matches,
        ready_items,
        available_courts,
        available_slots,
        checkin_slot_options,
        checkin_slot_rows,
        checkin_board_courts,
        active_slot_key,
        checkin_court_warnings,
        ready_assigned_queue,
        arrival_matches,
    )


def _validate_score_text_for_match(score_text: str, match: Match) -> None:
    from app.services.score_parser import validate_score_for_match_type

    ok, message = validate_score_for_match_type(score_text, match.match_type, match.match_code)
    if not ok:
        raise HTTPException(status_code=400, detail=message or "Invalid score")


def _derive_division(match_code: str, match_type: str) -> Optional[str]:
    if match_type == "RR":
        for pool_code, label in _POOL_LABELS.items():
            if f"_{pool_code}_" in match_code.upper():
                return label
        return None
    for div_code, label in _DIV_LABELS.items():
        if f"_{div_code}_" in match_code:
            return label
    return None


def _team_display(
    team_id: Optional[int],
    placeholder: Optional[str],
    team_map: Dict[int, Team],
) -> str:
    if team_id:
        t = team_map.get(team_id)
        if t:
            return _team_short_name(t)
    return placeholder or "TBD"


def _resolve_version(
    session: Session,
    tournament: Tournament,
    version_id: Optional[int],
) -> ScheduleVersion:
    """Resolve which version to use for the desk snapshot.

    Priority: explicit version_id > active desk draft > published pointer > latest FINAL.
    The desk draft is preferred because it holds live runtime state (IN_PROGRESS, scores).
    """
    if version_id:
        v = session.get(ScheduleVersion, version_id)
        if not v or v.tournament_id != tournament.id:
            raise HTTPException(status_code=404, detail="Schedule version not found")
        return v

    desk_draft = session.exec(
        select(ScheduleVersion).where(
            ScheduleVersion.tournament_id == tournament.id,
            ScheduleVersion.status == "draft",
            ScheduleVersion.notes == DESK_DRAFT_TAG,
        )
    ).first()
    if desk_draft:
        return desk_draft

    if tournament.public_schedule_version_id:
        v = session.get(ScheduleVersion, tournament.public_schedule_version_id)
        if v:
            return v

    latest_final = session.exec(
        select(ScheduleVersion)
        .where(
            ScheduleVersion.tournament_id == tournament.id,
            ScheduleVersion.status == "final",
        )
        .order_by(ScheduleVersion.version_number.desc())
    ).first()
    if latest_final:
        return latest_final

    raise HTTPException(status_code=404, detail="No schedule exists")


def _build_match_items(
    session: Session,
    tournament: Tournament,
    version: ScheduleVersion,
    management_mode: str = MODE_CHECKIN_MANAGEMENT,
) -> tuple:
    """Build flat match list and court set. Returns (items, courts_set)."""
    all_matches = session.exec(select(Match).where(Match.schedule_version_id == version.id)).all()

    if not all_matches:
        return [], set()

    match_ids = [m.id for m in all_matches]
    assignments = session.exec(
        select(MatchAssignment).where(
            MatchAssignment.schedule_version_id == version.id,
            MatchAssignment.match_id.in_(match_ids),
        )
    ).all()
    assignment_map = {a.match_id: a for a in assignments}

    slot_ids = list({a.slot_id for a in assignments})
    slots = session.exec(select(ScheduleSlot).where(ScheduleSlot.id.in_(slot_ids))).all() if slot_ids else []
    slot_map = {s.id: s for s in slots}

    team_ids = set()
    for m in all_matches:
        if m.team_a_id:
            team_ids.add(m.team_a_id)
        if m.team_b_id:
            team_ids.add(m.team_b_id)
    teams = session.exec(select(Team).where(Team.id.in_(list(team_ids)))).all() if team_ids else []
    team_map = {t.id: t for t in teams}

    event_ids = list({m.event_id for m in all_matches})
    events = session.exec(select(Event).where(Event.id.in_(event_ids))).all()
    event_map = {e.id: e for e in events}

    items: List[DeskMatchItem] = []
    courts_set: set = set()
    from app.services.trophy import championship_final_ids, rr_match_marks

    final_ids = championship_final_ids(all_matches)
    last_rr, rr_champions, rr_runners = rr_match_marks(all_matches)

    for m in all_matches:
        ev = event_map.get(m.event_id)
        ev_name = ev.name if ev else "Unknown"
        stage = _STAGE_MAP.get(m.match_type, m.match_type)
        div_name = _derive_division(m.match_code or "", m.match_type or "")

        a = assignment_map.get(m.id)
        slot = slot_map.get(a.slot_id) if a else None
        court_mode = resolve_court_assignment_mode(ev, slot.day_date if slot else None)

        if slot:
            day_offset = (slot.day_date - tournament.start_date).days + 1
            weekday = slot.day_date.strftime("%A")
            month_day = slot.day_date.strftime("%B %d").replace(" 0", " ")
            day_label = f"{weekday}, {month_day}"

            st = slot.start_time
            if isinstance(st, str):
                sort_time = st[:5] if len(st) >= 5 else st
                parts = st.split(":")
                h, mn = int(parts[0]), int(parts[1]) if len(parts) > 1 else 0
                ampm = "AM" if h < 12 else "PM"
                h12 = h % 12 or 12
                scheduled_time = f"{h12}:{mn:02d} {ampm}"
            else:
                scheduled_time = st.strftime("%I:%M %p").lstrip("0") if st else None
                sort_time = st.strftime("%H:%M") if st else None

            court_name = court_display_for_slot(slot)
            # In check-in mode, hide pre-assigned scheduled matches unless explicitly
            # assigned at runtime through check-in queue flow. Preassigned dates keep
            # the scheduled court without entering that queue.
            status = (m.runtime_status or "SCHEDULED").upper()
            preassigned_hidden = (
                management_mode == MODE_CHECKIN_MANAGEMENT
                and court_mode != "PREASSIGNED"
                and status == "SCHEDULED"
                and (
                    a is not None
                    and (a.assigned_by or "").upper()
                    not in {"CHECKIN_DESK", "CHECKIN_PLACE", "CHECKIN_PLACE_SWAP"}
                )
            )
            if preassigned_hidden:
                # Keep time/slot context for check-in tables, but hide court board placement
                # until explicitly assigned through CHECKIN_DESK flow.
                court_name = None
            else:
                courts_set.add(court_name)
        else:
            day_offset = 0
            day_label = "Unscheduled"
            scheduled_time = None
            sort_time = None
            court_name = None

        status = (m.runtime_status or "SCHEDULED").upper()
        score = _format_score(m.score_json) if status == "FINAL" else None
        from app.services.score_parser import winner_perspective_text

        score_entry = winner_perspective_text(m.score_json) if status == "FINAL" else None

        winner_disp = None
        if m.winner_team_id and m.winner_team_id in team_map:
            wt = team_map[m.winner_team_id]
            winner_disp = wt.display_name or wt.name or f"Team {m.winner_team_id}"

        items.append(
            DeskMatchItem(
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
                court_assignment_mode=court_mode,
                status=status,
                team1_id=m.team_a_id,
                team1_display=_team_display(m.team_a_id, m.placeholder_side_a, team_map),
                team2_id=m.team_b_id,
                team2_display=_team_display(m.team_b_id, m.placeholder_side_b, team_map),
                score_display=score,
                score_entry=score_entry,
                source_match_a_id=m.source_match_a_id,
                source_match_b_id=m.source_match_b_id,
                created_at=m.created_at.isoformat() if m.created_at else None,
                started_at=_started_at_iso(m.started_at, tournament),
                completed_at=m.completed_at.isoformat() if m.completed_at else None,
                winner_display=winner_disp,
                winner_team_id=m.winner_team_id,
                checkin_reset_pending=bool(getattr(m, "checkin_reset_pending", False)),
                court_queued=bool(getattr(m, "court_queued", False)),
                duration_minutes=m.duration_minutes,
                team1_defaulted=bool(
                    team_map.get(m.team_a_id, None) and getattr(team_map[m.team_a_id], "is_defaulted", False)
                ),
                team2_defaulted=bool(
                    team_map.get(m.team_b_id, None) and getattr(team_map[m.team_b_id], "is_defaulted", False)
                ),
                team1_notes=getattr(team_map.get(m.team_a_id), "notes", None) if m.team_a_id else None,
                team2_notes=getattr(team_map.get(m.team_b_id), "notes", None) if m.team_b_id else None,
                slot_id=slot.id if slot else None,
                assignment_id=a.id if a else None,
                court_number=slot.court_number if slot else None,
                day_date=slot.day_date.isoformat() if slot else None,
                is_opening=court_mode == "PREASSIGNED" and is_opening_waterfall(m),
                championship_final=m.id in final_ids,
                rr_final_team_ids=last_rr.get(m.id, []),
                rr_champion_team_ids=rr_champions.get(m.id, []),
                rr_runner_up_team_ids=rr_runners.get(m.id, []),
            )
        )

    items.sort(key=lambda x: (x.day_index, x.sort_time or "", x.court_name or ""))
    corrections = _score_correction_items(session, [item.match_id for item in items])
    for item in items:
        item.score_corrections = corrections.get(item.match_id, [])
    return items, courts_set


def _select_in_progress_matches(matches: List[DeskMatchItem]) -> List[DeskMatchItem]:
    in_progress = [m for m in matches if m.status in ("IN_PROGRESS", "PAUSED")]
    in_progress.sort(
        key=lambda m: (m.started_at or "", m.day_date or "", m.sort_time or ""),
        reverse=True,
    )
    return in_progress


def _started_at_iso(value: Optional[datetime], tournament: Tournament) -> Optional[str]:
    """Real activations are UTC. Copy activations stay on the simulated clock."""
    if value is None:
        return None
    text = value.isoformat()
    from app.services.dashboard_progression import is_tournament_copy

    if is_tournament_copy(tournament) or value.tzinfo is not None or text.endswith("Z"):
        return text
    return text + "Z"


def _match_to_desk_item(
    match: Match,
    session: Session,
    tournament: Tournament,
) -> DeskMatchItem:
    """Convert a single Match to DeskMatchItem (for finalize response)."""
    team_ids = set()
    if match.team_a_id:
        team_ids.add(match.team_a_id)
    if match.team_b_id:
        team_ids.add(match.team_b_id)
    teams = session.exec(select(Team).where(Team.id.in_(list(team_ids)))).all() if team_ids else []
    team_map = {t.id: t for t in teams}

    ev = session.get(Event, match.event_id)
    ev_name = ev.name if ev else "Unknown"

    a = session.exec(
        select(MatchAssignment).where(
            MatchAssignment.schedule_version_id == match.schedule_version_id,
            MatchAssignment.match_id == match.id,
        )
    ).first()
    slot = session.get(ScheduleSlot, a.slot_id) if a else None

    if slot:
        day_offset = (slot.day_date - tournament.start_date).days + 1
        weekday = slot.day_date.strftime("%A")
        month_day = slot.day_date.strftime("%B %d").replace(" 0", " ")
        day_label = f"{weekday}, {month_day}"
        st = slot.start_time
        if isinstance(st, str):
            sort_time = st[:5]
            parts = st.split(":")
            h, mn = int(parts[0]), int(parts[1]) if len(parts) > 1 else 0
            ampm = "AM" if h < 12 else "PM"
            h12 = h % 12 or 12
            scheduled_time = f"{h12}:{mn:02d} {ampm}"
        else:
            scheduled_time = st.strftime("%I:%M %p").lstrip("0") if st else None
            sort_time = st.strftime("%H:%M") if st else None
        court_name = court_display_for_slot(slot)
    else:
        day_offset = 0
        day_label = "Unscheduled"
        scheduled_time = None
        sort_time = None
        court_name = None

    status = (match.runtime_status or "SCHEDULED").upper()
    score = _format_score(match.score_json) if status == "FINAL" else None
    from app.services.score_parser import winner_perspective_text

    score_entry = winner_perspective_text(match.score_json) if status == "FINAL" else None
    stage = _STAGE_MAP.get(match.match_type, match.match_type)
    div_name = _derive_division(match.match_code or "", match.match_type or "")

    winner_disp = None
    if match.winner_team_id:
        wt = team_map.get(match.winner_team_id)
        if wt:
            winner_disp = wt.display_name or wt.name or f"Team {match.winner_team_id}"
        else:
            wt2 = session.get(Team, match.winner_team_id)
            winner_disp = (wt2.display_name or wt2.name) if wt2 else f"Team {match.winner_team_id}"

    return DeskMatchItem(
        match_id=match.id,
        match_number=match.id,
        match_code=match.match_code or "",
        stage=stage,
        event_id=match.event_id,
        event_name=ev_name,
        division_name=div_name,
        day_index=day_offset,
        day_label=day_label,
        scheduled_time=scheduled_time,
        sort_time=sort_time,
        court_name=court_name,
        status=status,
        team1_id=match.team_a_id,
        team1_display=_team_display(match.team_a_id, match.placeholder_side_a, team_map),
        team2_id=match.team_b_id,
        team2_display=_team_display(match.team_b_id, match.placeholder_side_b, team_map),
        score_display=score,
        score_entry=score_entry,
        source_match_a_id=match.source_match_a_id,
        source_match_b_id=match.source_match_b_id,
        created_at=match.created_at.isoformat() if match.created_at else None,
        started_at=_started_at_iso(match.started_at, tournament),
        completed_at=match.completed_at.isoformat() if match.completed_at else None,
        winner_display=winner_disp,
        winner_team_id=match.winner_team_id,
        checkin_reset_pending=bool(getattr(match, "checkin_reset_pending", False)),
        court_queued=bool(getattr(match, "court_queued", False)),
        duration_minutes=match.duration_minutes,
        team1_defaulted=bool(
            team_map.get(match.team_a_id, None) and getattr(team_map[match.team_a_id], "is_defaulted", False)
        ),
        team2_defaulted=bool(
            team_map.get(match.team_b_id, None) and getattr(team_map[match.team_b_id], "is_defaulted", False)
        ),
        team1_notes=getattr(team_map.get(match.team_a_id), "notes", None) if match.team_a_id else None,
        team2_notes=getattr(team_map.get(match.team_b_id), "notes", None) if match.team_b_id else None,
        slot_id=slot.id if slot else None,
        assignment_id=a.id if a else None,
        court_number=slot.court_number if slot else None,
        day_date=slot.day_date.isoformat() if slot else None,
        is_opening=is_opening_waterfall(match),
        score_corrections=_score_correction_items(session, [match.id]).get(match.id, []),
    )


# ── C2.1 Desk Snapshot ─────────────────────────────────────────────────


@router.get(
    "/desk/tournaments/{tournament_id}/snapshot",
    response_model=DeskSnapshotResponse,
)
def desk_snapshot(
    tournament_id: int,
    version_id: Optional[int] = Query(None),
    session: Session = Depends(get_session),
):
    """Staff-only snapshot: all matches + now_playing + up_next per court."""
    # region agent log
    _agent_debug_log(
        "H6",
        "desk.py:desk_snapshot:entry",
        "desk snapshot endpoint entry",
        {
            "tournamentId": tournament_id,
            "versionId": version_id,
        },
    )
    # endregion
    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")

    version = _resolve_version(session, tournament, version_id)
    _desk_snapshot_build_lock.acquire()
    try:
        cache_key = (int(tournament_id), int(version.id), _desk_snapshot_gen)
        cached = _desk_snapshot_cache.get(cache_key)
        if (
            cached
            and time.monotonic() - cached[0] < 2
            and not os.environ.get("PYTEST_CURRENT_TEST")
        ):
            return cached[1]
        management_mode = _normalize_management_mode(getattr(tournament, "desk_management_mode", None))
        items, courts_set = _build_match_items(session, tournament, version, management_mode=management_mode)

        # Build slots array for the grid view
        all_slots = session.exec(select(ScheduleSlot).where(ScheduleSlot.schedule_version_id == version.id)).all()
        all_assignments = session.exec(
            select(MatchAssignment).where(MatchAssignment.schedule_version_id == version.id)
        ).all()
        slot_assignment_map = {a.slot_id: a.match_id for a in all_assignments}

        from app.services.court_availability import effectively_open_slot_ids

        open_slots = effectively_open_slot_ids(session, version.id)
        snapshot_slots: List[SnapshotSlot] = []
        for s in all_slots:
            court_label = s.court_label or str(s.court_number)
            court_display = f"Court {court_label}" if not court_label.lower().startswith("court") else court_label
            courts_set.add(court_display)
            st = s.start_time
            et = s.end_time
            snapshot_slots.append(
                SnapshotSlot(
                    slot_id=s.id,
                    day_date=s.day_date.isoformat(),
                    start_time=st.strftime("%H:%M") if hasattr(st, "strftime") else str(st)[:5],
                    end_time=et.strftime("%H:%M") if hasattr(et, "strftime") else str(et)[:5],
                    court_number=s.court_number,
                    court_label=court_label,
                    block_minutes=s.block_minutes,
                    is_active=s.id in open_slots,
                    scheduled_active=bool(s.is_active),
                    assigned_match_id=slot_assignment_map.get(s.id),
                )
            )

        from app.models.court_availability_override import CourtAvailabilityClosure, CourtAvailabilityOverride

        def _window_time(value) -> str:
            return value.strftime("%H:%M") if hasattr(value, "strftime") else str(value)[:5]

        availability_windows: List[CourtAvailabilityWindow] = []
        opening_rows = session.exec(
            select(CourtAvailabilityOverride)
            .where(CourtAvailabilityOverride.schedule_version_id == version.id)
            .order_by(CourtAvailabilityOverride.id)
        ).all()
        closing_rows = session.exec(
            select(CourtAvailabilityClosure)
            .where(CourtAvailabilityClosure.schedule_version_id == version.id)
            .order_by(CourtAvailabilityClosure.id)
        ).all()
        for row in opening_rows:
            availability_windows.append(
                CourtAvailabilityWindow(
                    day_date=row.day_date.isoformat(),
                    court_number=row.court_number,
                    start_time=_window_time(row.start_time),
                    end_time=_window_time(row.end_time),
                    kind="open",
                )
            )
        for row in closing_rows:
            availability_windows.append(
                CourtAvailabilityWindow(
                    day_date=row.day_date.isoformat(),
                    court_number=row.court_number,
                    start_time=_window_time(row.start_time),
                    end_time=_window_time(row.end_time),
                    kind="close",
                )
            )

        courts_sorted = sorted(
            courts_set,
            key=lambda c: (
                int("".join(ch for ch in c if ch.isdigit()) or "0"),
                c,
            ),
        )

        now_playing: Dict[str, DeskMatchItem] = {}
        up_next: Dict[str, DeskMatchItem] = {}
        on_deck: Dict[str, DeskMatchItem] = {}

        court_matches: Dict[str, List[DeskMatchItem]] = {}
        for m in items:
            if m.court_name:
                court_matches.setdefault(m.court_name, []).append(m)

        for court, matches in court_matches.items():
            in_progress = _select_in_progress_matches(matches)
            if in_progress:
                now_playing[court] = in_progress[0]

            non_final = [m for m in matches if m.status not in ("FINAL", "IN_PROGRESS", "PAUSED")]
            reference_day = in_progress[0].day_date if in_progress and in_progress[0].day_date else None
            if reference_day:
                # Do not surface next-day matches as Up Next / On Deck while a court is active today.
                non_final = [m for m in non_final if m.day_date == reference_day]
            if non_final:
                up_next[court] = non_final[0]
            if len(non_final) > 1:
                on_deck[court] = non_final[1]

        # Board: now_playing / up_next / on_deck per court (finals excluded)
        board: List[BoardCourtSlot] = []
        for court in courts_sorted:
            cms = court_matches.get(court, [])
            non_final_cms = [m for m in cms if m.status != "FINAL"]

            board_now = None
            board_up = None
            board_on = None

            in_prog = _select_in_progress_matches(non_final_cms)
            if in_prog:
                board_now = in_prog[0]

            remaining = [m for m in non_final_cms if m.match_id != (board_now.match_id if board_now else -1)]
            scheduled = [m for m in remaining if m.status not in ("IN_PROGRESS", "PAUSED")]
            reference_day = board_now.day_date if board_now and board_now.day_date else None
            if reference_day:
                # Keep the court board focused on the active day; hide cross-day spillover.
                scheduled = [m for m in scheduled if m.day_date == reference_day]
            if scheduled:
                board_up = scheduled[0]
            if len(scheduled) > 1:
                board_on = scheduled[1]

            board.append(
                BoardCourtSlot(
                    court_name=court,
                    now_playing=board_now,
                    up_next=board_up,
                    on_deck=board_on,
                )
            )

        checkin_matches: List[CheckInMatchItem] = []
        ready_queue: List[ReadyQueueItem] = []
        available_courts: List[str] = []
        available_slots: List[AvailableCourtSlot] = []
        checkin_slot_options: List[CheckInSlotOption] = []
        checkin_slot_rows: Dict[str, List[CheckInMatchItem]] = {}
        checkin_board_courts: List[str] = []
        active_checkin_slot_key: Optional[str] = None
        checkin_court_warnings: List[CheckInCourtWarning] = []
        ready_assigned_queue: List[ReadyAssignedItem] = []
        arrival_matches: List[CheckInMatchItem] = []
        if management_mode == MODE_CHECKIN_MANAGEMENT:
            (
                checkin_matches,
                ready_queue,
                available_courts,
                available_slots,
                checkin_slot_options,
                checkin_slot_rows,
                checkin_board_courts,
                active_checkin_slot_key,
                checkin_court_warnings,
                ready_assigned_queue,
                arrival_matches,
            ) = _build_checkin_snapshot(session, tournament, version, items)

        # region agent log
        _agent_debug_log(
            "H6",
            "desk.py:desk_snapshot:return",
            "desk snapshot endpoint return summary",
            {
                "tournamentId": tournament.id,
                "versionId": version.id,
                "managementMode": management_mode,
                "matchesCount": len(items),
                "snapshotSlotsCount": len(snapshot_slots),
                "checkinMatchesCount": len(checkin_matches),
                "checkinSlotOptionsCount": len(checkin_slot_options),
                "checkinSlotRowsKeysCount": len(checkin_slot_rows.keys()),
            },
        )
        # endregion
        response = DeskSnapshotResponse(
            tournament_id=tournament.id,
            tournament_name=tournament.name,
            tournament_timezone=tournament.timezone,
            version_id=version.id,
            version_status=version.status,
            courts=courts_sorted,
            matches=items,
            now_playing_by_court=now_playing,
            up_next_by_court=up_next,
            on_deck_by_court=on_deck,
            board_by_court=board,
            slots=snapshot_slots,
            court_availability=availability_windows,
            management_mode=management_mode,
            checkin_matches=checkin_matches,
            ready_queue=ready_queue,
            available_courts=available_courts,
            available_slots=available_slots,
            checkin_slot_options=checkin_slot_options,
            checkin_slot_rows=checkin_slot_rows,
            checkin_board_courts=checkin_board_courts,
            active_checkin_slot_key=active_checkin_slot_key,
            checkin_court_warnings=checkin_court_warnings,
            ready_assigned_queue=ready_assigned_queue,
            arrival_matches=arrival_matches,
            dashboard_days=_dashboard_day_states(session, version.id),
            arrived_team_ids=_arrived_team_ids(session, version.id),
            simulation_allowed=_desk_simulation_allowed(tournament),
            trophy_pending=_desk_trophy_pending(session, tournament.id, version.id),
        )
        if cache_key[2] == _desk_snapshot_gen:
            _desk_snapshot_cache[cache_key] = (time.monotonic(), response)
        return response
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Desk snapshot failed for tournament %s", tournament_id)
        raise HTTPException(status_code=500, detail=f"{type(exc).__name__}: {exc}") from exc
    finally:
        _desk_snapshot_build_lock.release()


@router.get(
    "/desk/tournaments/{tournament_id}/management-mode",
    response_model=DeskManagementModeResponse,
)
def get_management_mode(
    tournament_id: int,
    version_id: int = Query(...),
    session: Session = Depends(get_session),
):
    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")
    version = session.get(ScheduleVersion, version_id)
    if not version or version.tournament_id != tournament_id:
        raise HTTPException(status_code=404, detail="Schedule version not found")
    return DeskManagementModeResponse(
        tournament_id=tournament_id,
        version_id=version_id,
        management_mode=_normalize_management_mode(getattr(tournament, "desk_management_mode", None)),
    )


@router.patch(
    "/desk/tournaments/{tournament_id}/management-mode",
    response_model=DeskManagementModeResponse,
)
def set_management_mode(
    tournament_id: int,
    payload: DeskManagementModeRequest,
    session: Session = Depends(get_session),
):
    # region agent log
    _agent_debug_log(
        "H7",
        "desk.py:set_management_mode:entry",
        "set management mode request",
        {
            "tournamentId": tournament_id,
            "versionId": payload.version_id,
            "requestedMode": payload.management_mode,
        },
    )
    # endregion
    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")
    version = session.get(ScheduleVersion, payload.version_id)
    if not version or version.tournament_id != tournament_id:
        raise HTTPException(status_code=404, detail="Schedule version not found")
    if version.status != "draft":
        raise HTTPException(status_code=400, detail="Mode changes are only allowed on DRAFT versions")
    mode = _normalize_management_mode(payload.management_mode)
    if mode not in ALLOWED_DESK_MODES:
        raise HTTPException(status_code=400, detail="Invalid management_mode")
    tournament.desk_management_mode = mode
    session.add(tournament)
    session.commit()
    # region agent log
    _agent_debug_log(
        "H7",
        "desk.py:set_management_mode:return",
        "set management mode success",
        {
            "tournamentId": tournament_id,
            "versionId": payload.version_id,
            "mode": mode,
        },
    )
    # endregion
    return DeskManagementModeResponse(
        tournament_id=tournament_id,
        version_id=payload.version_id,
        management_mode=mode,
    )


def _sync_side_player_checkins(
    session: Session,
    *,
    tournament_id: int,
    version_id: int,
    match_id: int,
    team_id: Optional[int],
    side: str,
    checked: bool,
) -> None:
    """Write every roster player's check-in in this same save. One click, one commit."""
    if team_id is None:
        return
    now = datetime.utcnow()
    links = session.exec(select(TeamPlayer).where(TeamPlayer.team_id == team_id)).all()
    for link in links:
        player_row = session.exec(
            select(MatchPlayerCheckIn).where(
                MatchPlayerCheckIn.schedule_version_id == version_id,
                MatchPlayerCheckIn.match_id == match_id,
                MatchPlayerCheckIn.side == side,
                MatchPlayerCheckIn.player_id == link.player_id,
            )
        ).first()
        if player_row is None:
            player_row = MatchPlayerCheckIn(
                tournament_id=tournament_id,
                schedule_version_id=version_id,
                match_id=match_id,
                team_id=team_id,
                side=side,
                player_id=link.player_id,
            )
        player_row.team_id = team_id
        player_row.checked_in = checked
        player_row.checked_in_at = now if checked else None
        player_row.updated_at = now
        session.add(player_row)


@router.patch(
    "/desk/tournaments/{tournament_id}/matches/{match_id}/checkin/team",
    response_model=ReadyQueueResponse,
)
def set_team_checkin(
    tournament_id: int,
    match_id: int,
    payload: TeamCheckInRequest,
    quick: int = Query(0),
    session: Session = Depends(get_session),
):
    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")
    version = session.get(ScheduleVersion, payload.version_id)
    if not version or version.tournament_id != tournament_id:
        raise HTTPException(status_code=404, detail="Schedule version not found")
    if version.status != "draft":
        raise HTTPException(status_code=400, detail="Check-in updates are only allowed on DRAFT versions")
    if _normalize_management_mode(tournament.desk_management_mode) != MODE_CHECKIN_MANAGEMENT:
        raise HTTPException(status_code=400, detail="Check-In updates require checkin_management mode")

    match = session.get(Match, match_id)
    if not match or match.tournament_id != tournament_id or match.schedule_version_id != payload.version_id:
        raise HTTPException(status_code=404, detail="Match not found")
    side = (payload.side or "").strip().upper()
    if side not in ("A", "B"):
        raise HTTPException(status_code=400, detail="side must be A or B")

    team_id = match.team_a_id if side == "A" else match.team_b_id
    row = session.exec(
        select(MatchCheckIn).where(
            MatchCheckIn.schedule_version_id == payload.version_id,
            MatchCheckIn.match_id == match_id,
            MatchCheckIn.side == side,
        )
    ).first()
    if row is None:
        row = MatchCheckIn(
            tournament_id=tournament_id,
            schedule_version_id=payload.version_id,
            match_id=match_id,
            team_id=team_id,
            side=side,
        )
    row.team_id = team_id
    row.team_checked_in = bool(payload.checked_in)
    row.checked_in_at = datetime.utcnow() if payload.checked_in else None
    row.updated_at = datetime.utcnow()
    session.add(row)
    if quick:
        _sync_side_player_checkins(
            session,
            tournament_id=tournament_id,
            version_id=payload.version_id,
            match_id=match_id,
            team_id=team_id,
            side=side,
            checked=bool(payload.checked_in),
        )
    session.commit()
    session.refresh(match)
    clear_checkin_reset_if_ready(session, match)
    if not payload.checked_in:
        arm_checkin_reset_if_not_ready(session, match)
    if quick:
        if session.in_transaction():
            session.rollback()
        _bump_desk_snapshot()
        return JSONResponse({"ok": True})

    # Check-in only moves a match to Ready To Go. Put courts on, a score, or a drag starts it.

    items, _courts = _build_match_items(session, tournament, version, management_mode=MODE_CHECKIN_MANAGEMENT)
    (
        checkin_matches,
        ready_queue,
        available_courts,
        available_slots,
        checkin_slot_options,
        checkin_slot_rows,
        checkin_board_courts,
        active_checkin_slot_key,
        checkin_court_warnings,
        ready_assigned_queue,
        _arrival_matches,
    ) = _build_checkin_snapshot(session, tournament, version, items)
    return ReadyQueueResponse(
        tournament_id=tournament_id,
        version_id=payload.version_id,
        management_mode=MODE_CHECKIN_MANAGEMENT,
        checkin_matches=checkin_matches,
        ready_queue=ready_queue,
        available_courts=available_courts,
        available_slots=available_slots,
        checkin_slot_options=checkin_slot_options,
        checkin_slot_rows=checkin_slot_rows,
        checkin_board_courts=checkin_board_courts,
        active_checkin_slot_key=active_checkin_slot_key,
        checkin_court_warnings=checkin_court_warnings,
        ready_assigned_queue=ready_assigned_queue,
    )


def _propagate_player_attendance(
    session: Session,
    *,
    tournament_id: int,
    version_id: int,
    player_id: int,
    checked_in: bool,
    checked_in_at: Optional[datetime] = None,
) -> None:
    """One attendance record covers every team and match for this player."""
    links = session.exec(select(TeamPlayer).where(TeamPlayer.player_id == player_id)).all()
    team_ids = {link.team_id for link in links if link.team_id is not None}
    if not team_ids:
        return
    matches = session.exec(select(Match).where(Match.schedule_version_id == version_id)).all()
    now = checked_in_at or datetime.utcnow()
    for match in matches:
        for side, team_id in (("A", match.team_a_id), ("B", match.team_b_id)):
            if team_id not in team_ids or match.id is None:
                continue
            row = session.exec(
                select(MatchPlayerCheckIn).where(
                    MatchPlayerCheckIn.schedule_version_id == version_id,
                    MatchPlayerCheckIn.match_id == match.id,
                    MatchPlayerCheckIn.side == side,
                    MatchPlayerCheckIn.player_id == player_id,
                )
            ).first()
            if checked_in and row is not None and row.checked_in:
                continue
            if row is None:
                if not checked_in:
                    continue
                row = MatchPlayerCheckIn(
                    tournament_id=tournament_id,
                    schedule_version_id=version_id,
                    match_id=match.id,
                    team_id=team_id,
                    side=side,
                    player_id=player_id,
                )
            row.team_id = team_id
            row.checked_in = checked_in
            if checked_in:
                if row.checked_in_at is None:
                    row.checked_in_at = now
            else:
                row.checked_in_at = None
            row.updated_at = now
            session.add(row)


@router.patch(
    "/desk/tournaments/{tournament_id}/matches/{match_id}/checkin/player",
    response_model=ReadyQueueResponse,
)
def set_player_checkin(
    tournament_id: int,
    match_id: int,
    payload: PlayerCheckInRequest,
    quick: int = Query(0),
    all_matches: int = Query(0),
    session: Session = Depends(get_session),
):
    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")
    version = session.get(ScheduleVersion, payload.version_id)
    if not version or version.tournament_id != tournament_id:
        raise HTTPException(status_code=404, detail="Schedule version not found")
    if version.status != "draft":
        raise HTTPException(status_code=400, detail="Check-in updates are only allowed on DRAFT versions")
    if _normalize_management_mode(tournament.desk_management_mode) != MODE_CHECKIN_MANAGEMENT:
        raise HTTPException(status_code=400, detail="Check-In updates require checkin_management mode")

    match = session.get(Match, match_id)
    if not match or match.tournament_id != tournament_id or match.schedule_version_id != payload.version_id:
        raise HTTPException(status_code=404, detail="Match not found")
    side = (payload.side or "").strip().upper()
    if side not in ("A", "B"):
        raise HTTPException(status_code=400, detail="side must be A or B")
    team_id = match.team_a_id if side == "A" else match.team_b_id
    if not team_id:
        raise HTTPException(status_code=400, detail="No team assigned for this side")
    valid_link = session.exec(
        select(TeamPlayer).where(
            TeamPlayer.team_id == team_id,
            TeamPlayer.player_id == payload.player_id,
        )
    ).first()
    if not valid_link:
        lookup_link = session.exec(
            select(TemporaryPlayerLookup).where(
                TemporaryPlayerLookup.tournament_id == tournament_id,
                TemporaryPlayerLookup.player_id == payload.player_id,
            )
        ).first()
        if not lookup_link:
            raise HTTPException(status_code=400, detail="Player is not on this team roster")

    row = session.exec(
        select(MatchPlayerCheckIn).where(
            MatchPlayerCheckIn.schedule_version_id == payload.version_id,
            MatchPlayerCheckIn.match_id == match_id,
            MatchPlayerCheckIn.side == side,
            MatchPlayerCheckIn.player_id == payload.player_id,
        )
    ).first()
    if row is None:
        row = MatchPlayerCheckIn(
            tournament_id=tournament_id,
            schedule_version_id=payload.version_id,
            match_id=match_id,
            team_id=team_id,
            side=side,
            player_id=payload.player_id,
        )
    row.team_id = team_id
    attendance_at = row.checked_in_at if payload.checked_in and row.checked_in_at is not None else datetime.utcnow()
    row.checked_in = bool(payload.checked_in)
    if payload.checked_in:
        if row.checked_in_at is None:
            row.checked_in_at = attendance_at
    else:
        row.checked_in_at = None
    row.updated_at = attendance_at
    session.add(row)
    if payload.checked_in or all_matches:
        _propagate_player_attendance(
            session,
            tournament_id=tournament_id,
            version_id=payload.version_id,
            player_id=payload.player_id,
            checked_in=bool(payload.checked_in),
            checked_in_at=attendance_at if payload.checked_in else None,
        )
    session.commit()
    session.refresh(match)
    _progress_started_days(session, tournament, version)
    clear_checkin_reset_if_ready(session, match)
    if not payload.checked_in:
        arm_checkin_reset_if_not_ready(session, match)
    if quick:
        if session.in_transaction():
            session.rollback()
        _bump_desk_snapshot()
        return JSONResponse({"ok": True})

    items, _courts = _build_match_items(session, tournament, version, management_mode=MODE_CHECKIN_MANAGEMENT)
    (
        checkin_matches,
        ready_queue,
        available_courts,
        available_slots,
        checkin_slot_options,
        checkin_slot_rows,
        checkin_board_courts,
        active_checkin_slot_key,
        checkin_court_warnings,
        ready_assigned_queue,
        _arrival_matches,
    ) = _build_checkin_snapshot(session, tournament, version, items)
    return ReadyQueueResponse(
        tournament_id=tournament_id,
        version_id=payload.version_id,
        management_mode=MODE_CHECKIN_MANAGEMENT,
        checkin_matches=checkin_matches,
        ready_queue=ready_queue,
        available_courts=available_courts,
        available_slots=available_slots,
        checkin_slot_options=checkin_slot_options,
        checkin_slot_rows=checkin_slot_rows,
        checkin_board_courts=checkin_board_courts,
        active_checkin_slot_key=active_checkin_slot_key,
        checkin_court_warnings=checkin_court_warnings,
        ready_assigned_queue=ready_assigned_queue,
    )


@router.get(
    "/desk/tournaments/{tournament_id}/checkin/queue",
    response_model=ReadyQueueResponse,
)
def get_checkin_queue(
    tournament_id: int,
    version_id: int = Query(...),
    session: Session = Depends(get_session),
):
    # region agent log
    _agent_debug_log(
        "H8",
        "desk.py:get_checkin_queue:entry",
        "get check-in queue request",
        {
            "tournamentId": tournament_id,
            "versionId": version_id,
        },
    )
    # endregion
    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")
    version = session.get(ScheduleVersion, version_id)
    if not version or version.tournament_id != tournament_id:
        raise HTTPException(status_code=404, detail="Schedule version not found")

    mode = _normalize_management_mode(getattr(tournament, "desk_management_mode", None))
    items, _courts = _build_match_items(session, tournament, version, management_mode=mode)
    (
        checkin_matches,
        ready_queue,
        available_courts,
        available_slots,
        checkin_slot_options,
        checkin_slot_rows,
        checkin_board_courts,
        active_checkin_slot_key,
        checkin_court_warnings,
        ready_assigned_queue,
        _arrival_matches,
    ) = _build_checkin_snapshot(session, tournament, version, items)
    # region agent log
    _agent_debug_log(
        "H8",
        "desk.py:get_checkin_queue:return",
        "get check-in queue response",
        {
            "tournamentId": tournament_id,
            "versionId": version_id,
            "managementMode": mode,
            "checkinMatchesCount": len(checkin_matches),
            "slotOptionsCount": len(checkin_slot_options),
            "slotRowsKeysCount": len(checkin_slot_rows.keys()),
        },
    )
    # endregion
    return ReadyQueueResponse(
        tournament_id=tournament_id,
        version_id=version_id,
        management_mode=mode,
        checkin_matches=checkin_matches,
        ready_queue=ready_queue,
        available_courts=available_courts,
        available_slots=available_slots,
        checkin_slot_options=checkin_slot_options,
        checkin_slot_rows=checkin_slot_rows,
        checkin_board_courts=checkin_board_courts,
        active_checkin_slot_key=active_checkin_slot_key,
        checkin_court_warnings=checkin_court_warnings,
        ready_assigned_queue=ready_assigned_queue,
    )


@router.get(
    "/desk/preassigned-automation/readiness",
    response_model=PreassignedAutomationReadinessResponse,
)
def get_preassigned_automation_readiness(
    session: Session = Depends(get_session),
):
    """Authenticated read-only check that automation tables/constraints exist.

    Does not create tables, mutate data, or expose credentials/PII.
    """
    bind = session.get_bind()
    status = inspect_preassigned_automation_schema(bind)
    return PreassignedAutomationReadinessResponse(
        ready=bool(status["ready"]),
        dialect=str(status["dialect"]),
        opening_slot_release_table=bool(status["opening_slot_release_table"]),
        court_dispatch_lock_table=bool(status["court_dispatch_lock_table"]),
        uq_opening_slot_release_version_day_slot=bool(status["uq_opening_slot_release_version_day_slot"]),
        uq_court_dispatch_lock_version_day_court=bool(status["uq_court_dispatch_lock_version_day_court"]),
        errors=list(status["errors"]),  # type: ignore[arg-type]
    )


@router.get(
    "/desk/tournaments/{tournament_id}/opening-release/preview",
    response_model=OpeningReleasePreviewResponse,
)
def get_opening_release_preview(
    tournament_id: int,
    version_id: int = Query(...),
    day_date: str = Query(..., description="YYYY-MM-DD"),
    slot_key: str = Query(..., description="YYYY-MM-DD|HH:MM"),
    session: Session = Depends(get_session),
):
    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")
    version = session.get(ScheduleVersion, version_id)
    if not version or version.tournament_id != tournament_id:
        raise HTTPException(status_code=404, detail="Schedule version not found")
    try:
        parsed_day = date.fromisoformat(day_date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="day_date must be YYYY-MM-DD") from exc
    preview = preview_opening_release(session, tournament, version, day_date=parsed_day, slot_key=slot_key)
    return _opening_release_preview_response(preview)


@router.post(
    "/desk/tournaments/{tournament_id}/opening-release",
    response_model=OpeningReleaseResponse,
)
def post_opening_release(
    tournament_id: int,
    payload: OpeningReleaseRequest,
    session: Session = Depends(get_session),
):
    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")
    version = session.get(ScheduleVersion, payload.version_id)
    if not version or version.tournament_id != tournament_id:
        raise HTTPException(status_code=404, detail="Schedule version not found")
    if version.status != "draft":
        raise HTTPException(
            status_code=400,
            detail="Opening release is only allowed on DRAFT (operational) schedule versions",
        )
    if _normalize_management_mode(tournament.desk_management_mode) != MODE_CHECKIN_MANAGEMENT:
        raise HTTPException(status_code=400, detail="Opening release requires checkin_management mode")
    try:
        parsed_day = date.fromisoformat(payload.day_date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="day_date must be YYYY-MM-DD") from exc

    already = preview_opening_release(
        session, tournament, version, day_date=parsed_day, slot_key=payload.slot_key
    ).already_released
    try:
        release_row, dispatch_result = release_opening_slot(
            session,
            tournament,
            version,
            day_date=parsed_day,
            slot_key=payload.slot_key,
            released_by=payload.released_by,
        )
    except PreassignedSchemaNotReady as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    preview = preview_opening_release(session, tournament, version, day_date=parsed_day, slot_key=payload.slot_key)
    return OpeningReleaseResponse(
        slot_key=release_row.slot_key,
        day_date=release_row.day_date.isoformat(),
        already_released=already,
        started_match_ids=dispatch_result.started_match_ids,
        waiting_match_ids=dispatch_result.waiting_match_ids,
        errors=dispatch_result.errors,
        preview=_opening_release_preview_response(preview),
    )


class PutCourtsOnRequest(BaseModel):
    version_id: int


class SlotCheckInRequest(BaseModel):
    version_id: int
    slot_key: str


class PlaceMatchOnCourtRequest(BaseModel):
    version_id: int
    match_id: int
    court_name: str


def _court_number_from_label(court_name: str) -> Optional[int]:
    digits = "".join(ch for ch in (court_name or "") if ch.isdigit())
    return int(digits) if digits else None


@router.post("/desk/tournaments/{tournament_id}/checkin/put-courts-on")
def post_put_courts_on(
    tournament_id: int,
    payload: PutCourtsOnRequest,
    session: Session = Depends(get_session),
):
    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")
    version = session.get(ScheduleVersion, payload.version_id)
    if not version or version.tournament_id != tournament_id:
        raise HTTPException(status_code=404, detail="Schedule version not found")
    if version.status != "draft":
        raise HTTPException(status_code=400, detail="Put courts on is only allowed on DRAFT versions")
    if _normalize_management_mode(tournament.desk_management_mode) != MODE_CHECKIN_MANAGEMENT:
        raise HTTPException(status_code=400, detail="Put courts on requires checkin_management mode")
    try:
        put_courts_on(session, tournament, version)
    except PreassignedSchemaNotReady as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return desk_snapshot(tournament_id=tournament_id, version_id=payload.version_id, session=session)


@router.post(
    "/desk/tournaments/{tournament_id}/checkin/slot",
    response_model=ReadyQueueResponse,
)
def check_in_time_slot(
    tournament_id: int,
    payload: SlotCheckInRequest,
    session: Session = Depends(get_session),
):
    """Check in every known team in one time slot. Does not start matches."""
    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")
    version = session.get(ScheduleVersion, payload.version_id)
    if not version or version.tournament_id != tournament_id:
        raise HTTPException(status_code=404, detail="Schedule version not found")
    if version.status != "draft":
        raise HTTPException(status_code=400, detail="Check-in updates are only allowed on DRAFT versions")
    if _normalize_management_mode(tournament.desk_management_mode) != MODE_CHECKIN_MANAGEMENT:
        raise HTTPException(status_code=400, detail="Check-In updates require checkin_management mode")

    slots = session.exec(select(ScheduleSlot).where(ScheduleSlot.schedule_version_id == payload.version_id)).all()
    slot_ids = [slot.id for slot in slots if slot.id is not None and slot_key_for_slot(slot) == payload.slot_key]
    if not slot_ids:
        raise HTTPException(status_code=404, detail="Time slot not found")
    assignments = session.exec(
        select(MatchAssignment).where(
            MatchAssignment.schedule_version_id == payload.version_id,
            MatchAssignment.slot_id.in_(slot_ids),  # type: ignore[arg-type]
        )
    ).all()
    now = datetime.utcnow()
    for assignment in assignments:
        match = session.get(Match, assignment.match_id)
        if match is None:
            continue
        status = (match.runtime_status or "SCHEDULED").upper()
        if status in ("IN_PROGRESS", "PAUSED", "FINAL"):
            continue
        for side, team_id in (("A", match.team_a_id), ("B", match.team_b_id)):
            if team_id is None:
                continue
            row = session.exec(
                select(MatchCheckIn).where(
                    MatchCheckIn.schedule_version_id == payload.version_id,
                    MatchCheckIn.match_id == match.id,
                    MatchCheckIn.side == side,
                )
            ).first()
            if row is None:
                row = MatchCheckIn(
                    tournament_id=tournament_id,
                    schedule_version_id=payload.version_id,
                    match_id=match.id,
                    team_id=team_id,
                    side=side,
                )
            row.team_id = team_id
            row.team_checked_in = True
            row.checked_in_at = now
            row.updated_at = now
            session.add(row)
        session.flush()
        clear_checkin_reset_if_ready(session, match)
    session.commit()

    items, _courts = _build_match_items(session, tournament, version, management_mode=MODE_CHECKIN_MANAGEMENT)
    (
        checkin_matches,
        ready_queue,
        available_courts,
        available_slots,
        checkin_slot_options,
        checkin_slot_rows,
        checkin_board_courts,
        active_checkin_slot_key,
        checkin_court_warnings,
        ready_assigned_queue,
        _arrival_matches,
    ) = _build_checkin_snapshot(session, tournament, version, items)
    return ReadyQueueResponse(
        tournament_id=tournament_id,
        version_id=payload.version_id,
        management_mode=MODE_CHECKIN_MANAGEMENT,
        checkin_matches=checkin_matches,
        ready_queue=ready_queue,
        available_courts=available_courts,
        available_slots=available_slots,
        checkin_slot_options=checkin_slot_options,
        checkin_slot_rows=checkin_slot_rows,
        checkin_board_courts=checkin_board_courts,
        active_checkin_slot_key=active_checkin_slot_key,
        checkin_court_warnings=checkin_court_warnings,
        ready_assigned_queue=ready_assigned_queue,
    )


@router.post("/desk/tournaments/{tournament_id}/checkin/place")
def place_match_on_court(
    tournament_id: int,
    payload: PlaceMatchOnCourtRequest,
    session: Session = Depends(get_session),
):
    """Drop a checked-in match on a court. An open court starts it. A busy court queues it underneath."""
    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")
    version = session.get(ScheduleVersion, payload.version_id)
    if not version or version.tournament_id != tournament_id:
        raise HTTPException(status_code=404, detail="Schedule version not found")
    if version.status != "draft":
        raise HTTPException(status_code=400, detail="Assignments are only allowed on DRAFT versions")
    if _normalize_management_mode(tournament.desk_management_mode) != MODE_CHECKIN_MANAGEMENT:
        raise HTTPException(status_code=400, detail="Assignment endpoint requires checkin_management mode")

    match = session.get(Match, payload.match_id)
    if not match or match.tournament_id != tournament_id or match.schedule_version_id != payload.version_id:
        raise HTTPException(status_code=404, detail="Match not found")
    status = (match.runtime_status or "SCHEDULED").upper()
    if status in ("IN_PROGRESS", "PAUSED", "FINAL"):
        raise HTTPException(status_code=409, detail="That match is already on court or finished")
    if not match_fully_checked_in(session, match):
        raise HTTPException(status_code=409, detail="Both teams must be checked in before this match can be placed")

    assignment = session.exec(
        select(MatchAssignment).where(
            MatchAssignment.schedule_version_id == payload.version_id,
            MatchAssignment.match_id == match.id,
        )
    ).first()
    if assignment is None:
        raise HTTPException(status_code=400, detail="Match has no assignment to move")
    current_slot = session.get(ScheduleSlot, assignment.slot_id)
    if current_slot is None:
        raise HTTPException(status_code=400, detail="Assigned slot missing")

    day_slots = session.exec(
        select(ScheduleSlot).where(
            ScheduleSlot.schedule_version_id == payload.version_id,
            ScheduleSlot.day_date == current_slot.day_date,
        )
    ).all()
    court_number = court_number_for_named_court(payload.court_name, day_slots)
    if court_number is None:
        raise HTTPException(status_code=400, detail=f"{payload.court_name} has no slot on this day")

    court_slots = session.exec(
        select(ScheduleSlot)
        .where(
            ScheduleSlot.schedule_version_id == payload.version_id,
            ScheduleSlot.day_date == current_slot.day_date,
            ScheduleSlot.court_number == court_number,
        )
        .order_by(ScheduleSlot.start_time, ScheduleSlot.id)
    ).all()
    if not court_slots:
        raise HTTPException(status_code=400, detail=f"{payload.court_name} has no slot on this day")

    slot_ids = [slot.id for slot in court_slots if slot.id is not None]
    slot_assignments = session.exec(
        select(MatchAssignment).where(
            MatchAssignment.schedule_version_id == payload.version_id,
            MatchAssignment.slot_id.in_(slot_ids),  # type: ignore[arg-type]
        )
    ).all()
    assignment_by_slot = {row.slot_id: row for row in slot_assignments}
    live_slot_ids: set[int] = set()
    for row in slot_assignments:
        if row.match_id == match.id:
            continue
        occupant = session.get(Match, row.match_id)
        if occupant and (occupant.runtime_status or "").upper() in ("IN_PROGRESS", "PAUSED"):
            live_slot_ids.add(row.slot_id)
    court_is_live = bool(live_slot_ids)

    target_slot = next((slot for slot in court_slots if slot.id not in live_slot_ids and slot.id not in assignment_by_slot), None)
    if target_slot is None:
        target_slot = next((slot for slot in court_slots if slot.id not in live_slot_ids), None)
    if target_slot is None or target_slot.id is None:
        raise HTTPException(status_code=409, detail="That court has no open queue slot")

    target_assignment = assignment_by_slot.get(target_slot.id)
    if target_assignment is not None and target_assignment.match_id != match.id:
        old_slot_id = assignment.slot_id
        parked_match_id = target_assignment.match_id
        session.delete(target_assignment)
        session.flush()
        assignment.slot_id = target_slot.id
        assignment.assigned_by = "CHECKIN_PLACE"
        assignment.assigned_at = datetime.utcnow()
        session.add(assignment)
        session.flush()
        try:
            create_owned_assignment(
                session,
                tournament_id=tournament_id,
                schedule_version_id=payload.version_id,
                match_id=parked_match_id,
                slot_id=old_slot_id,
                assigned_by="CHECKIN_PLACE_SWAP",
                assigned_at=datetime.utcnow(),
                locked=False,
            )
        except AssignmentOwnershipError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    elif target_assignment is None:
        assignment.slot_id = target_slot.id
        assignment.assigned_by = "CHECKIN_PLACE"
        assignment.assigned_at = datetime.utcnow()
        session.add(assignment)

    match.court_queued = True
    session.add(match)
    session.commit()

    if not court_is_live:
        event = session.get(Event, match.event_id) if match.event_id else None
        if is_preassigned(event, current_slot.day_date):
            dispatch_court(
                session,
                tournament,
                version_id=payload.version_id,
                day_date=current_slot.day_date,
                court_number=court_number,
            )
        else:
            session.refresh(match)
            previous = (match.runtime_status or "SCHEDULED").upper()
            if previous == "SCHEDULED":
                match.runtime_status = "IN_PROGRESS"
                if match.started_at is None:
                    match.started_at = datetime.utcnow()
                match.completed_at = None
                session.add(match)
                session.commit()
                try:
                    automation = SmsAutomationEngine(session, tournament, payload.version_id)
                    automation.handle_match_status_change(
                        match=match,
                        previous_status=previous,
                        new_status="IN_PROGRESS",
                    )
                    automation.handle_checkin_court_assigned(match=match, slot_id=target_slot.id)
                except Exception:
                    logger.exception(
                        "SMS automation place-on-court failed tournament=%s match=%s",
                        tournament_id,
                        match.id,
                    )

    return desk_snapshot(tournament_id=tournament_id, version_id=payload.version_id, session=session)


@router.get(
    "/desk/tournaments/{tournament_id}/temporary-player-lookups",
    response_model=TemporaryPlayerLookupListResponse,
)
def get_temporary_player_lookups(
    tournament_id: int,
    session: Session = Depends(get_session),
):
    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")

    from app.services.towel_roster import displayed_towel_color, reconcile_towel_roster

    roster = reconcile_towel_roster(session, tournament_id)
    session.commit()
    rows = sorted(
        roster.active_rows,
        key=lambda row: ((row.source_name or "").lower(), row.id or 0),
    )
    matched_names = _compute_lookup_matched_names(session, tournament_id)
    items = _serialize_lookup_items(rows, matched_names)
    for item in items:
        item.towel_color = displayed_towel_color(item.towel_color)
    return TemporaryPlayerLookupListResponse(
        tournament_id=tournament_id,
        items=items,
    )


@router.get("/desk/tournaments/{tournament_id}/towel-inventory")
def get_towel_inventory(
    tournament_id: int,
    version_id: Optional[int] = None,
    session: Session = Depends(get_session),
):
    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")
    from app.services.towel_inventory import load_towel_inventory
    from app.services.towel_roster import reconcile_towel_roster

    try:
        reconcile_towel_roster(session, tournament_id)
        session.commit()
    except Exception:
        import logging

        logging.getLogger(__name__).exception("Towel reconcile failed for tournament %s", tournament_id)
        session.rollback()
    inventory = load_towel_inventory(session, tournament_id, version_id=version_id)
    return {"tournament_id": tournament_id, **inventory}


def _towel_exception_response(tournament_id: int, inventory: dict) -> dict:
    return {"tournament_id": tournament_id, **inventory}


@router.post("/desk/tournaments/{tournament_id}/towel-exceptions/retry")
def retry_towel_exceptions(
    tournament_id: int,
    payload: TowelExceptionRetryRequest,
    version_id: Optional[int] = None,
    session: Session = Depends(get_session),
):
    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")
    from app.services.towel_inventory import retry_rwos_towel_matches

    inventory = retry_rwos_towel_matches(session, tournament_id, version_id=version_id)
    if payload.identity:
        players = inventory.get("players") or []
        if not any(isinstance(row, dict) and row.get("identity") == payload.identity for row in players):
            raise HTTPException(status_code=404, detail="That player is not on the Teams list.")
    return _towel_exception_response(tournament_id, inventory)


@router.post("/desk/tournaments/{tournament_id}/towel-exceptions/assign")
def assign_towel_exception(
    tournament_id: int,
    payload: TowelExceptionAssignRequest,
    version_id: Optional[int] = None,
    session: Session = Depends(get_session),
):
    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")
    from app.services.towel_inventory import assign_manual_towel_color

    try:
        inventory = assign_manual_towel_color(
            session,
            tournament_id,
            payload.identity,
            payload.towel_color,
            version_id=version_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _towel_exception_response(tournament_id, inventory)


@router.post("/desk/tournaments/{tournament_id}/towel-exceptions/match")
def match_towel_exception(
    tournament_id: int,
    payload: TowelExceptionMatchRequest,
    version_id: Optional[int] = None,
    session: Session = Depends(get_session),
):
    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")
    from app.services.towel_inventory import match_player_to_rwos

    try:
        inventory = match_player_to_rwos(
            session,
            tournament_id,
            payload.identity,
            payload.rw_id,
            version_id=version_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _towel_exception_response(tournament_id, inventory)


@router.post(
    "/desk/tournaments/{tournament_id}/temporary-player-lookups/import",
    response_model=TemporaryPlayerLookupImportResponse,
)
def import_temporary_player_lookups(
    tournament_id: int,
    payload: TemporaryPlayerLookupImportRequest,
    session: Session = Depends(get_session),
):
    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")

    from app.services.towel_inventory import roster_player_for_exact_name

    parsed_rows = _parse_temporary_player_lookup_rows(payload.raw_text)
    accepted_rows = []
    rejected_names: List[str] = []
    for row in parsed_rows:
        if roster_player_for_exact_name(session, tournament_id, row.get("source_name") or "") is None:
            rejected_names.append(row.get("source_name") or "")
            continue
        accepted_rows.append(row)
    resolved_rows = _resolve_lookup_player_ids(session, tournament_id, accepted_rows)

    existing_rows = session.exec(
        select(TemporaryPlayerLookup).where(TemporaryPlayerLookup.tournament_id == tournament_id)
    ).all()
    existing_by_name = {}
    for existing in existing_rows:
        from app.services.towel_roster import exact_person_name

        key = exact_person_name(existing.source_name)
        if key and key not in existing_by_name:
            existing_by_name[key] = existing

    created_rows: List[TemporaryPlayerLookup] = []
    matched_count = 0
    response_items: List[TemporaryPlayerLookupItem] = []
    for row in resolved_rows:
        from app.services.towel_roster import exact_person_name

        existing = existing_by_name.get(exact_person_name(row.get("source_name")))
        if existing is not None:
            existing.player_id = row.get("player_id")
            existing.source_name = row["source_name"] or existing.source_name
            existing.normalized_name = row["normalized_name"] or existing.normalized_name
            existing.towel_color = row["towel_color"] or ""
            existing.manual_towel_color = row["towel_color"] or None
            existing.report_url = row.get("report_url")
            existing.updated_at = datetime.now(timezone.utc)
            session.add(existing)
            created_rows.append(existing)
            matched_count += 1
            continue
        lookup_row = TemporaryPlayerLookup(
            tournament_id=tournament_id,
            player_id=row.get("player_id"),
            source_name=row["source_name"] or "",
            normalized_name=row["normalized_name"] or "",
            source_phone=row.get("source_phone"),
            normalized_phone=row.get("normalized_phone"),
            source_email=row.get("source_email"),
            normalized_email=row.get("normalized_email"),
            towel_color=row["towel_color"] or "",
            manual_towel_color=row["towel_color"] or None,
            report_url=row.get("report_url"),
            source="manual",
        )
        matched = bool(row.get("matched_by_name"))
        if matched:
            matched_count += 1
        session.add(lookup_row)
        created_rows.append(lookup_row)

    session.commit()
    for row in created_rows:
        session.refresh(row)
    for row, resolved in zip(created_rows, resolved_rows):
        response_items.append(
            TemporaryPlayerLookupItem(
                id=row.id or 0,
                player_id=row.player_id,
                matched=bool(resolved.get("matched_by_name")),
                source_name=row.source_name,
                source_phone=row.source_phone,
                source_email=row.source_email,
                towel_color=row.towel_color,
                report_url=row.report_url,
            )
        )

    return TemporaryPlayerLookupImportResponse(
        tournament_id=tournament_id,
        imported_count=len(created_rows),
        matched_count=matched_count,
        rejected_names=rejected_names,
        items=response_items,
    )


@router.post(
    "/desk/tournaments/{tournament_id}/temporary-player-lookups",
    response_model=TemporaryPlayerLookupItem,
)
def create_temporary_player_lookup(
    tournament_id: int,
    payload: TemporaryPlayerLookupUpsertRequest,
    session: Session = Depends(get_session),
):
    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")

    from app.services.towel_inventory import roster_player_for_exact_name

    if roster_player_for_exact_name(session, tournament_id, payload.source_name) is None:
        raise HTTPException(
            status_code=400,
            detail="That name is not an exact match for a player on the Teams list.",
        )
    from app.services.towel_roster import exact_person_name

    resolved = _resolve_single_lookup_row(session, tournament_id, payload)
    existing_rows = session.exec(
        select(TemporaryPlayerLookup).where(TemporaryPlayerLookup.tournament_id == tournament_id)
    ).all()
    lookup_row = next(
        (
            row
            for row in existing_rows
            if exact_person_name(row.source_name) == exact_person_name(payload.source_name)
        ),
        None,
    )
    if lookup_row is not None:
        lookup_row.player_id = resolved.get("player_id")
        lookup_row.source_name = resolved["source_name"] or lookup_row.source_name
        lookup_row.normalized_name = resolved["normalized_name"] or lookup_row.normalized_name
        lookup_row.towel_color = resolved["towel_color"] or ""
        lookup_row.manual_towel_color = resolved["towel_color"] or None
        lookup_row.report_url = resolved.get("report_url")
        lookup_row.updated_at = datetime.now(timezone.utc)
        session.add(lookup_row)
        session.commit()
        session.refresh(lookup_row)
        matched_names = _compute_lookup_matched_names(session, tournament_id)
        return _serialize_lookup_items([lookup_row], matched_names)[0]
    lookup_row = TemporaryPlayerLookup(
        tournament_id=tournament_id,
        player_id=resolved.get("player_id"),
        source_name=resolved["source_name"] or "",
        normalized_name=resolved["normalized_name"] or "",
        source_phone=resolved.get("source_phone"),
        normalized_phone=resolved.get("normalized_phone"),
        source_email=resolved.get("source_email"),
        normalized_email=resolved.get("normalized_email"),
        towel_color=resolved["towel_color"] or "",
        manual_towel_color=resolved["towel_color"] or None,
        report_url=resolved.get("report_url"),
        source="manual",
    )
    session.add(lookup_row)
    session.commit()
    session.refresh(lookup_row)

    matched_names = _compute_lookup_matched_names(session, tournament_id)
    return _serialize_lookup_items([lookup_row], matched_names)[0]


@router.patch(
    "/desk/tournaments/{tournament_id}/temporary-player-lookups/{lookup_id}",
    response_model=TemporaryPlayerLookupItem,
)
def update_temporary_player_lookup(
    tournament_id: int,
    lookup_id: int,
    payload: TemporaryPlayerLookupUpsertRequest,
    session: Session = Depends(get_session),
):
    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")

    lookup_row = session.get(TemporaryPlayerLookup, lookup_id)
    if not lookup_row or lookup_row.tournament_id != tournament_id:
        raise HTTPException(status_code=404, detail="Towel lookup row not found")

    resolved = _resolve_single_lookup_row(session, tournament_id, payload)
    lookup_row.player_id = resolved.get("player_id")
    lookup_row.source_name = resolved["source_name"] or ""
    lookup_row.normalized_name = resolved["normalized_name"] or ""
    lookup_row.source_phone = resolved.get("source_phone")
    lookup_row.normalized_phone = resolved.get("normalized_phone")
    lookup_row.source_email = resolved.get("source_email")
    lookup_row.normalized_email = resolved.get("normalized_email")
    lookup_row.towel_color = resolved["towel_color"] or ""
    lookup_row.manual_towel_color = resolved["towel_color"] or None
    lookup_row.report_url = resolved.get("report_url")
    lookup_row.updated_at = datetime.now(timezone.utc)
    session.add(lookup_row)
    session.commit()
    session.refresh(lookup_row)

    matched_names = _compute_lookup_matched_names(session, tournament_id)
    return _serialize_lookup_items([lookup_row], matched_names)[0]


@router.delete("/desk/tournaments/{tournament_id}/temporary-player-lookups/{lookup_id}")
def delete_temporary_player_lookup(
    tournament_id: int,
    lookup_id: int,
    session: Session = Depends(get_session),
):
    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")

    lookup_row = session.get(TemporaryPlayerLookup, lookup_id)
    if not lookup_row or lookup_row.tournament_id != tournament_id:
        raise HTTPException(status_code=404, detail="Towel lookup row not found")

    session.delete(lookup_row)
    session.commit()
    return {"ok": True}


@router.delete(
    "/desk/tournaments/{tournament_id}/temporary-player-lookups",
    response_model=TemporaryPlayerLookupClearResponse,
)
def clear_temporary_player_lookups(
    tournament_id: int,
    session: Session = Depends(get_session),
):
    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")

    rows = session.exec(select(TemporaryPlayerLookup).where(TemporaryPlayerLookup.tournament_id == tournament_id)).all()
    deleted_count = len(rows)
    for row in rows:
        session.delete(row)
    session.commit()
    return TemporaryPlayerLookupClearResponse(
        tournament_id=tournament_id,
        deleted_count=deleted_count,
    )


@router.post(
    "/desk/tournaments/{tournament_id}/checkin/assign",
    response_model=DeskSnapshotResponse,
)
def assign_ready_match_to_slot(
    tournament_id: int,
    payload: AssignReadyMatchRequest,
    session: Session = Depends(get_session),
):
    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")
    version = session.get(ScheduleVersion, payload.version_id)
    if not version or version.tournament_id != tournament_id:
        raise HTTPException(status_code=404, detail="Schedule version not found")
    if version.status != "draft":
        raise HTTPException(status_code=400, detail="Assignments are only allowed on DRAFT versions")
    if _normalize_management_mode(getattr(tournament, "desk_management_mode", None)) != MODE_CHECKIN_MANAGEMENT:
        raise HTTPException(status_code=400, detail="Assignment endpoint requires checkin_management mode")

    match = session.get(Match, payload.match_id)
    if not match or match.tournament_id != tournament_id or match.schedule_version_id != payload.version_id:
        raise HTTPException(status_code=404, detail="Match not found")
    target_slot = session.get(ScheduleSlot, payload.slot_id)
    if not target_slot or target_slot.schedule_version_id != payload.version_id:
        raise HTTPException(status_code=404, detail="Target slot not found")
    match_event = session.get(Event, match.event_id)
    if is_preassigned(match_event, target_slot.day_date):
        raise HTTPException(
            status_code=400,
            detail="Preassigned matches keep their scheduled court and are not assigned from the check-in queue.",
        )
    reserved_reason = preassigned_court_block_reason(
        target_slot,
        preassigned_reservations(session, payload.version_id),
        ignore_match_id=payload.match_id,
    )
    if reserved_reason:
        raise HTTPException(status_code=409, detail=reserved_reason)

    items, _courts = _build_match_items(session, tournament, version, management_mode=MODE_CHECKIN_MANAGEMENT)
    (
        _checkin_matches,
        ready_queue,
        _available_courts,
        available_slots,
        _slot_options,
        _slot_rows,
        _checkin_board_courts,
        active_checkin_slot_key,
        _checkin_court_warnings,
        _ready_assigned_queue,
        _arrival_matches,
    ) = _build_checkin_snapshot(session, tournament, version, items)
    ready_ids = {r.match_id for r in ready_queue}
    if checkin_reset_blocks_start(session, match):
        raise HTTPException(
            status_code=409,
            detail="Both teams must check in again before this match can be assigned.",
        )
    if payload.match_id not in ready_ids:
        raise HTTPException(status_code=400, detail="Match is not ready to play")

    selected_assignment = session.exec(
        select(MatchAssignment).where(
            MatchAssignment.schedule_version_id == payload.version_id,
            MatchAssignment.match_id == payload.match_id,
        )
    ).first()
    if not selected_assignment:
        raise HTTPException(status_code=400, detail="Ready match has no assignment to move")

    version_slots = session.exec(
        select(ScheduleSlot).where(ScheduleSlot.schedule_version_id == payload.version_id)
    ).all()
    match_slot = session.get(ScheduleSlot, selected_assignment.slot_id)
    if match_slot is not None and is_preassigned(match_event, match_slot.day_date):
        raise HTTPException(
            status_code=400,
            detail="Preassigned matches keep their scheduled court and are not assigned from the check-in queue.",
        )
    slot_ids = {s.slot_id for s in available_slots}
    effective_slot_id = payload.slot_id
    target_court_name = court_display_for_slot(target_slot)
    same_time_slot = (
        find_court_slot(
            version_slots,
            target_court_name,
            match_slot.day_date,
            match_slot.start_time,
        )
        if match_slot is not None
        else None
    )
    requested_is_match_time = (
        match_slot is not None and slot_key_for_slot(target_slot) == slot_key_for_slot(match_slot)
    )
    keep_requested = requested_is_match_time or (
        payload.slot_id in slot_ids and same_time_slot is None
    )
    if not keep_requested:
        # Prefer the court's cell at the match's own time. Only remap onto a
        # later Open Court (12:30 leftover courts) when this court has no
        # same-time Grid cell.
        if same_time_slot is not None and same_time_slot.id in slot_ids:
            effective_slot_id = same_time_slot.id
            target_slot = same_time_slot
        else:
            matching_available = next((s for s in available_slots if s.court_name == target_court_name), None)
            if matching_available is None:
                time_label = (
                    format_slot_key_time_label(active_checkin_slot_key)
                    if active_checkin_slot_key
                    else format_slot_time_label(target_slot.start_time)
                )
                raise HTTPException(
                    status_code=400,
                    detail=f"{target_court_name} is not available for the {time_label} schedule slot.",
                )
            rewritten_slot = session.get(ScheduleSlot, matching_available.slot_id)
            if rewritten_slot is None:
                raise HTTPException(status_code=404, detail="Target slot not found")
            effective_slot_id = matching_available.slot_id
            target_slot = rewritten_slot
    allowed_slot_keys = {active_checkin_slot_key} if active_checkin_slot_key else set()
    for available in available_slots:
        available_slot = session.get(ScheduleSlot, available.slot_id)
        if available_slot is not None:
            allowed_slot_keys.add(slot_key_for_slot(available_slot))
    try:
        validate_checkin_court_assignment(
            slots=version_slots,
            target_slot=target_slot,
            match_slot=match_slot,
            active_slot_key=active_checkin_slot_key,
            allowed_slot_keys=allowed_slot_keys,
        )
    except CourtSlotUnavailableError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    overlap_reason = preassigned_court_block_reason(
        target_slot,
        preassigned_reservations(session, payload.version_id),
        ignore_match_id=payload.match_id,
    )
    if overlap_reason:
        raise HTTPException(status_code=409, detail=overlap_reason)

    target_assignment = session.exec(
        select(MatchAssignment).where(
            MatchAssignment.schedule_version_id == payload.version_id,
            MatchAssignment.slot_id == effective_slot_id,
        )
    ).first()

    assigned_slot_id = effective_slot_id
    if target_assignment and target_assignment.match_id != payload.match_id:
        # Refuse to displace a match that is actively in progress or paused.
        occupant_match = session.get(Match, target_assignment.match_id)
        if occupant_match and (occupant_match.runtime_status or "").upper() in ("IN_PROGRESS", "PAUSED"):
            raise HTTPException(
                status_code=409,
                detail="That court already has an active match in progress; cannot assign here.",
            )
        occupant_slot = session.get(ScheduleSlot, target_assignment.slot_id)
        occupant_event = session.get(Event, occupant_match.event_id) if occupant_match else None
        occupant_still_reserved = (
            occupant_match is not None
            and occupant_slot is not None
            and (occupant_match.runtime_status or "").upper() != "FINAL"
            and is_preassigned(occupant_event, occupant_slot.day_date)
        )
        if occupant_still_reserved:
            raise HTTPException(
                status_code=409,
                detail="That court is reserved for a preassigned match.",
            )
        # In check-in mode, chosen courts may still carry preplanned assignments.
        # Park the occupant into any currently unoccupied slot so this court can
        # be used immediately by the ready match.
        park_slot_id: Optional[int] = None
        selected_old_slot_id = selected_assignment.slot_id
        if selected_old_slot_id and selected_old_slot_id != effective_slot_id:
            park_slot_id = selected_old_slot_id
        else:
            all_assignments = session.exec(
                select(MatchAssignment).where(
                    MatchAssignment.schedule_version_id == payload.version_id,
                )
            ).all()
            occupied_slot_ids = {a.slot_id for a in all_assignments}
            free_slot = session.exec(
                select(ScheduleSlot)
                .where(
                    ScheduleSlot.schedule_version_id == payload.version_id,
                    ~ScheduleSlot.id.in_(list(occupied_slot_ids)),  # type: ignore[arg-type]
                )
                .order_by(ScheduleSlot.day_date, ScheduleSlot.start_time, ScheduleSlot.court_number, ScheduleSlot.id)
            ).first()
            if free_slot:
                park_slot_id = free_slot.id
        if not park_slot_id:
            raise HTTPException(
                status_code=400,
                detail="No free slot available to park preassigned match on selected court",
            )
        parked_match_id = target_assignment.match_id
        session.delete(target_assignment)
        session.flush()

        try:
            validate_assignment_ownership(
                session,
                tournament_id=tournament_id,
                schedule_version_id=payload.version_id,
                match_id=selected_assignment.match_id,
                slot_id=assigned_slot_id,
            )
        except AssignmentOwnershipError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        selected_assignment.slot_id = assigned_slot_id
        selected_assignment.assigned_by = "CHECKIN_DESK"
        selected_assignment.assigned_at = datetime.utcnow()
        selected_assignment.locked = True
        session.add(selected_assignment)
        session.flush()

        try:
            create_owned_assignment(
                session,
                tournament_id=tournament_id,
                schedule_version_id=payload.version_id,
                match_id=parked_match_id,
                slot_id=park_slot_id,
                assigned_by="CHECKIN_PARK",
                assigned_at=datetime.utcnow(),
                locked=False,
            )
        except AssignmentOwnershipError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        session.flush()

    else:
        try:
            validate_assignment_ownership(
                session,
                tournament_id=tournament_id,
                schedule_version_id=payload.version_id,
                match_id=selected_assignment.match_id,
                slot_id=assigned_slot_id,
            )
        except AssignmentOwnershipError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        selected_assignment.slot_id = assigned_slot_id
        selected_assignment.assigned_by = "CHECKIN_DESK"
        selected_assignment.assigned_at = datetime.utcnow()
        selected_assignment.locked = True
        session.add(selected_assignment)
    # Assigning from Ready To Play means the match is starting immediately on court.
    match.runtime_status = "IN_PROGRESS"
    if not match.started_at:
        match.started_at = datetime.utcnow()
    match.completed_at = None
    session.add(match)
    session.commit()
    _bump_desk_snapshot()

    try:
        automation = SmsAutomationEngine(session, tournament, payload.version_id)
        automation.handle_match_status_change(
            match=match,
            previous_status="SCHEDULED",
            new_status="IN_PROGRESS",
        )
        automation.handle_checkin_court_assigned(
            match=match,
            slot_id=assigned_slot_id,
        )
    except Exception:
        logger.exception(
            "SMS automation check-in assign trigger failed for tournament=%s match=%s",
            tournament_id,
            payload.match_id,
        )

    return desk_snapshot(
        tournament_id=tournament_id,
        version_id=payload.version_id,
        session=session,
    )


# ── C2.2 Working Draft ─────────────────────────────────────────────────

DESK_DRAFT_TAG = "Desk Draft"


@router.post(
    "/desk/tournaments/{tournament_id}/working-draft",
    response_model=WorkingDraftResponse,
)
def create_working_draft(
    tournament_id: int,
    session: Session = Depends(get_session),
):
    """Create or return existing desk working draft. Idempotent."""
    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")

    existing = session.exec(
        select(ScheduleVersion).where(
            ScheduleVersion.tournament_id == tournament_id,
            ScheduleVersion.status == "draft",
            ScheduleVersion.notes == DESK_DRAFT_TAG,
        )
    ).first()
    if existing:
        return WorkingDraftResponse(
            version_id=existing.id,
            version_number=existing.version_number,
            status=existing.status,
            notes=existing.notes,
            created=False,
        )

    # Find source version to clone from
    source_version_id = None
    if tournament.public_schedule_version_id:
        pub = session.get(ScheduleVersion, tournament.public_schedule_version_id)
        if pub:
            source_version_id = pub.id
    if not source_version_id:
        latest_final = session.exec(
            select(ScheduleVersion)
            .where(
                ScheduleVersion.tournament_id == tournament_id,
                ScheduleVersion.status == "final",
            )
            .order_by(ScheduleVersion.version_number.desc())
        ).first()
        if latest_final:
            source_version_id = latest_final.id

    if not source_version_id:
        raise HTTPException(
            status_code=404,
            detail="No FINAL schedule version to clone from",
        )

    # Clone using the shared function from schedule.py
    from app.routes.schedule import _clone_final_to_draft

    new_version = _clone_final_to_draft(tournament_id, source_version_id, session)
    new_version.notes = DESK_DRAFT_TAG
    session.add(new_version)

    # Auto-live: point public to the desk draft so players see results immediately
    tournament.public_schedule_version_id = new_version.id
    session.add(tournament)

    session.commit()
    session.refresh(new_version)

    return WorkingDraftResponse(
        version_id=new_version.id,
        version_number=new_version.version_number,
        status=new_version.status,
        notes=new_version.notes,
        created=True,
    )


# ── C2.3 Finalize Match ────────────────────────────────────────────────


@router.patch(
    "/desk/tournaments/{tournament_id}/matches/{match_id}/finalize",
    response_model=FinalizeResponse,
)
def finalize_match(
    tournament_id: int,
    match_id: int,
    payload: FinalizeRequest,
    session: Session = Depends(get_session),
):
    """Enter score and finalize a match. Auto-advances winner/loser downstream."""
    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")

    version = session.get(ScheduleVersion, payload.version_id)
    if not version or version.tournament_id != tournament_id:
        raise HTTPException(status_code=404, detail="Schedule version not found")
    if version.status != "draft":
        raise HTTPException(
            status_code=400,
            detail="Cannot modify matches in a FINAL version. Use a Desk Draft.",
        )

    match = session.get(Match, match_id)
    if not match or match.tournament_id != tournament_id:
        raise HTTPException(status_code=404, detail="Match not found")
    if match.schedule_version_id != payload.version_id:
        raise HTTPException(status_code=400, detail="Match does not belong to this version")

    # Idempotency: if already FINAL with same data, return current state
    if match.runtime_status == "FINAL":
        same_winner = match.winner_team_id == payload.winner_team_id
        same_score = True
        if payload.score is not None:
            existing_score = _format_score(match.score_json)
            same_score = existing_score == payload.score
        if same_winner and same_score:
            desk_item = _match_to_desk_item(match, session, tournament)
            return FinalizeResponse(
                match=desk_item,
                downstream_updates=[],
                warnings=[],
            )
        raise HTTPException(
            status_code=409,
            detail="Match already FINAL with different score/winner",
        )

    # Validate winner is one of the teams
    if payload.winner_team_id not in (match.team_a_id, match.team_b_id):
        raise HTTPException(
            status_code=400,
            detail=f"winner_team_id must be team_a ({match.team_a_id}) or team_b ({match.team_b_id})",
        )
    if payload.score is not None and not payload.is_default and not payload.is_retired:
        from app.services.score_parser import score_supports_winner

        _validate_score_text_for_match(payload.score, match)
        if not score_supports_winner(payload.score, team_a_wins=payload.winner_team_id == match.team_a_id):
            raise HTTPException(status_code=400, detail="Selected winner does not match the entered score.")

    # Apply finalization
    match.runtime_status = "FINAL"
    match.winner_team_id = payload.winner_team_id
    match.completed_at = datetime.utcnow()
    if payload.is_default:
        from app.services.score_parser import default_score_for_match_type

        actual_score = default_score_for_match_type(match.match_type, match.match_code)
        match.score_json = {"display": "DEFAULT", "actual": actual_score, "entry": "winner"}
    elif payload.is_retired:
        actual_score = payload.score or "0-0"
        match.score_json = {"display": f"{actual_score} (RET)", "actual": actual_score, "entry": "winner"}
    elif payload.score is not None:
        match.score_json = {"display": payload.score, "actual": payload.score, "entry": "winner"}
    session.add(match)
    session.commit()
    session.refresh(match)

    # Auto-advance
    adv_result = apply_advancement_with_details(session, match.id)
    from app.services.wf_24_brackets import maybe_place_wf24_brackets
    from app.services.wf_28_brackets import maybe_place_wf28_brackets

    maybe_place_wf24_brackets(session, match)
    maybe_place_wf28_brackets(session, match)

    management_mode = _normalize_management_mode(getattr(tournament, "desk_management_mode", None))

    # Designated courts do not start the next match. Dynamic court assignment
    # keeps its existing same-court auto-start.
    auto_started_match_id = None
    dispatch_errors: List[str] = []
    finalized_assignment = session.exec(
        select(MatchAssignment).where(
            MatchAssignment.schedule_version_id == payload.version_id,
            MatchAssignment.match_id == match.id,
        )
    ).first()
    finalized_slot = session.get(ScheduleSlot, finalized_assignment.slot_id) if finalized_assignment else None
    finalized_event = session.get(Event, match.event_id) if match.event_id else None
    preassigned_day = bool(finalized_slot is not None and is_preassigned(finalized_event, finalized_slot.day_date))

    raw_updates = adv_result.get("downstream_updates", [])

    if preassigned_day and finalized_slot is not None:
        try:
            from app.services.dashboard_progression import progress_version_day

            started_ids = progress_version_day(session, tournament, version, finalized_slot.day_date)
            session.commit()
            if auto_started_match_id is None and started_ids:
                auto_started_match_id = started_ids[0]
        except Exception:
            logger.exception(
                "dashboard progression after finalize failed tournament=%s match=%s",
                tournament_id,
                match_id,
            )
            dispatch_errors.append("Court progression did not finish after the score was saved.")
    elif management_mode != MODE_CHECKIN_MANAGEMENT and finalized_assignment and finalized_slot:
        court_num = finalized_slot.court_number
        court_slots = session.exec(
            select(ScheduleSlot)
            .where(
                ScheduleSlot.schedule_version_id == payload.version_id,
                ScheduleSlot.court_number == court_num,
                ScheduleSlot.day_date == finalized_slot.day_date,
            )
            .order_by(ScheduleSlot.day_date, ScheduleSlot.start_time)
        ).all()
        court_slot_ids = [s.id for s in court_slots]
        if court_slot_ids:
            court_assignments = session.exec(
                select(MatchAssignment).where(
                    MatchAssignment.schedule_version_id == payload.version_id,
                    MatchAssignment.slot_id.in_(court_slot_ids),
                )
            ).all()
            slot_order = {sid: i for i, sid in enumerate(court_slot_ids)}
            court_assignments.sort(key=lambda a: slot_order.get(a.slot_id, 0))

            finalized_order = slot_order.get(finalized_assignment.slot_id, -1)
            for ca in court_assignments:
                if slot_order.get(ca.slot_id, -1) <= finalized_order:
                    continue
                next_slot = session.get(ScheduleSlot, ca.slot_id)
                if not next_slot:
                    continue
                next_match = session.get(Match, ca.match_id)
                if (
                    next_match
                    and (next_match.runtime_status or "SCHEDULED").upper() == "SCHEDULED"
                    and next_match.team_a_id is not None
                    and next_match.team_b_id is not None
                ):
                    next_match.runtime_status = "IN_PROGRESS"
                    next_match.started_at = datetime.utcnow()
                    session.add(next_match)
                    session.commit()
                    auto_started_match_id = next_match.id
                    break

    if (
        auto_started_match_id is None
        and management_mode == MODE_CHECKIN_MANAGEMENT
        and finalized_slot is not None
    ):
        queued_slots = session.exec(
            select(ScheduleSlot)
            .where(
                ScheduleSlot.schedule_version_id == payload.version_id,
                ScheduleSlot.court_number == finalized_slot.court_number,
                ScheduleSlot.day_date == finalized_slot.day_date,
            )
            .order_by(ScheduleSlot.start_time, ScheduleSlot.id)
        ).all()
        queued_slot_ids = [slot.id for slot in queued_slots if slot.id is not None]
        queued_assignments = (
            session.exec(
                select(MatchAssignment).where(
                    MatchAssignment.schedule_version_id == payload.version_id,
                    MatchAssignment.slot_id.in_(queued_slot_ids),  # type: ignore[arg-type]
                )
            ).all()
            if queued_slot_ids
            else []
        )
        slot_order = {slot_id: index for index, slot_id in enumerate(queued_slot_ids)}
        queued_assignments.sort(key=lambda row: slot_order.get(row.slot_id, 0))
        for queued_assignment in queued_assignments:
            queued_match = session.get(Match, queued_assignment.match_id)
            if queued_match is None or queued_match.id == match.id:
                continue
            if (queued_match.runtime_status or "SCHEDULED").upper() != "SCHEDULED":
                continue
            if not bool(getattr(queued_match, "court_queued", False)):
                continue
            if queued_match.team_a_id is None or queued_match.team_b_id is None:
                continue
            if not match_fully_checked_in(session, queued_match):
                continue
            queued_event = session.get(Event, queued_match.event_id) if queued_match.event_id else None
            if is_preassigned(queued_event, finalized_slot.day_date):
                continue
            queued_match.runtime_status = "IN_PROGRESS"
            queued_match.started_at = datetime.utcnow()
            session.add(queued_match)
            session.commit()
            auto_started_match_id = queued_match.id
            break

    desk_item = _match_to_desk_item(match, session, tournament)

    # Enrich downstream updates with schedule info and opponent names

    # Collect all IDs needed for bulk lookups
    down_match_ids = [u["match_id"] for u in raw_updates]
    all_team_ids_needed = set(u["team_id"] for u in raw_updates)

    # Load downstream match objects to get opponent info
    down_matches = session.exec(select(Match).where(Match.id.in_(down_match_ids))).all() if down_match_ids else []
    down_match_map = {m.id: m for m in down_matches}

    for dm in down_matches:
        if dm.team_a_id:
            all_team_ids_needed.add(dm.team_a_id)
        if dm.team_b_id:
            all_team_ids_needed.add(dm.team_b_id)

    adv_teams = (
        session.exec(select(Team).where(Team.id.in_(list(all_team_ids_needed)))).all() if all_team_ids_needed else []
    )
    adv_team_map = {t.id: t for t in adv_teams}

    # Load assignments and slots for downstream matches
    down_assignments = (
        session.exec(
            select(MatchAssignment).where(
                MatchAssignment.schedule_version_id == payload.version_id,
                MatchAssignment.match_id.in_(down_match_ids),
            )
        ).all()
        if down_match_ids
        else []
    )
    down_assign_map = {a.match_id: a for a in down_assignments}

    down_slot_ids = [a.slot_id for a in down_assignments]
    down_slots = (
        session.exec(select(ScheduleSlot).where(ScheduleSlot.id.in_(down_slot_ids))).all() if down_slot_ids else []
    )
    down_slot_map = {s.id: s for s in down_slots}

    downstream = []
    for u in raw_updates:
        t = adv_team_map.get(u["team_id"])
        team_name = (t.display_name or t.name) if t else f"Team {u['team_id']}"

        # Schedule info from slot
        next_day = None
        next_time = None
        next_court = None
        a = down_assign_map.get(u["match_id"])
        if a:
            slot = down_slot_map.get(a.slot_id)
            if slot:
                weekday = slot.day_date.strftime("%A")
                month_day = slot.day_date.strftime("%B %d").replace(" 0", " ")
                next_day = f"{weekday}, {month_day}"
                st = slot.start_time
                if isinstance(st, str):
                    parts = st.split(":")
                    h, mn = int(parts[0]), int(parts[1]) if len(parts) > 1 else 0
                    ampm = "AM" if h < 12 else "PM"
                    h12 = h % 12 or 12
                    next_time = f"{h12}:{mn:02d} {ampm}"
                elif st:
                    next_time = st.strftime("%I:%M %p").lstrip("0")
                cl = slot.court_label or str(slot.court_number)
                next_court = f"Court {cl}" if not cl.lower().startswith("court") else cl

        # Opponent: the other team in the downstream match
        opponent = None
        dm = down_match_map.get(u["match_id"])
        if dm:
            opp_id = dm.team_b_id if u["slot_filled"] == "A" else dm.team_a_id
            if opp_id and opp_id != u["team_id"]:
                opp = adv_team_map.get(opp_id)
                opponent = (opp.display_name or opp.name) if opp else None

        downstream.append(
            DownstreamUpdate(
                match_id=u["match_id"],
                slot_filled=u["slot_filled"],
                team_id=u["team_id"],
                team_name=team_name,
                role=u.get("role", "WINNER"),
                next_day=next_day,
                next_time=next_time,
                next_court=next_court,
                opponent=opponent,
            )
        )
    warns = [
        AdvancementWarning(
            match_id=w["match_id"],
            reason=w["reason"],
            detail=w.get("detail"),
        )
        for w in adv_result.get("warnings", [])
    ]

    auto_started_item = None
    started_match = None
    if auto_started_match_id:
        started_match = session.get(Match, auto_started_match_id)
        if started_match:
            auto_started_item = _match_to_desk_item(started_match, session, tournament)

    sms_preview = None
    try:
        automation = SmsAutomationEngine(session, tournament, payload.version_id)
        if payload.send_automation_texts:
            automation.send_match_finalized_texts(match)
        elif preassigned_day or payload.include_sms_preview:
            preview_data = automation.preview_match_finalized_texts(match, for_confirmation=True)
            sms_preview = FinalizeSmsPreviewResponse(
                message_type=str(preview_data.get("message_type") or "post_match_next"),
                total_messages=int(preview_data.get("total_messages") or 0),
                teams_with_next_match=int(preview_data.get("teams_with_next_match") or 0),
                teams_without_phone=int(preview_data.get("teams_without_phone") or 0),
                blocked_test_mode=int(preview_data.get("blocked_test_mode") or 0),
                blocked_consent=int(preview_data.get("blocked_consent") or 0),
                deduped=int(preview_data.get("deduped") or 0),
                redirected=int(preview_data.get("redirected") or 0),
                disabled_reason=(
                    str(preview_data.get("disabled_reason"))
                    if preview_data.get("disabled_reason") is not None
                    else None
                ),
                test_only=False,
                recipients=[
                    FinalizeSmsPreviewRecipient(
                        team_id=row.get("team_id"),
                        team_name=row.get("team_name"),
                        player_id=row.get("player_id"),
                        player_name=row.get("player_name"),
                        phone=str(row.get("phone") or ""),
                        message=str(row.get("message") or ""),
                    )
                    for row in list(preview_data.get("recipients") or [])
                ],
            )
        # PREASSIGNED starts already emitted status SMS via start_match_canonical.
        if started_match and not preassigned_day:
            automation.handle_match_status_change(
                started_match,
                previous_status="SCHEDULED",
                new_status=(started_match.runtime_status or "SCHEDULED"),
            )
    except Exception:
        logger.exception(
            "SMS automation finalize trigger failed for tournament=%s match=%s",
            tournament_id,
            match_id,
        )

    return FinalizeResponse(
        match=desk_item,
        downstream_updates=downstream,
        warnings=warns,
        auto_started=auto_started_item,
        sms_preview=sms_preview,
        dispatch_errors=dispatch_errors,
    )


class NextPreviewRequest(BaseModel):
    version_id: int
    winner_team_id: int


class NextPreviewPlayer(BaseModel):
    player_id: Optional[int] = None
    name: str
    phone: str = ""
    eligible: bool = False
    ineligible_reason: Optional[str] = None
    message: str = ""
    lineup_slot: Optional[int] = None


class NextPreviewCard(BaseModel):
    team_id: int
    team_label: str
    role: str
    kind: str
    next_match_id: Optional[int] = None
    date_label: Optional[str] = None
    time_label: Optional[str] = None
    court_label: Optional[str] = None
    opponent_label: Optional[str] = None
    opponent_pending: bool = False
    schedule_pending: bool = False
    status_label: Optional[str] = None
    players: List[NextPreviewPlayer] = []


class NextPreviewResponse(BaseModel):
    format_label: str
    preview_key: str
    cards: List[NextPreviewCard] = []


@router.post(
    "/desk/tournaments/{tournament_id}/matches/{match_id}/next-preview",
    response_model=NextPreviewResponse,
)
def preview_next_matches(
    tournament_id: int,
    match_id: int,
    payload: NextPreviewRequest,
    session: Session = Depends(get_session),
):
    """Project both teams' next matches without saving a score or changing the draw."""
    from app.services.next_match_preview import project_next_matches

    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")
    version = session.get(ScheduleVersion, payload.version_id)
    if not version or version.tournament_id != tournament_id:
        raise HTTPException(status_code=404, detail="Schedule version not found")
    match = session.get(Match, match_id)
    if not match or match.tournament_id != tournament_id or match.schedule_version_id != payload.version_id:
        raise HTTPException(status_code=404, detail="Match not found")
    projected = project_next_matches(session, match, payload.winner_team_id)
    return NextPreviewResponse(**projected)


@router.post(
    "/desk/tournaments/{tournament_id}/matches/{match_id}/finalize-sms",
    response_model=FinalizeSmsSendResponse,
)
def send_finalize_match_sms(
    tournament_id: int,
    match_id: int,
    payload: FinalizeSmsSendRequest,
    session: Session = Depends(get_session),
):
    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")

    version = session.get(ScheduleVersion, payload.version_id)
    if not version or version.tournament_id != tournament_id:
        raise HTTPException(status_code=404, detail="Schedule version not found")

    match = session.get(Match, match_id)
    if not match or match.tournament_id != tournament_id:
        raise HTTPException(status_code=404, detail="Match not found")
    if match.schedule_version_id != payload.version_id:
        raise HTTPException(status_code=400, detail="Match does not belong to this version")
    if (match.runtime_status or "SCHEDULED").upper() != "FINAL":
        raise HTTPException(status_code=400, detail="Match must be finalized before sending post-match SMS")

    try:
        automation = SmsAutomationEngine(session, tournament, payload.version_id)
        send_data = automation.send_match_finalized_texts(
            match,
            trigger="finalize_approved",
        )
    except Exception:
        logger.exception(
            "Finalize SMS approval send failed for tournament=%s match=%s",
            tournament_id,
            match_id,
        )
        raise HTTPException(status_code=500, detail="Failed to send finalize SMS")

    return FinalizeSmsSendResponse(
        total=int(send_data.get("total") or 0),
        sent=int(send_data.get("sent") or 0),
        failed=int(send_data.get("failed") or 0),
        skipped_no_phone=int(send_data.get("skipped_no_phone") or 0),
        skipped_consent=int(send_data.get("skipped_consent") or 0),
        skipped_dedupe=int(send_data.get("skipped_dedupe") or 0),
        skipped_test_mode=int(send_data.get("skipped_test_mode") or 0),
        redirected=int(send_data.get("redirected") or 0),
        message_type=str(send_data.get("message_type") or "post_match_next"),
        results=[
            FinalizeSmsSendResult(
                phone=str(row.phone),
                team_id=row.team_id,
                team_name=row.team_name,
                player_id=row.player_id,
                player_name=row.player_name,
                status=row.status,
                error=row.error,
                intended_phone=getattr(row, "intended_phone", None),
                delivery_phone=getattr(row, "delivery_phone", None),
            )
            for row in list(send_data.get("results") or [])
        ],
    )


# ── C2.3b Correct Finalized Match ──────────────────────────────────────


class CorrectMatchRequest(BaseModel):
    version_id: int
    score: str
    winner_team_id: int


@router.patch(
    "/desk/tournaments/{tournament_id}/matches/{match_id}/correct",
    response_model=FinalizeResponse,
)
def correct_match(
    tournament_id: int,
    match_id: int,
    payload: CorrectMatchRequest,
    request: Request,
    session: Session = Depends(get_session),
):
    """Correct the score and/or winner of a finalized match."""
    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")

    version = session.get(ScheduleVersion, payload.version_id)
    if not version or version.tournament_id != tournament_id:
        raise HTTPException(status_code=404, detail="Schedule version not found")
    if version.status != "draft":
        raise HTTPException(status_code=400, detail="Can only correct matches in a DRAFT version.")

    match = session.get(Match, match_id)
    if not match or match.tournament_id != tournament_id:
        raise HTTPException(status_code=404, detail="Match not found")
    if match.schedule_version_id != payload.version_id:
        raise HTTPException(status_code=400, detail="Match does not belong to this version")
    if (match.runtime_status or "SCHEDULED") != "FINAL":
        raise HTTPException(status_code=400, detail="Match is not finalized — use the normal finalize flow.")

    if payload.winner_team_id not in (match.team_a_id, match.team_b_id):
        raise HTTPException(
            status_code=400,
            detail=f"winner_team_id must be team_a ({match.team_a_id}) or team_b ({match.team_b_id})",
        )

    from app.services.score_parser import score_supports_winner

    _validate_score_text_for_match(payload.score, match)
    if not score_supports_winner(payload.score, team_a_wins=payload.winner_team_id == match.team_a_id):
        raise HTTPException(status_code=400, detail="Selected winner does not match the entered score.")

    winner_changed = match.winner_team_id != payload.winner_team_id
    warnings: List[Dict[str, Any]] = []
    protected_downstream = {"FINAL", "IN_PROGRESS", "PAUSED", "DELAYED"}
    preserved_completed_at = match.completed_at
    preserved_status = match.runtime_status

    def _leave_downstream(down: Match) -> bool:
        status = (down.runtime_status or "SCHEDULED").upper()
        if status not in protected_downstream:
            return False
        if status == "FINAL":
            warnings.append(
                {
                    "match_id": down.id,
                    "reason": "DOWNSTREAM_ALREADY_FINAL",
                    "detail": f"Match #{down.id} ({down.match_code}) is already finalized — correct it manually.",
                }
            )
        else:
            warnings.append(
                {
                    "match_id": down.id,
                    "reason": "DOWNSTREAM_ALREADY_STARTED",
                    "detail": (
                        f"Match #{down.id} ({down.match_code}) is {status.replace('_', ' ').lower()} "
                        "— its players and result were left unchanged."
                    ),
                }
            )
        return True

    if winner_changed:
        downstream_a = session.exec(
            select(Match).where(
                Match.schedule_version_id == payload.version_id,
                Match.source_match_a_id == match_id,
            )
        ).all()
        downstream_b = session.exec(
            select(Match).where(
                Match.schedule_version_id == payload.version_id,
                Match.source_match_b_id == match_id,
            )
        ).all()

        for down in downstream_a:
            if _leave_downstream(down):
                continue
            down.team_a_id = None
            session.add(down)

        for down in downstream_b:
            if _leave_downstream(down):
                continue
            down.team_b_id = None
            session.add(down)

    def _winner_name(team_id: Optional[int]) -> Optional[str]:
        if not team_id:
            return None
        team = session.get(Team, team_id)
        if not team:
            return f"Team {team_id}"
        return team.display_name or team.name or f"Team {team_id}"

    user = getattr(request.state, "current_user", None)
    staff_name = None
    staff_id = None
    if user is not None:
        staff_id = getattr(user, "id", None)
        staff_name = (getattr(user, "display_name", None) or getattr(user, "username", None) or "").strip() or None

    session.add(
        MatchScoreCorrection(
            tournament_id=tournament_id,
            schedule_version_id=payload.version_id,
            match_id=match.id,
            previous_score=_format_score(match.score_json),
            corrected_score=payload.score,
            previous_winner_team_id=match.winner_team_id,
            corrected_winner_team_id=payload.winner_team_id,
            previous_winner_name=_winner_name(match.winner_team_id),
            corrected_winner_name=_winner_name(payload.winner_team_id),
            created_by_user_id=staff_id,
            created_by_name=staff_name,
        )
    )

    match.winner_team_id = payload.winner_team_id
    match.score_json = {"display": payload.score, "actual": payload.score, "entry": "winner"}
    match.completed_at = preserved_completed_at
    match.runtime_status = preserved_status or "FINAL"
    session.add(match)
    session.commit()
    session.refresh(match)

    # A same-winner correction still has to fill any draw slot the original
    # finalize missed. Advancement only writes an empty slot, so a slot that
    # already has the right team is left alone.
    adv_result: Dict[str, Any] = {"downstream_updates": [], "warnings": warnings}
    adv = apply_advancement_with_details(session, match.id)
    adv_result["downstream_updates"] = adv.get("downstream_updates", [])
    adv_result["warnings"].extend(adv.get("warnings", []))

    desk_item = _match_to_desk_item(match, session, tournament)

    raw_updates = adv_result.get("downstream_updates", [])
    downstream = []
    if raw_updates:
        down_match_ids = [u["match_id"] for u in raw_updates]
        all_team_ids_needed = set(u["team_id"] for u in raw_updates)
        down_matches = session.exec(select(Match).where(Match.id.in_(down_match_ids))).all()
        down_match_map = {m.id: m for m in down_matches}
        for dm in down_matches:
            if dm.team_a_id:
                all_team_ids_needed.add(dm.team_a_id)
            if dm.team_b_id:
                all_team_ids_needed.add(dm.team_b_id)
        adv_teams = session.exec(select(Team).where(Team.id.in_(list(all_team_ids_needed)))).all()
        adv_team_map = {t.id: t for t in adv_teams}
        down_assignments = session.exec(
            select(MatchAssignment).where(
                MatchAssignment.schedule_version_id == payload.version_id,
                MatchAssignment.match_id.in_(down_match_ids),
            )
        ).all()
        down_assign_map = {a.match_id: a for a in down_assignments}
        down_slot_ids = [a.slot_id for a in down_assignments]
        down_slots = (
            session.exec(select(ScheduleSlot).where(ScheduleSlot.id.in_(down_slot_ids))).all() if down_slot_ids else []
        )
        down_slot_map = {s.id: s for s in down_slots}

        for u in raw_updates:
            t = adv_team_map.get(u["team_id"])
            team_name = (t.display_name or t.name) if t else f"Team {u['team_id']}"
            next_day = next_time = next_court = opponent = None
            a = down_assign_map.get(u["match_id"])
            if a:
                slot = down_slot_map.get(a.slot_id)
                if slot:
                    weekday = slot.day_date.strftime("%A")
                    month_day = slot.day_date.strftime("%B %d").replace(" 0", " ")
                    next_day = f"{weekday}, {month_day}"
                    st = slot.start_time
                    if isinstance(st, str):
                        parts = st.split(":")
                        h, mn = int(parts[0]), int(parts[1]) if len(parts) > 1 else 0
                        ampm = "AM" if h < 12 else "PM"
                        h12 = h % 12 or 12
                        next_time = f"{h12}:{mn:02d} {ampm}"
                    elif st:
                        next_time = st.strftime("%I:%M %p").lstrip("0")
                    cl = slot.court_label or str(slot.court_number)
                    next_court = f"Court {cl}" if not cl.lower().startswith("court") else cl
            dm = down_match_map.get(u["match_id"])
            if dm:
                opp_id = dm.team_b_id if u["slot_filled"] == "A" else dm.team_a_id
                if opp_id and opp_id != u["team_id"]:
                    opp = adv_team_map.get(opp_id)
                    opponent = (opp.display_name or opp.name) if opp else None
            downstream.append(
                DownstreamUpdate(
                    match_id=u["match_id"],
                    slot_filled=u["slot_filled"],
                    team_id=u["team_id"],
                    team_name=team_name,
                    role=u.get("role", "WINNER"),
                    next_day=next_day,
                    next_time=next_time,
                    next_court=next_court,
                    opponent=opponent,
                )
            )

    warns = [
        AdvancementWarning(
            match_id=w["match_id"],
            reason=w["reason"],
            detail=w.get("detail"),
        )
        for w in adv_result.get("warnings", [])
    ]

    _bump_desk_snapshot()
    return FinalizeResponse(
        match=desk_item,
        downstream_updates=downstream,
        warnings=warns,
        auto_started=None,
    )


# ── C2.3c Repair Advancement ────────────────────────────────────────────


@router.post(
    "/desk/tournaments/{tournament_id}/repair-advancement",
)
def repair_advancement(
    tournament_id: int,
    version_id: int = Query(...),
    session: Session = Depends(get_session),
):
    """Re-run advancement for all finalized matches to fix missing WF→bracket wiring."""
    import re

    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")
    version = session.get(ScheduleVersion, version_id)
    if not version or version.tournament_id != tournament_id:
        raise HTTPException(status_code=404, detail="Schedule version not found")

    all_matches = session.exec(select(Match).where(Match.schedule_version_id == version_id)).all()

    # Phase 1: Fix broken placeholders for BLW/BLL bracket QFs
    # BLW had W09-W16 → should be L01-L08
    # BLL had L09-L16 → should be L01-L08
    placeholder_fixes = 0
    wf_r2_pattern = re.compile(r"^(.+_WF_R2_)([WL])(\d+)$")

    for m in all_matches:
        if m.match_type not in ("MAIN", "CONSOLATION"):
            continue
        mc = m.match_code or ""
        is_blw = "BLW" in mc
        is_bll = "BLL" in mc
        if not is_blw and not is_bll:
            continue

        for side in ("a", "b"):
            ph = m.placeholder_side_a if side == "a" else m.placeholder_side_b
            if not ph:
                continue
            match_ph = wf_r2_pattern.match(ph)
            if not match_ph:
                continue
            prefix_part, track_letter, seq_str = match_ph.groups()
            seq = int(seq_str)
            if seq <= 8:
                continue

            new_seq = seq - 8
            new_ph = f"{prefix_part}L{new_seq:02d}"
            if side == "a":
                m.placeholder_side_a = new_ph
                m.source_match_a_id = None
                m.source_a_role = None
            else:
                m.placeholder_side_b = new_ph
                m.source_match_b_id = None
                m.source_b_role = None
            session.add(m)
            placeholder_fixes += 1

    if placeholder_fixes:
        session.commit()
        logger.info("Repaired %d broken WF→bracket placeholders", placeholder_fixes)

    # Phase 2: Wire placeholders to source matches and re-run advancement
    code_to_match = {m.match_code: m for m in all_matches if m.match_code}
    wired = 0
    for m in all_matches:
        if m.match_type not in ("MAIN", "CONSOLATION"):
            continue
        for side in ("a", "b"):
            ph = m.placeholder_side_a if side == "a" else m.placeholder_side_b
            src = m.source_match_a_id if side == "a" else m.source_match_b_id
            if not ph or src is not None:
                continue
            if ":" in ph:
                parts = ph.split(":", 1)
                role, ref_code = parts[0], parts[1]
                if role in ("WINNER", "LOSER") and ref_code in code_to_match:
                    ref = code_to_match[ref_code]
                    if side == "a":
                        m.source_match_a_id = ref.id
                        m.source_a_role = role
                    else:
                        m.source_match_b_id = ref.id
                        m.source_b_role = role
                    session.add(m)
                    wired += 1
            elif ph in code_to_match:
                ref = code_to_match[ph]
                mc = m.match_code or ""
                if "BWW" in mc or "BLW" in mc:
                    role = "WINNER"
                else:
                    role = "LOSER"
                if side == "a":
                    m.source_match_a_id = ref.id
                    m.source_a_role = role
                else:
                    m.source_match_b_id = ref.id
                    m.source_b_role = role
                session.add(m)
                wired += 1

    if wired:
        session.commit()
        logger.info("Wired %d source links during repair", wired)

    # Phase 3: Re-run advancement for all finalized matches
    result = resolve_all_dependencies(session, version_id)
    result["placeholder_fixes"] = placeholder_fixes
    result["wired"] = wired
    return result


# ── C2.4 Set Match Status ──────────────────────────────────────────────


@router.patch(
    "/desk/tournaments/{tournament_id}/matches/{match_id}/status",
    response_model=StatusResponse,
)
def set_match_status(
    tournament_id: int,
    match_id: int,
    payload: StatusRequest,
    session: Session = Depends(get_session),
):
    """Set match status (SCHEDULED or IN_PROGRESS). Use finalize for FINAL."""
    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")

    version = session.get(ScheduleVersion, payload.version_id)
    if not version or version.tournament_id != tournament_id:
        raise HTTPException(status_code=404, detail="Schedule version not found")
    if version.status != "draft":
        raise HTTPException(
            status_code=400,
            detail="Cannot modify matches in a FINAL version. Use a Desk Draft.",
        )

    if payload.status == "FINAL":
        raise HTTPException(
            status_code=400,
            detail="Use the /finalize endpoint to set a match to FINAL.",
        )

    if payload.status not in ("SCHEDULED", "IN_PROGRESS", "PAUSED", "DELAYED"):
        raise HTTPException(
            status_code=400,
            detail="Status must be SCHEDULED, IN_PROGRESS, PAUSED, or DELAYED",
        )

    match = session.get(Match, match_id)
    if not match or match.tournament_id != tournament_id:
        raise HTTPException(status_code=404, detail="Match not found")
    if match.schedule_version_id != payload.version_id:
        raise HTTPException(status_code=400, detail="Match does not belong to this version")

    if match.runtime_status == "FINAL":
        if not payload.allow_reopen_final:
            raise HTTPException(
                status_code=400,
                detail="Cannot change status of a FINAL match",
            )
        if payload.status not in ("IN_PROGRESS", "SCHEDULED", "PAUSED", "DELAYED"):
            raise HTTPException(
                status_code=400,
                detail="FINAL matches can only be reopened to SCHEDULED, IN_PROGRESS, PAUSED, or DELAYED",
            )

        # Reopen accidental completion: clear final result fields.
        match.winner_team_id = None
        match.score_json = None
        match.completed_at = None

        # If downstream teams were auto-advanced from this match, clear them for
        # non-final downstream matches so advancement can be recalculated.
        downstream_a = session.exec(
            select(Match).where(
                Match.schedule_version_id == payload.version_id,
                Match.source_match_a_id == match_id,
            )
        ).all()
        downstream_b = session.exec(
            select(Match).where(
                Match.schedule_version_id == payload.version_id,
                Match.source_match_b_id == match_id,
            )
        ).all()
        for down in downstream_a:
            if (down.runtime_status or "SCHEDULED").upper() != "FINAL":
                down.team_a_id = None
                session.add(down)
        for down in downstream_b:
            if (down.runtime_status or "SCHEDULED").upper() != "FINAL":
                down.team_b_id = None
                session.add(down)

    if payload.status == "IN_PROGRESS" and checkin_reset_blocks_start(session, match):
        raise HTTPException(
            status_code=409,
            detail="Both teams must check in again before this match can start.",
        )

    previous_status = (match.runtime_status or "SCHEDULED").upper()
    match.runtime_status = payload.status
    if payload.status == "SCHEDULED" and (
        payload.reset_started_at or previous_status in {"IN_PROGRESS", "PAUSED"}
    ):
        # Back To Ready leaves the court. Leaving this flag set hides the match
        # from Ready To Go once the court card stops showing it.
        match.court_queued = False
    if payload.status == "SCHEDULED" and previous_status in {"IN_PROGRESS", "PAUSED"}:
        # Keep the assignment. The grid shows the match as not started, and
        # automatic progression does not start it again.
        match.start_held = True
        match.started_at = None
    if payload.status == "IN_PROGRESS":
        match.start_held = False
    if payload.reset_started_at:
        match.started_at = None
    if payload.status == "IN_PROGRESS" and (match.started_at is None or payload.reset_started_at):
        from app.services.dashboard_progression import activation_time

        match.started_at = activation_time(session, tournament, match)
    if payload.status != "FINAL":
        match.completed_at = None

    session.add(match)
    session.commit()
    _bump_desk_snapshot()

    try:
        automation = SmsAutomationEngine(session, tournament, payload.version_id)
        automation.handle_match_status_change(
            match=match,
            previous_status=previous_status,
            new_status=payload.status,
        )
    except Exception:
        logger.exception(
            "SMS automation status trigger failed for tournament=%s match=%s",
            tournament_id,
            match_id,
        )

    return StatusResponse(match_id=match.id, status=match.runtime_status)


@router.post(
    "/desk/tournaments/{tournament_id}/matches/{match_id}/return-to-waiting-checkin",
    response_model=ReturnToWaitingCheckInResponse,
)
def return_match_to_waiting_checkin_route(
    tournament_id: int,
    match_id: int,
    payload: ReturnToWaitingCheckInRequest,
    session: Session = Depends(get_session),
):
    """Release live court occupancy and clear this match's check-in together.

    Back To Ready To Go uses set_match_status and keeps check-in. This route
    does not. Court release and check-in reset commit in one transaction.
    """
    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")

    version = session.get(ScheduleVersion, payload.version_id)
    if not version or version.tournament_id != tournament_id:
        raise HTTPException(status_code=404, detail="Schedule version not found")

    match = session.get(Match, match_id)
    if not match or match.tournament_id != tournament_id:
        raise HTTPException(status_code=404, detail="Match not found")
    if match.schedule_version_id != payload.version_id:
        raise HTTPException(status_code=400, detail="Match does not belong to this version")

    try:
        previous_status = return_match_to_waiting_checkin(
            session,
            tournament=tournament,
            version=version,
            match=match,
        )
        session.commit()
        _bump_desk_snapshot()
    except CheckInResetRejected as exc:
        session.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    except Exception:
        session.rollback()
        raise

    session.refresh(match)
    if previous_status != (match.runtime_status or "SCHEDULED").upper():
        try:
            automation = SmsAutomationEngine(session, tournament, payload.version_id)
            automation.handle_match_status_change(
                match=match,
                previous_status=previous_status,
                new_status=match.runtime_status,
            )
        except Exception:
            logger.exception(
                "SMS automation status trigger failed for tournament=%s match=%s return-to-waiting",
                tournament_id,
                match_id,
            )

    return ReturnToWaitingCheckInResponse(
        match_id=match.id,
        status=match.runtime_status,
        previous_status=previous_status,
    )


# ── Impact endpoint ──────────────────────────────────────────────────────


@router.get(
    "/desk/tournaments/{tournament_id}/impact",
    response_model=ImpactResponse,
)
def get_impact(
    tournament_id: int,
    version_id: int = Query(...),
    match_id: Optional[int] = Query(None),
    session: Session = Depends(get_session),
):
    """Read-only downstream impact for matches: where winner/loser advance to."""
    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")

    version = session.get(ScheduleVersion, version_id)
    if not version or version.tournament_id != tournament_id:
        raise HTTPException(status_code=404, detail="Schedule version not found")

    if match_id:
        all_matches = session.exec(select(Match).where(Match.schedule_version_id == version_id)).all()
        target_matches = [m for m in all_matches if m.id == match_id]
        if not target_matches:
            raise HTTPException(status_code=404, detail="Match not found in version")
    else:
        all_matches = session.exec(select(Match).where(Match.schedule_version_id == version_id)).all()
        target_matches = all_matches

    match_by_id = {m.id: m for m in all_matches}

    # Slot + assignment lookup for schedule context
    assignments = session.exec(
        select(MatchAssignment).where(
            MatchAssignment.schedule_version_id == version_id,
        )
    ).all()
    assignment_by_match_id = {a.match_id: a for a in assignments}
    slot_ids = list({a.slot_id for a in assignments})
    slots = session.exec(select(ScheduleSlot).where(ScheduleSlot.id.in_(slot_ids))).all() if slot_ids else []
    slot_map = {s.id: s for s in slots}

    event_ids = list({m.event_id for m in all_matches})
    events = session.exec(select(Event).where(Event.id.in_(event_ids))).all() if event_ids else []
    event_map = {e.id: e for e in events}

    # Build reverse index: upstream_match_id → list of (downstream_match, slot, role)
    downstream_map: Dict[int, List[dict]] = {}
    for m in all_matches:
        if m.source_match_a_id:
            downstream_map.setdefault(m.source_match_a_id, []).append(
                {
                    "downstream": m,
                    "slot": "team_a",
                    "role": (m.source_a_role or "WINNER").upper(),
                }
            )
        if m.source_match_b_id:
            downstream_map.setdefault(m.source_match_b_id, []).append(
                {
                    "downstream": m,
                    "slot": "team_b",
                    "role": (m.source_b_role or "WINNER").upper(),
                }
            )

    # Load team names
    team_ids = set()
    for m in all_matches:
        if m.team_a_id:
            team_ids.add(m.team_a_id)
        if m.team_b_id:
            team_ids.add(m.team_b_id)
        if m.winner_team_id:
            team_ids.add(m.winner_team_id)
    teams = session.exec(select(Team).where(Team.id.in_(list(team_ids)))).all() if team_ids else []
    team_map = {t.id: t for t in teams}

    # Load locks for this version
    locks = session.exec(select(MatchLock).where(MatchLock.schedule_version_id == version_id)).all()
    locked_match_ids = {lk.match_id for lk in locks}

    def _team_disp(tid, placeholder):
        if tid and tid in team_map:
            t = team_map[tid]
            return _team_short_name(t)
        return placeholder or "TBD"

    def _slot_context(target_match: Match) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        """Return (day_label, time_label, court_label) for a match assignment."""
        a = assignment_by_match_id.get(target_match.id)
        s = slot_map.get(a.slot_id) if a else None
        if not s:
            return None, None, None

        weekday = s.day_date.strftime("%A")
        month_day = s.day_date.strftime("%B %d").replace(" 0", " ")
        day_label = f"{weekday}, {month_day}"

        st = s.start_time
        if isinstance(st, str):
            parts = st.split(":")
            h, mn = int(parts[0]), int(parts[1]) if len(parts) > 1 else 0
            ampm = "AM" if h < 12 else "PM"
            h12 = h % 12 or 12
            time_label = f"{h12}:{mn:02d} {ampm}"
        else:
            time_label = st.strftime("%I:%M %p").lstrip("0") if st else None

        court_raw = s.court_label or str(s.court_number)
        court_label = f"Court {court_raw}" if not court_raw.lower().startswith("court") else court_raw
        return day_label, time_label, court_label

    def _terminal_label(match_obj: Match, role: str) -> Optional[str]:
        """Infer end-of-path placement label for terminal match outcomes."""
        if (match_obj.match_type or "").upper() == "RR":
            return None

        role_upper = (role or "WINNER").upper()
        source_roles: List[str] = []
        if match_obj.source_match_a_id:
            source_roles.append((match_obj.source_a_role or "WINNER").upper())
        if match_obj.source_match_b_id:
            source_roles.append((match_obj.source_b_role or "WINNER").upper())

        if len(source_roles) == 2 and source_roles[0] == "WINNER" and source_roles[1] == "WINNER":
            return "Champion" if role_upper == "WINNER" else "Runner-up"
        if len(source_roles) == 2 and source_roles[0] == "LOSER" and source_roles[1] == "LOSER":
            return "3rd Place" if role_upper == "WINNER" else "4th Place"

        mt = (match_obj.match_type or "").upper()
        if mt == "CONSOLATION":
            return "Consolation Winner" if role_upper == "WINNER" else "Consolation Finalist"
        if mt == "PLACEMENT":
            return "Placement Winner" if role_upper == "WINNER" else "Placement Finalist"
        if mt in ("MAIN", "WF"):
            return "Bracket Winner" if role_upper == "WINNER" else "Bracket Finalist"
        return None

    def _build_target(upstream_match: Match, role: str, entries: List[dict]) -> Optional[ImpactTarget]:
        """Build impact target for a given role (WINNER or LOSER)."""
        matches_for_role = [e for e in entries if e["role"] == role]
        if not matches_for_role:
            return None

        e = matches_for_role[0]
        ds: Match = e["downstream"]
        slot = e["slot"]  # "team_a" or "team_b"

        current_team_id = ds.team_a_id if slot == "team_a" else ds.team_b_id
        current_placeholder = ds.placeholder_side_a if slot == "team_a" else ds.placeholder_side_b
        current_display = _team_disp(current_team_id, current_placeholder)
        other_team_id = ds.team_b_id if slot == "team_a" else ds.team_a_id
        other_placeholder = ds.placeholder_side_b if slot == "team_a" else ds.placeholder_side_a
        opponent_display = _team_disp(other_team_id, other_placeholder)
        target_status = (ds.runtime_status or "SCHEDULED").upper()
        target_stage = _STAGE_MAP.get(ds.match_type, ds.match_type)
        target_event = event_map.get(ds.event_id)
        target_event_name = target_event.name if target_event else "Unknown"
        target_division_name = _derive_division(ds.match_code or "", ds.match_type or "")
        target_day_label, target_time, target_court = _slot_context(ds)

        blocked = None
        advanced = None
        waiting_on_match_id: Optional[int] = None
        waiting_on_role: Optional[str] = None
        waiting_on_status: Optional[str] = None
        waiting_on_day_label: Optional[str] = None
        waiting_on_time: Optional[str] = None
        waiting_on_court: Optional[str] = None

        if upstream_match.runtime_status == "FINAL" and upstream_match.winner_team_id:
            if role == "WINNER":
                advancing_team = upstream_match.winner_team_id
            else:
                sides = [upstream_match.team_a_id, upstream_match.team_b_id]
                advancing_team = next((t for t in sides if t and t != upstream_match.winner_team_id), None)

            if advancing_team and current_team_id == advancing_team:
                advanced = True
            elif current_team_id and current_team_id != advancing_team:
                blocked = "SLOT_ALREADY_SET"
                advanced = False
            elif ds.id in locked_match_ids:
                blocked = "SLOT_LOCKED"
                advanced = False
            else:
                advanced = False  # match is final but team hasn't been placed yet

        elif ds.id in locked_match_ids:
            blocked = "SLOT_LOCKED"

        elif current_team_id:
            # Pre-finalize: slot already occupied by a different team (could be from prior advancement)
            pass

        # If target opponent slot is unresolved, include "waiting on" match context.
        if not other_team_id:
            if slot == "team_a":
                waiting_on_match_id = ds.source_match_b_id
                waiting_on_role = (ds.source_b_role or "WINNER").upper() if ds.source_match_b_id else None
            else:
                waiting_on_match_id = ds.source_match_a_id
                waiting_on_role = (ds.source_a_role or "WINNER").upper() if ds.source_match_a_id else None

            if waiting_on_match_id:
                waiting_match = match_by_id.get(waiting_on_match_id)
                if waiting_match:
                    waiting_on_status = (waiting_match.runtime_status or "SCHEDULED").upper()
                    waiting_on_day_label, waiting_on_time, waiting_on_court = _slot_context(waiting_match)

        return ImpactTarget(
            target_match_number=ds.id,
            target_match_id=ds.id,
            target_slot=slot,
            target_current_team_display=current_display,
            target_current_team_id=current_team_id,
            target_opponent_display=opponent_display,
            target_status=target_status,
            target_stage=target_stage,
            target_event_name=target_event_name,
            target_division_name=target_division_name,
            target_day_label=target_day_label,
            target_time=target_time,
            target_court=target_court,
            waiting_on_match_id=waiting_on_match_id,
            waiting_on_match_number=waiting_on_match_id,
            waiting_on_role=waiting_on_role,
            waiting_on_status=waiting_on_status,
            waiting_on_day_label=waiting_on_day_label,
            waiting_on_time=waiting_on_time,
            waiting_on_court=waiting_on_court,
            blocked_reason=blocked,
            advanced=advanced,
        )

    impacts: List[MatchImpactItem] = []
    for m in target_matches:
        status = (m.runtime_status or "SCHEDULED").upper()
        stage = _STAGE_MAP.get(m.match_type, m.match_type)
        entries = downstream_map.get(m.id, [])

        winner_target = _build_target(m, "WINNER", entries)
        loser_target = _build_target(m, "LOSER", entries)
        winner_terminal_label = _terminal_label(m, "WINNER") if winner_target is None else None
        loser_terminal_label = _terminal_label(m, "LOSER") if loser_target is None else None

        impacts.append(
            MatchImpactItem(
                match_id=m.id,
                match_number=m.id,
                match_code=m.match_code or "",
                stage=stage,
                status=status,
                team1_display=_team_disp(m.team_a_id, m.placeholder_side_a),
                team2_display=_team_disp(m.team_b_id, m.placeholder_side_b),
                team1_id=m.team_a_id,
                team2_id=m.team_b_id,
                winner_team_id=m.winner_team_id,
                winner_target=winner_target,
                loser_target=loser_target,
                winner_terminal_label=winner_terminal_label,
                loser_terminal_label=loser_terminal_label,
            )
        )

    impacts.sort(key=lambda x: x.match_number)

    return ImpactResponse(version_id=version_id, impacts=impacts)


# ── Conflict check endpoint ──────────────────────────────────────────────


@router.post(
    "/desk/tournaments/{tournament_id}/conflicts/check",
    response_model=ConflictCheckResponse,
)
def check_conflicts(
    tournament_id: int,
    payload: ConflictCheckRequest,
    session: Session = Depends(get_session),
):
    """Pure read — returns potential conflicts without mutating anything."""
    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")

    version = session.get(ScheduleVersion, payload.version_id)
    if not version or version.tournament_id != tournament_id:
        raise HTTPException(status_code=404, detail="Schedule version not found")
    if version.status != "draft":
        raise HTTPException(status_code=400, detail="Conflict checks only apply to DRAFT versions")

    match = session.get(Match, payload.match_id)
    if not match or match.schedule_version_id != payload.version_id:
        raise HTTPException(status_code=404, detail="Match not found in version")

    # Collect real team IDs for this match (skip placeholders)
    team_ids: List[int] = []
    if match.team_a_id:
        team_ids.append(match.team_a_id)
    if match.team_b_id:
        team_ids.append(match.team_b_id)

    if not team_ids:
        return ConflictCheckResponse(conflicts=[])

    # Load all matches + assignments + slots for this version in bulk
    all_matches = session.exec(select(Match).where(Match.schedule_version_id == payload.version_id)).all()

    match_ids_all = [m.id for m in all_matches]
    assignments = (
        session.exec(
            select(MatchAssignment).where(
                MatchAssignment.schedule_version_id == payload.version_id,
                MatchAssignment.match_id.in_(match_ids_all),
            )
        ).all()
        if match_ids_all
        else []
    )
    assignment_map = {a.match_id: a for a in assignments}

    slot_ids = list({a.slot_id for a in assignments})
    slots = session.exec(select(ScheduleSlot).where(ScheduleSlot.id.in_(slot_ids))).all() if slot_ids else []
    slot_map = {s.id: s for s in slots}

    # Team display names
    teams = session.exec(select(Team).where(Team.id.in_(team_ids))).all()
    team_name_map = {t.id: (t.display_name or t.name or f"Team {t.id}") for t in teams}

    # For MOVE actions, use the target slot instead of the current one
    if payload.action_type == "MOVE" and payload.target_slot_id:
        target_slot_obj = session.get(ScheduleSlot, payload.target_slot_id)
        if not target_slot_obj:
            raise HTTPException(status_code=404, detail="Target slot not found")
        this_slot = target_slot_obj
        slot_map[target_slot_obj.id] = target_slot_obj
    else:
        this_assignment = assignment_map.get(match.id)
        this_slot = slot_map.get(this_assignment.slot_id) if this_assignment else None

    this_day = this_slot.day_date if this_slot else None

    def _slot_for(m):
        a = assignment_map.get(m.id)
        return slot_map.get(a.slot_id) if a else None

    conflicts: List[ConflictItem] = []

    for tid in team_ids:
        t_display = team_name_map.get(tid, f"Team {tid}")

        # Build list of OTHER matches this team is in (same version, different match)
        team_matches = [m for m in all_matches if m.id != match.id and (m.team_a_id == tid or m.team_b_id == tid)]

        # ── 1) Concurrent play: team already IN_PROGRESS elsewhere ───────
        for om in team_matches:
            status = (om.runtime_status or "SCHEDULED").upper()
            if status == "IN_PROGRESS":
                om_slot = _slot_for(om)
                court_label = ""
                if om_slot:
                    cl = om_slot.court_label or str(om_slot.court_number)
                    court_label = f"Court {cl}" if not cl.lower().startswith("court") else cl
                conflicts.append(
                    ConflictItem(
                        code="TEAM_ALREADY_PLAYING",
                        team_display=t_display,
                        message=f"{t_display} is already playing (Match #{om.id} on {court_label}).",
                        details={"match_number": om.id, "court_name": court_label},
                    )
                )
                break  # one warning per team is enough

        # ── 2) Daily cap: >2 matches on the same day ─────────────────────
        if this_day:
            same_day_count = 0
            for om in team_matches:
                om_status = (om.runtime_status or "SCHEDULED").upper()
                if om_status not in ("FINAL", "IN_PROGRESS"):
                    continue
                om_slot = _slot_for(om)
                if om_slot and om_slot.day_date == this_day:
                    same_day_count += 1

            # The current match would also count toward today
            if same_day_count >= DAILY_MATCH_CAP:
                day_offset = (this_day - tournament.start_date).days + 1
                conflicts.append(
                    ConflictItem(
                        code="DAY_CAP_EXCEEDED",
                        team_display=t_display,
                        message=f"{t_display} would have {same_day_count + 1} matches on Day {day_offset} (cap is {DAILY_MATCH_CAP}).",
                        details={"day_index": day_offset, "count": same_day_count + 1, "cap": DAILY_MATCH_CAP},
                    )
                )

        # Minimum rest-time gaps are intentionally not warned. Back-to-back
        # matches are allowed; simultaneous play is still caught above via
        # TEAM_ALREADY_PLAYING.

    return ConflictCheckResponse(conflicts=conflicts)


# ── Pool Projection models + endpoints ───────────────────────────────────


class ProjectedTeamItem(BaseModel):
    team_id: int
    team_display: str
    seed_position: int
    bucket: str
    status: str  # "confirmed" | "projected" | "pending"
    wf_wins: int = 0
    wf_losses: int = 0
    wf_game_diff: int = 0
    wf_games_lost: int = 0
    wf2_game_diff: int = 0
    wf2_games_lost: int = 0
    placement_reason: str = ""


class ProjectedPoolItem(BaseModel):
    pool_label: str
    pool_display: str
    teams: List[ProjectedTeamItem]


class EventProjectionItem(BaseModel):
    event_id: int
    event_name: str
    wf_complete: bool
    total_wf_matches: int
    finalized_wf_matches: int
    pools: List[ProjectedPoolItem]
    unresolved_teams: List[Dict[str, Any]]


class PoolProjectionResponse(BaseModel):
    tournament_id: int
    version_id: int
    events: List[EventProjectionItem]


class PoolPlacementRequest(BaseModel):
    version_id: int
    event_id: int
    pools: List[Dict[str, Any]]  # [{"pool_label": "POOLA", "team_ids": [4,7,12,1]}, ...]


class PoolPlacementResponse(BaseModel):
    success: bool
    updated_matches: int
    assignments: List[Dict[str, Any]]


@router.get(
    "/desk/tournaments/{tournament_id}/pool-projection",
    response_model=PoolProjectionResponse,
)
def get_pool_projection(
    tournament_id: int,
    version_id: int = Query(...),
    event_id: Optional[int] = Query(None),
    session: Session = Depends(get_session),
):
    """Projected RR pool assignments based on current WF results."""
    from app.services.wf_pool_projection import compute_wf_projection

    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")

    version = session.get(ScheduleVersion, version_id)
    if not version or version.tournament_id != tournament_id:
        raise HTTPException(status_code=404, detail="Schedule version not found")

    # Find WF events
    if event_id is not None:
        ev = session.get(Event, event_id)
        if not ev or ev.tournament_id != tournament_id:
            raise HTTPException(status_code=404, detail="Event not found")
        event_ids = [event_id]
    else:
        all_events = session.exec(select(Event).where(Event.tournament_id == tournament_id)).all()
        event_ids = [e.id for e in all_events]

    projections: List[EventProjectionItem] = []
    for eid in event_ids:
        proj = compute_wf_projection(session, tournament_id, version_id, eid)
        if proj is None:
            continue
        projections.append(
            EventProjectionItem(
                event_id=proj.event_id,
                event_name=proj.event_name,
                wf_complete=proj.wf_complete,
                total_wf_matches=proj.total_wf_matches,
                finalized_wf_matches=proj.finalized_wf_matches,
                pools=[
                    ProjectedPoolItem(
                        pool_label=p.pool_label,
                        pool_display=p.pool_display,
                        teams=[
                            ProjectedTeamItem(
                                team_id=t.team_id,
                                team_display=t.team_display,
                                seed_position=t.seed_position,
                                bucket=t.bucket,
                                status=t.status,
                                wf_wins=t.wf_wins,
                                wf_losses=t.wf_losses,
                                wf_game_diff=t.wf_game_diff,
                                wf_games_lost=t.wf_games_lost,
                                wf2_game_diff=t.wf2_game_diff,
                                wf2_games_lost=t.wf2_games_lost,
                                placement_reason=t.placement_reason,
                            )
                            for t in p.teams
                        ],
                    )
                    for p in proj.pools
                ],
                unresolved_teams=proj.unresolved_teams,
            )
        )

    return PoolProjectionResponse(
        tournament_id=tournament_id,
        version_id=version_id,
        events=projections,
    )


@router.post(
    "/desk/tournaments/{tournament_id}/pool-placement",
    response_model=PoolPlacementResponse,
)
def confirm_pool_placement(
    tournament_id: int,
    payload: PoolPlacementRequest,
    session: Session = Depends(get_session),
):
    """Confirm pool placement — resolves SEED_N placeholders on RR matches."""
    from app.services.wf_10_advancement import event_uses_wf10, refresh_wf10_after_advancement
    from app.services.wf_14_consolation import (
        event_uses_wf14,
        refresh_wf14_consolation_after_advancement,
        refresh_wf14_winner_flight,
    )
    from app.services.wf_pool_projection import apply_pool_placement, compute_wf_projection

    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")

    version = session.get(ScheduleVersion, payload.version_id)
    if not version or version.tournament_id != tournament_id:
        raise HTTPException(status_code=404, detail="Schedule version not found")

    is_wf14 = payload.event_id is not None and event_uses_wf14(session, payload.event_id, payload.version_id)
    is_wf10 = payload.event_id is not None and event_uses_wf10(session, payload.event_id, payload.version_id)

    # The WF_14/WF_10 loser-flight split runs mid-tournament (after WF R1) on the live
    # version, so it is not restricted to DRAFT versions like the winner flight.
    if not is_wf14 and not is_wf10 and version.status != "draft":
        raise HTTPException(status_code=400, detail="Pool placement only allowed on DRAFT versions")

    # Check WF completeness
    proj = compute_wf_projection(session, tournament_id, payload.version_id, payload.event_id)
    if proj is None:
        raise HTTPException(status_code=400, detail="Event has no WF matches for pool projection")
    if not proj.wf_complete:
        raise HTTPException(
            status_code=400,
            detail=f"WF not complete: {proj.finalized_wf_matches}/{proj.total_wf_matches} finalized",
        )

    if is_wf14:
        # Deterministic reseed of the 6 WF R1 losers into Division III (Pools C/D)
        # plus wiring of the Sunday cross-placement matches. Also fills the winner
        # flight (Division I/II = Pool A/B) once WF R2 is complete.
        updated = refresh_wf14_consolation_after_advancement(session, payload.event_id, payload.version_id)
        updated += refresh_wf14_winner_flight(session, payload.event_id, payload.version_id)
        # Ensure the full Division III placement round (C1/D1..C3/D3) exists and is
        # scheduled on the final day. Older draws could be missing the C3-vs-D3
        # match entirely; this backfills and places it as part of Split Pools.
        placement_fix = _repair_wf14_placement_day(session, payload.version_id, payload.event_id)
        result = {"updated_matches": updated, "assignments": [], "placement_fix": placement_fix}
    elif is_wf10:
        updated = refresh_wf10_after_advancement(session, tournament_id, payload.event_id, payload.version_id)
        result = {"updated_matches": updated, "assignments": []}
    else:
        try:
            result = apply_pool_placement(
                session,
                tournament_id,
                payload.version_id,
                payload.event_id,
                payload.pools,
            )
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

    try:
        automation = SmsAutomationEngine(session, tournament, payload.version_id)
        automation.run_rr_first_match_reminders_for_event(
            event_id=payload.event_id,
            dry_run=False,
        )
    except Exception:
        logger.exception(
            "SMS automation RR-first-match trigger failed for tournament=%s event=%s version=%s",
            tournament_id,
            payload.event_id,
            payload.version_id,
        )

    return PoolPlacementResponse(
        success=True,
        updated_matches=result["updated_matches"],
        assignments=result["assignments"],
    )


# ── Standings models + endpoint ──────────────────────────────────────────


class StandingsRow(BaseModel):
    team_id: int
    team_display: str
    rank: int = 0
    wins: int = 0
    losses: int = 0
    sets_won: int = 0
    sets_lost: int = 0
    set_diff: int = 0
    games_won: int = 0
    games_lost: int = 0
    game_diff: int = 0
    point_diff: Optional[int] = None
    played: int = 0
    rank_explanation: str = ""


class StandingsEvent(BaseModel):
    event_id: int
    event_name: str
    division_name: Optional[str] = None
    rows: List[StandingsRow]
    tiebreak_notes: str = "Sorted by W/L, then Sets Lost (lowest), then Total Game Differential (highest to lowest)."
    warnings: List[Dict[str, Any]] = []


class StandingsResponse(BaseModel):
    tournament_id: int
    version_id: int
    events: List[StandingsEvent]


@router.get(
    "/desk/tournaments/{tournament_id}/standings",
    response_model=StandingsResponse,
)
def get_standings(
    tournament_id: int,
    version_id: int = Query(...),
    event_id: Optional[int] = Query(None),
    session: Session = Depends(get_session),
):
    """Live RR standings computed from FINAL matches in the given version."""
    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")

    version = session.get(ScheduleVersion, version_id)
    if not version or version.tournament_id != tournament_id:
        raise HTTPException(status_code=404, detail="Schedule version not found")

    # Load all RR matches for this version
    q = select(Match).where(
        Match.schedule_version_id == version_id,
        Match.tournament_id == tournament_id,
        Match.match_type == "RR",
    )
    if event_id is not None:
        q = q.where(Match.event_id == event_id)
    # Defensive filter: standings must only use true RR pool matches.
    # Some legacy data can have non-RR codes mislabeled with match_type="RR".
    # WF_10 uses WIN_/FUN_/LOSS_ day tags (no ``_RR_`` token).
    from app.services.rr_match_codes import is_public_rr_pool_match_code, rr_pool_code_for_match

    all_rr = [m for m in session.exec(q).all() if is_public_rr_pool_match_code(m.match_code)]

    if not all_rr:
        return StandingsResponse(
            tournament_id=tournament_id,
            version_id=version_id,
            events=[],
        )

    # Group by event
    event_ids = list({m.event_id for m in all_rr})
    events = session.exec(select(Event).where(Event.id.in_(event_ids))).all()
    event_map = {e.id: e for e in events}

    # Load teams
    team_ids: set = set()
    for m in all_rr:
        if m.team_a_id:
            team_ids.add(m.team_a_id)
        if m.team_b_id:
            team_ids.add(m.team_b_id)
    teams = session.exec(select(Team).where(Team.id.in_(list(team_ids)))).all() if team_ids else []
    team_map = {t.id: t for t in teams}

    def _t_disp(tid):
        t = team_map.get(tid)
        return (t.display_name or t.name or f"Team {tid}") if t else f"Team {tid}"

    # Group matches by event_id, then by pool (derived from match_code)
    from collections import defaultdict

    matches_by_event_pool: Dict[tuple, List[Match]] = defaultdict(list)
    for m in all_rr:
        pool = rr_pool_code_for_match(m.match_code)
        matches_by_event_pool[(m.event_id, pool)].append(m)

    standings_events: List[StandingsEvent] = []

    for (eid, pool), matches in sorted(matches_by_event_pool.items(), key=lambda item: (item[0][0], item[0][1] or "")):
        ev = event_map.get(eid)
        ev_name = ev.name if ev else "Unknown"
        if pool == "FUN":
            div_name = "Fun Match"
        elif pool == "POOLC" and any("LOSS_" in (m.match_code or "").upper() for m in matches):
            div_name = "Pool C"
        else:
            div_name = _POOL_LABELS.get(pool) if pool else None

        from app.services.rr_standings import build_pool_standings

        built = build_pool_standings(matches, _t_disp)
        sorted_rows = built.sorted_rows
        warnings = built.warnings

        label_suffix = f" — {div_name}" if div_name else ""
        standings_events.append(
            StandingsEvent(
                event_id=eid,
                event_name=f"{ev_name}{label_suffix}",
                division_name=div_name,
                rows=[
                    StandingsRow(
                        team_id=tid,
                        team_display=_t_disp(tid),
                        rank=idx + 1,
                        set_diff=(r["sets_won"] - r["sets_lost"]),
                        game_diff=(r["games_won"] - r["games_lost"]),
                        rank_explanation=(
                            f"W:{r['wins']} | "
                            f"SetsLost:{r['sets_lost']} | "
                            f"GameDiff:{(r['games_won'] - r['games_lost']):+d}"
                        ),
                        **r,
                    )
                    for idx, (tid, r) in enumerate(sorted_rows)
                ],
                warnings=warnings,
            )
        )

    standings_events.sort(key=lambda e: (e.event_name, e.division_name or ""))

    return StandingsResponse(
        tournament_id=tournament_id,
        version_id=version_id,
        events=standings_events,
    )


# ── Bulk Status Models ───────────────────────────────────────────────────


class BulkPauseRequest(BaseModel):
    version_id: int


class BulkDelayRequest(BaseModel):
    version_id: int
    after_time: str  # "HH:MM" 24h format
    day_index: Optional[int] = None


class BulkStatusResponse(BaseModel):
    updated_count: int
    updated_match_numbers: List[int]


# ── Desk Teams ───────────────────────────────────────────────────────────


class DeskTeamItem(BaseModel):
    team_id: int
    event_id: int
    event_name: str
    seed: Optional[int] = None
    name: str
    display_name: Optional[str] = None
    rating: Optional[float] = None
    player1_cellphone: Optional[str] = None
    player1_email: Optional[str] = None
    player2_cellphone: Optional[str] = None
    player2_email: Optional[str] = None
    player1_id: Optional[int] = None
    player1_name: Optional[str] = None
    player2_id: Optional[int] = None
    player2_name: Optional[str] = None
    player1_sms_consent: Optional[str] = None
    player2_sms_consent: Optional[str] = None
    is_defaulted: bool = False
    notes: Optional[str] = None


class MergeDuplicateTeamsResponse(BaseModel):
    groups_merged: int
    teams_removed: int
    matches_relinked: int
    checkins_relinked: int
    player_links_relinked: int
    avoid_edges_relinked: int
    sms_logs_relinked: int


def _merge_duplicate_teams(session: Session, tournament_id: int) -> MergeDuplicateTeamsResponse:
    from app.models.sms_log import SmsLog
    from app.models.team_avoid_edge import TeamAvoidEdge
    from app.services.team_photos import relink_photos_for_team_merge

    events = session.exec(select(Event).where(Event.tournament_id == tournament_id)).all()
    event_ids = [e.id for e in events]
    if not event_ids:
        return MergeDuplicateTeamsResponse(
            groups_merged=0,
            teams_removed=0,
            matches_relinked=0,
            checkins_relinked=0,
            player_links_relinked=0,
            avoid_edges_relinked=0,
            sms_logs_relinked=0,
        )

    teams = session.exec(select(Team).where(Team.event_id.in_(event_ids))).all()
    teams_by_event: Dict[int, List[Team]] = {}
    for team in teams:
        teams_by_event.setdefault(team.event_id, []).append(team)

    groups_merged = 0
    teams_removed = 0
    matches_relinked = 0
    checkins_relinked = 0
    player_links_relinked = 0
    avoid_edges_relinked = 0
    sms_logs_relinked = 0

    def _prefer_team_value(current: Optional[Any], candidate: Optional[Any]) -> Optional[Any]:
        if current not in (None, ""):
            return current
        return candidate if candidate not in (None, "") else current

    for event_id, event_teams in teams_by_event.items():
        if len(event_teams) < 2:
            continue

        parent: Dict[int, int] = {team.id: team.id for team in event_teams if team.id is not None}

        def _find(team_id: int) -> int:
            while parent[team_id] != team_id:
                parent[team_id] = parent[parent[team_id]]
                team_id = parent[team_id]
            return team_id

        def _union(team_a_id: int, team_b_id: int) -> None:
            root_a = _find(team_a_id)
            root_b = _find(team_b_id)
            if root_a == root_b:
                return
            keep = min(root_a, root_b)
            drop = max(root_a, root_b)
            parent[drop] = keep

        seen_name: Dict[str, int] = {}
        seen_seed: Dict[int, int] = {}
        for team in sorted(event_teams, key=lambda t: t.id or 0):
            if team.id is None:
                continue
            name_candidates = {
                _normalize_lookup_name(team.name),
                _normalize_lookup_name(_strip_clone_suffix(team.name)),
                _normalize_lookup_name(team.display_name),
                _normalize_lookup_name(_strip_clone_suffix(team.display_name)),
            }
            for normalized_name in {name for name in name_candidates if name}:
                previous = seen_name.get(normalized_name)
                if previous is not None:
                    _union(previous, team.id)
                else:
                    seen_name[normalized_name] = team.id
            if team.seed is not None:
                previous_seed = seen_seed.get(team.seed)
                if previous_seed is not None:
                    _union(previous_seed, team.id)
                else:
                    seen_seed[team.seed] = team.id

        components: Dict[int, List[Team]] = {}
        for team in event_teams:
            if team.id is None:
                continue
            components.setdefault(_find(team.id), []).append(team)

        for component in components.values():
            if len(component) < 2:
                continue

            component_sorted = sorted(component, key=lambda t: t.id or 0)
            canonical = component_sorted[0]
            duplicates = component_sorted[1:]
            duplicate_ids = [team.id for team in duplicates if team.id is not None]
            if not duplicate_ids or canonical.id is None:
                continue

            groups_merged += 1

            for duplicate in duplicates:
                canonical.seed = _prefer_team_value(canonical.seed, duplicate.seed)
                canonical.display_name = _prefer_team_value(canonical.display_name, duplicate.display_name)
                canonical.rating = _prefer_team_value(canonical.rating, duplicate.rating)
                canonical.player1_cellphone = _prefer_team_value(
                    canonical.player1_cellphone, duplicate.player1_cellphone
                )
                canonical.player1_email = _prefer_team_value(canonical.player1_email, duplicate.player1_email)
                canonical.player2_cellphone = _prefer_team_value(
                    canonical.player2_cellphone, duplicate.player2_cellphone
                )
                canonical.player2_email = _prefer_team_value(canonical.player2_email, duplicate.player2_email)
                canonical.p1_cell = _prefer_team_value(canonical.p1_cell, duplicate.p1_cell)
                canonical.p1_email = _prefer_team_value(canonical.p1_email, duplicate.p1_email)
                canonical.p2_cell = _prefer_team_value(canonical.p2_cell, duplicate.p2_cell)
                canonical.p2_email = _prefer_team_value(canonical.p2_email, duplicate.p2_email)
                canonical.notes = _prefer_team_value(canonical.notes, duplicate.notes)
                canonical.is_defaulted = canonical.is_defaulted or duplicate.is_defaulted
            session.add(canonical)

            affected_matches = session.exec(
                select(Match).where(
                    Match.event_id == event_id,
                    or_(
                        Match.team_a_id.in_(duplicate_ids),
                        Match.team_b_id.in_(duplicate_ids),
                        Match.winner_team_id.in_(duplicate_ids),
                    ),
                )
            ).all()
            for match in affected_matches:
                if match.team_a_id in duplicate_ids:
                    match.team_a_id = canonical.id
                    matches_relinked += 1
                if match.team_b_id in duplicate_ids:
                    match.team_b_id = canonical.id
                    matches_relinked += 1
                if match.winner_team_id in duplicate_ids:
                    match.winner_team_id = canonical.id
                    matches_relinked += 1
                session.add(match)

            match_checkins = session.exec(
                select(MatchCheckIn).where(
                    MatchCheckIn.tournament_id == tournament_id,
                    MatchCheckIn.team_id.in_(duplicate_ids),
                )
            ).all()
            for checkin in match_checkins:
                checkin.team_id = canonical.id
                checkins_relinked += 1
                session.add(checkin)

            player_checkins = session.exec(
                select(MatchPlayerCheckIn).where(
                    MatchPlayerCheckIn.tournament_id == tournament_id,
                    MatchPlayerCheckIn.team_id.in_(duplicate_ids),
                )
            ).all()
            for checkin in player_checkins:
                checkin.team_id = canonical.id
                checkins_relinked += 1
                session.add(checkin)

            sms_logs = session.exec(
                select(SmsLog).where(
                    SmsLog.tournament_id == tournament_id,
                    SmsLog.team_id.in_(duplicate_ids),
                )
            ).all()
            for log in sms_logs:
                log.team_id = canonical.id
                sms_logs_relinked += 1
                session.add(log)

            canonical_links = session.exec(select(TeamPlayer).where(TeamPlayer.team_id == canonical.id)).all()
            canonical_links_by_player = {link.player_id: link for link in canonical_links}
            duplicate_links = session.exec(select(TeamPlayer).where(TeamPlayer.team_id.in_(duplicate_ids))).all()
            for link in duplicate_links:
                existing = canonical_links_by_player.get(link.player_id)
                if existing:
                    existing.lineup_slot = _prefer_team_value(existing.lineup_slot, link.lineup_slot)
                    existing.role = _prefer_team_value(existing.role, link.role)
                    existing.is_primary_contact = existing.is_primary_contact or link.is_primary_contact
                    session.add(existing)
                    session.delete(link)
                    player_links_relinked += 1
                    continue
                link.team_id = canonical.id
                canonical_links_by_player[link.player_id] = link
                player_links_relinked += 1
                session.add(link)

            affected_edges = session.exec(
                select(TeamAvoidEdge).where(
                    TeamAvoidEdge.event_id == event_id,
                    or_(
                        TeamAvoidEdge.team_id_a.in_(duplicate_ids),
                        TeamAvoidEdge.team_id_b.in_(duplicate_ids),
                    ),
                )
            ).all()
            for edge in affected_edges:
                new_a = canonical.id if edge.team_id_a in duplicate_ids else edge.team_id_a
                new_b = canonical.id if edge.team_id_b in duplicate_ids else edge.team_id_b
                if new_a == new_b:
                    session.delete(edge)
                    avoid_edges_relinked += 1
                    continue
                ordered_a = min(new_a, new_b)
                ordered_b = max(new_a, new_b)
                existing_edge = session.exec(
                    select(TeamAvoidEdge).where(
                        TeamAvoidEdge.event_id == event_id,
                        TeamAvoidEdge.team_id_a == ordered_a,
                        TeamAvoidEdge.team_id_b == ordered_b,
                        TeamAvoidEdge.id != edge.id,
                    )
                ).first()
                if existing_edge:
                    session.delete(edge)
                    avoid_edges_relinked += 1
                    continue
                if edge.team_id_a != ordered_a or edge.team_id_b != ordered_b:
                    edge.team_id_a = ordered_a
                    edge.team_id_b = ordered_b
                    avoid_edges_relinked += 1
                    session.add(edge)

            relink_photos_for_team_merge(
                session,
                canonical.id,
                [duplicate.id for duplicate in duplicates if duplicate.id is not None],
            )
            session.flush()

            for duplicate in duplicates:
                session.delete(duplicate)
                teams_removed += 1

    from app.services.player_roster_sync import sync_player_links_for_tournament

    sync_player_links_for_tournament(session, tournament_id)
    session.commit()
    return MergeDuplicateTeamsResponse(
        groups_merged=groups_merged,
        teams_removed=teams_removed,
        matches_relinked=matches_relinked,
        checkins_relinked=checkins_relinked,
        player_links_relinked=player_links_relinked,
        avoid_edges_relinked=avoid_edges_relinked,
        sms_logs_relinked=sms_logs_relinked,
    )


def _contiguous_event_seeds(teams: list, events_with_matches: set) -> dict:
    """Fill skipped seed numbers for teams that are actually in a drawn event.

    A withdrawn team clears a number, and the team that took that spot can be
    left blank. Existing seeds stay as they are. The blank rows receive the
    skipped numbers, highest rating first.
    """
    grouped: dict = {}
    for team in teams:
        grouped.setdefault(team.event_id, []).append(team)
    assigned: dict = {}
    for event_id, group in grouped.items():
        if event_id not in events_with_matches:
            for team in group:
                assigned[team.id] = team.seed
            continue
        used = {team.seed for team in group if team.seed is not None}
        blanks = sorted(
            (team for team in group if team.seed is None),
            key=lambda team: (team.rating is None, -(team.rating or 0), team.id or 0),
        )
        cursor = 1
        for team in blanks:
            while cursor in used:
                cursor += 1
            assigned[team.id] = cursor
            used.add(cursor)
            cursor += 1
        for team in group:
            if team.seed is not None:
                assigned[team.id] = team.seed
    return assigned


@router.get(
    "/desk/tournaments/{tournament_id}/teams",
    response_model=List[DeskTeamItem],
)
def get_desk_teams(
    tournament_id: int,
    include_inactive: bool = Query(False),
    session: Session = Depends(get_session),
):
    """List teams for this tournament. Inactive/withdrawn teams are omitted unless requested."""
    from app.models.event import Event

    events = session.exec(select(Event).where(Event.tournament_id == tournament_id)).all()
    event_map = {e.id: e.name for e in events}
    event_ids = list(event_map.keys())
    if not event_ids:
        return []

    from app.services.player_roster_sync import restore_team_phones_from_slot_emails

    if restore_team_phones_from_slot_emails(session, tournament_id):
        session.commit()
    from app.services.active_roster import visible_roster_teams

    teams = session.exec(select(Team).where(Team.event_id.in_(event_ids))).all()
    from app.models.match import Match

    matches = session.exec(select(Match).where(Match.event_id.in_(event_ids))).all()
    events_with_matches = {match.event_id for match in matches}
    if not include_inactive:
        draw_sizes = {event.id: event.team_count for event in events if event.team_count}
        teams = visible_roster_teams(teams, matches, draw_sizes)
    display_seed = _contiguous_event_seeds(teams, events_with_matches)
    team_ids = [t.id for t in teams if t.id is not None]
    links = (
        session.exec(select(TeamPlayer).where(TeamPlayer.team_id.in_(team_ids))).all()  # type: ignore[attr-defined]
        if team_ids
        else []
    )
    linked_players = (
        session.exec(select(Player).where(Player.id.in_([link.player_id for link in links]))).all()  # type: ignore[attr-defined]
        if links
        else []
    )
    linked_player_map = {player.id: player for player in linked_players if player.id is not None}
    links_by_team: Dict[int, List[TeamPlayer]] = {}
    for link in links:
        links_by_team.setdefault(link.team_id, []).append(link)

    def roster_slot(team: Team, slot: int):
        from app.services.player_roster_sync import slot_for_player_on_team

        for link in links_by_team.get(team.id or -1, []):
            player = linked_player_map.get(link.player_id)
            if slot_for_player_on_team(team, player, link.lineup_slot) == slot and player is not None:
                return player.id, player.full_name, player.sms_consent_status
        return None, None, None

    items = []
    for t in sorted(teams, key=lambda t: (event_map.get(t.event_id, ""), display_seed.get(t.id) or 9999, t.id)):
        player1_id, player1_name, player1_consent = roster_slot(t, 1)
        player2_id, player2_name, player2_consent = roster_slot(t, 2)
        items.append(
            DeskTeamItem(
                team_id=t.id,
                event_id=t.event_id,
                event_name=event_map.get(t.event_id, ""),
                seed=display_seed.get(t.id, t.seed),
                name=t.name,
                display_name=t.display_name,
                rating=t.rating,
                player1_cellphone=t.player1_cellphone or t.p1_cell,
                player1_email=t.player1_email or t.p1_email,
                player2_cellphone=t.player2_cellphone or t.p2_cell,
                player2_email=t.player2_email or t.p2_email,
                player1_id=player1_id,
                player1_name=player1_name,
                player2_id=player2_id,
                player2_name=player2_name,
                player1_sms_consent=player1_consent,
                player2_sms_consent=player2_consent,
                is_defaulted=t.is_defaulted if t.is_defaulted else False,
                notes=t.notes,
            )
        )
    return items


@router.post(
    "/desk/tournaments/{tournament_id}/teams/merge-duplicates",
    response_model=MergeDuplicateTeamsResponse,
)
def merge_duplicate_desk_teams(
    tournament_id: int,
    session: Session = Depends(get_session),
):
    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(404, "Tournament not found")
    return _merge_duplicate_teams(session, tournament_id)


class DefaultWeekendRequest(BaseModel):
    version_id: int


class DefaultWeekendResponse(BaseModel):
    team_id: int
    team_name: str
    matches_defaulted: int
    match_ids: List[int]


@router.post(
    "/desk/tournaments/{tournament_id}/teams/{team_id}/default-weekend",
    response_model=DefaultWeekendResponse,
)
def default_team_weekend(
    tournament_id: int,
    team_id: int,
    payload: DefaultWeekendRequest,
    session: Session = Depends(get_session),
):
    """Mark a team as defaulted and auto-default all their remaining matches."""

    team = session.get(Team, team_id)
    if not team:
        raise HTTPException(404, "Team not found")

    team.is_defaulted = True
    session.add(team)

    version = session.get(ScheduleVersion, payload.version_id)
    if not version or version.tournament_id != tournament_id:
        raise HTTPException(404, "Schedule version not found")

    all_matches = session.exec(select(Match).where(Match.schedule_version_id == payload.version_id)).all()

    defaulted_ids: List[int] = []

    def _default_match(m: Match) -> bool:
        """Default a single match where the defaulted team plays. Returns True if defaulted."""
        if m.runtime_status == "FINAL":
            return False
        if m.runtime_status == "IN_PROGRESS":
            return False
        if m.match_type == "WF":
            return False

        opponent_id = None
        if m.team_a_id == team_id and m.team_b_id:
            opponent_id = m.team_b_id
        elif m.team_b_id == team_id and m.team_a_id:
            opponent_id = m.team_a_id
        else:
            return False

        from app.services.score_parser import default_score_for_match_type

        actual_score = default_score_for_match_type(m.match_type, m.match_code)

        m.runtime_status = "FINAL"
        m.winner_team_id = opponent_id
        m.completed_at = datetime.utcnow()
        m.score_json = {"display": "DEFAULT", "actual": actual_score, "entry": "winner"}
        session.add(m)
        return True

    # First pass: default all matches where both teams are assigned
    for m in all_matches:
        if m.team_a_id == team_id or m.team_b_id == team_id:
            if _default_match(m):
                defaulted_ids.append(m.id)

    session.commit()

    # Run advancement for each defaulted match (may cascade into new matches)
    for mid in list(defaulted_ids):
        apply_advancement_with_details(session, mid)

    # Second pass: check if advancement placed the defaulted team into new matches
    refreshed = session.exec(select(Match).where(Match.schedule_version_id == payload.version_id)).all()
    for m in refreshed:
        if m.id in defaulted_ids:
            continue
        if m.runtime_status == "FINAL":
            continue
        if m.team_a_id == team_id or m.team_b_id == team_id:
            if _default_match(m):
                defaulted_ids.append(m.id)
                session.commit()
                apply_advancement_with_details(session, m.id)

    return DefaultWeekendResponse(
        team_id=team_id,
        team_name=team.display_name or team.name,
        matches_defaulted=len(defaulted_ids),
        match_ids=defaulted_ids,
    )


# ── Court State Models ───────────────────────────────────────────────────


class CourtStateItem(BaseModel):
    court_label: str
    is_closed: bool
    note: Optional[str] = None
    updated_at: Optional[str] = None


class CourtStatePatchRequest(BaseModel):
    is_closed: Optional[bool] = None
    note: Optional[str] = None


# ── Bulk Endpoints ───────────────────────────────────────────────────────


@router.post(
    "/desk/tournaments/{tournament_id}/bulk/pause-in-progress",
    response_model=BulkStatusResponse,
)
def bulk_pause_in_progress(
    tournament_id: int,
    payload: BulkPauseRequest,
    session: Session = Depends(get_session),
):
    """Pause all IN_PROGRESS matches in the given DRAFT version."""
    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")

    version = session.get(ScheduleVersion, payload.version_id)
    if not version or version.tournament_id != tournament_id:
        raise HTTPException(status_code=404, detail="Schedule version not found")
    if version.status != "draft":
        raise HTTPException(status_code=400, detail="Bulk pause only allowed on DRAFT versions")

    matches = session.exec(
        select(Match).where(
            Match.schedule_version_id == payload.version_id,
            Match.tournament_id == tournament_id,
        )
    ).all()

    updated_ids: List[int] = []
    for m in matches:
        if (m.runtime_status or "SCHEDULED").upper() == "IN_PROGRESS":
            m.runtime_status = "PAUSED"
            session.add(m)
            updated_ids.append(m.id)

    session.commit()
    return BulkStatusResponse(updated_count=len(updated_ids), updated_match_numbers=updated_ids)


@router.post(
    "/desk/tournaments/{tournament_id}/bulk/delay-after",
    response_model=BulkStatusResponse,
)
def bulk_delay_after(
    tournament_id: int,
    payload: BulkDelayRequest,
    session: Session = Depends(get_session),
):
    """Set all SCHEDULED matches after a given time to DELAYED."""
    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")

    version = session.get(ScheduleVersion, payload.version_id)
    if not version or version.tournament_id != tournament_id:
        raise HTTPException(status_code=404, detail="Schedule version not found")
    if version.status != "draft":
        raise HTTPException(status_code=400, detail="Bulk delay only allowed on DRAFT versions")

    # Parse threshold time
    try:
        parts = payload.after_time.split(":")
        threshold_minutes = int(parts[0]) * 60 + int(parts[1])
    except (ValueError, IndexError):
        raise HTTPException(status_code=400, detail="after_time must be in HH:MM format")

    matches = session.exec(
        select(Match).where(
            Match.schedule_version_id == payload.version_id,
            Match.tournament_id == tournament_id,
        )
    ).all()
    match_ids = [m.id for m in matches]

    assignments = (
        session.exec(
            select(MatchAssignment).where(
                MatchAssignment.schedule_version_id == payload.version_id,
                MatchAssignment.match_id.in_(match_ids),
            )
        ).all()
        if match_ids
        else []
    )
    assignment_map = {a.match_id: a for a in assignments}

    slot_ids = list({a.slot_id for a in assignments})
    slots = session.exec(select(ScheduleSlot).where(ScheduleSlot.id.in_(slot_ids))).all() if slot_ids else []
    slot_map = {s.id: s for s in slots}

    updated_ids: List[int] = []
    for m in matches:
        if (m.runtime_status or "SCHEDULED").upper() != "SCHEDULED":
            continue

        a = assignment_map.get(m.id)
        if not a:
            continue
        slot = slot_map.get(a.slot_id)
        if not slot or slot.start_time is None:
            continue

        # Day filter
        if payload.day_index is not None:
            day_offset = (slot.day_date - tournament.start_date).days + 1
            if day_offset != payload.day_index:
                continue

        st = slot.start_time
        if isinstance(st, str):
            sp = st.split(":")
            slot_minutes = int(sp[0]) * 60 + (int(sp[1]) if len(sp) > 1 else 0)
        else:
            slot_minutes = st.hour * 60 + st.minute

        if slot_minutes >= threshold_minutes:
            m.runtime_status = "DELAYED"
            session.add(m)
            updated_ids.append(m.id)

    session.commit()
    return BulkStatusResponse(updated_count=len(updated_ids), updated_match_numbers=updated_ids)


@router.post(
    "/desk/tournaments/{tournament_id}/bulk/resume-paused",
    response_model=BulkStatusResponse,
)
def bulk_resume_paused(
    tournament_id: int,
    payload: BulkPauseRequest,
    session: Session = Depends(get_session),
):
    """Resume all PAUSED matches back to IN_PROGRESS."""
    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")

    version = session.get(ScheduleVersion, payload.version_id)
    if not version or version.tournament_id != tournament_id:
        raise HTTPException(status_code=404, detail="Schedule version not found")
    if version.status != "draft":
        raise HTTPException(status_code=400, detail="Bulk resume only allowed on DRAFT versions")

    matches = session.exec(
        select(Match).where(
            Match.schedule_version_id == payload.version_id,
            Match.tournament_id == tournament_id,
        )
    ).all()

    updated_ids: List[int] = []
    for m in matches:
        if (m.runtime_status or "SCHEDULED").upper() == "PAUSED":
            m.runtime_status = "IN_PROGRESS"
            session.add(m)
            updated_ids.append(m.id)

    session.commit()
    return BulkStatusResponse(updated_count=len(updated_ids), updated_match_numbers=updated_ids)


@router.post(
    "/desk/tournaments/{tournament_id}/bulk/undelay",
    response_model=BulkStatusResponse,
)
def bulk_undelay(
    tournament_id: int,
    payload: BulkPauseRequest,
    session: Session = Depends(get_session),
):
    """Set all DELAYED matches back to SCHEDULED."""
    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")

    version = session.get(ScheduleVersion, payload.version_id)
    if not version or version.tournament_id != tournament_id:
        raise HTTPException(status_code=404, detail="Schedule version not found")
    if version.status != "draft":
        raise HTTPException(status_code=400, detail="Bulk un-delay only allowed on DRAFT versions")

    matches = session.exec(
        select(Match).where(
            Match.schedule_version_id == payload.version_id,
            Match.tournament_id == tournament_id,
        )
    ).all()

    updated_ids: List[int] = []
    for m in matches:
        if (m.runtime_status or "SCHEDULED").upper() == "DELAYED":
            m.runtime_status = "SCHEDULED"
            session.add(m)
            updated_ids.append(m.id)

    session.commit()
    return BulkStatusResponse(updated_count=len(updated_ids), updated_match_numbers=updated_ids)


# ── Court State Endpoints ────────────────────────────────────────────────


@router.get(
    "/desk/tournaments/{tournament_id}/courts/state",
    response_model=List[CourtStateItem],
)
def get_court_states(
    tournament_id: int,
    session: Session = Depends(get_session),
):
    """Return court open/closed state and notes for all courts with known state."""
    from app.models.court_state import TournamentCourtState

    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")

    states = session.exec(select(TournamentCourtState).where(TournamentCourtState.tournament_id == tournament_id)).all()

    return [
        CourtStateItem(
            court_label=s.court_label,
            is_closed=s.is_closed,
            note=s.note,
            updated_at=s.updated_at.isoformat() if s.updated_at else None,
        )
        for s in sorted(states, key=lambda x: x.court_label)
    ]


@router.patch(
    "/desk/tournaments/{tournament_id}/courts/{court_label}/state",
    response_model=CourtStateItem,
)
def patch_court_state(
    tournament_id: int,
    court_label: str,
    payload: CourtStatePatchRequest,
    session: Session = Depends(get_session),
):
    """Upsert court open/closed state and note."""
    from app.models.court_state import TournamentCourtState

    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")

    if payload.is_closed is None and payload.note is None:
        raise HTTPException(status_code=400, detail="Provide is_closed and/or note")

    if payload.note is not None and len(payload.note) > 280:
        raise HTTPException(status_code=400, detail="Note too long (max 280 chars)")

    existing = session.exec(
        select(TournamentCourtState).where(
            TournamentCourtState.tournament_id == tournament_id,
            TournamentCourtState.court_label == court_label,
        )
    ).first()

    if existing:
        if payload.is_closed is not None:
            existing.is_closed = payload.is_closed
        if payload.note is not None:
            existing.note = payload.note
        existing.updated_at = datetime.utcnow()
        session.add(existing)
    else:
        existing = TournamentCourtState(
            tournament_id=tournament_id,
            court_label=court_label,
            is_closed=payload.is_closed if payload.is_closed is not None else False,
            note=payload.note,
            updated_at=datetime.utcnow(),
        )
        session.add(existing)

    session.commit()
    session.refresh(existing)
    drafts = session.exec(
        select(ScheduleVersion).where(
            ScheduleVersion.tournament_id == tournament_id,
            ScheduleVersion.status == "draft",
        )
    ).all()
    draft = max(drafts, key=lambda row: row.id or 0) if drafts else None
    if draft is not None:
        _progress_started_days(session, tournament, draft)

    return CourtStateItem(
        court_label=existing.court_label,
        is_closed=existing.is_closed,
        note=existing.note,
        updated_at=existing.updated_at.isoformat() if existing.updated_at else None,
    )


class DashboardDayRequest(BaseModel):
    version_id: int
    day_date: str


class DashboardPauseRequest(BaseModel):
    version_id: int
    day_date: str
    paused: bool


class DashboardActivateRequest(BaseModel):
    version_id: int
    allow_early: bool = False
    allow_skip_earlier: bool = False


def _draft_version_or_400(session: Session, tournament_id: int, version_id: int) -> tuple[Tournament, ScheduleVersion]:
    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")
    version = session.get(ScheduleVersion, version_id)
    if not version or version.tournament_id != tournament_id:
        raise HTTPException(status_code=404, detail="Schedule version not found")
    if version.status != "draft":
        raise HTTPException(status_code=400, detail="Dashboard changes are only allowed on a draft")
    return tournament, version


@router.post("/desk/tournaments/{tournament_id}/dashboard/start-day", response_model=DashboardDayState)
def start_dashboard_day(
    tournament_id: int,
    payload: DashboardDayRequest,
    session: Session = Depends(get_session),
):
    from app.services.dashboard_progression import start_day

    tournament, version = _draft_version_or_400(session, tournament_id, payload.version_id)
    _ensure_desk_day_run_table(session.get_bind())
    try:
        day = date.fromisoformat(payload.day_date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="day_date must be YYYY-MM-DD") from exc
    run = start_day(session, tournament, version, day)
    session.commit()
    _bump_desk_snapshot()
    return _dashboard_day_state(run)


def _dashboard_day_state(run) -> DashboardDayState:
    from app.services.dashboard_progression import clock_reading

    simulated, measured_at = clock_reading(run)
    return DashboardDayState(
        day_date=run.day_date.isoformat(),
        started=True,
        paused=bool(run.paused),
        started_at=run.started_at.isoformat() if run.started_at else None,
        simulated_at=simulated.isoformat() if hasattr(simulated, "isoformat") else None,
        clock_frozen=bool(getattr(run, "clock_frozen", False)),
        server_now=measured_at.isoformat() + "Z",
    )


@router.post("/desk/tournaments/{tournament_id}/dashboard/pause", response_model=DashboardDayState)
def pause_dashboard_day(
    tournament_id: int,
    payload: DashboardPauseRequest,
    session: Session = Depends(get_session),
):
    from app.services.dashboard_progression import set_paused

    tournament, version = _draft_version_or_400(session, tournament_id, payload.version_id)
    try:
        day = date.fromisoformat(payload.day_date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="day_date must be YYYY-MM-DD") from exc
    try:
        run = set_paused(session, tournament, version, day, payload.paused)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    session.commit()
    _bump_desk_snapshot()
    return _dashboard_day_state(run)


class DashboardClockRequest(BaseModel):
    version_id: int
    day_date: str
    clock_time: Optional[str] = None
    advance_minutes: Optional[int] = None
    frozen: Optional[bool] = None


@router.post("/desk/tournaments/{tournament_id}/dashboard/test-clock", response_model=DashboardDayState)
def set_dashboard_test_clock(
    tournament_id: int,
    payload: DashboardClockRequest,
    session: Session = Depends(get_session),
):
    from datetime import time as time_of_day

    from app.services.dashboard_progression import set_test_clock

    tournament, version = _draft_version_or_400(session, tournament_id, payload.version_id)
    try:
        day = date.fromisoformat(payload.day_date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="day_date must be YYYY-MM-DD") from exc
    clock = None
    if payload.clock_time:
        try:
            hour, minute = payload.clock_time.split(":")[:2]
            clock = time_of_day(int(hour), int(minute))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="clock_time must be HH:MM") from exc
    try:
        run = set_test_clock(
            session,
            tournament,
            version,
            day,
            clock,
            advance_minutes=payload.advance_minutes,
            frozen=payload.frozen,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    session.commit()
    _bump_desk_snapshot()
    return _dashboard_day_state(run)


class SimulateSlotRequest(BaseModel):
    version_id: int
    day_date: str
    slot_time: str


def _simulation_http(exc: ValueError) -> HTTPException:
    message = str(exc)
    if "only available" in message:
        return HTTPException(status_code=403, detail=message)
    if "already running" in message:
        return HTTPException(status_code=409, detail=message)
    return HTTPException(status_code=400, detail=message)


@router.get("/desk/tournaments/{tournament_id}/simulate-results")
def list_simulation_slots(
    tournament_id: int,
    version_id: int,
    day_date: str,
    session: Session = Depends(get_session),
):
    from app.services.result_simulator import slot_board

    tournament, version = _draft_version_or_400(session, tournament_id, version_id)
    try:
        day = date.fromisoformat(day_date)
        return slot_board(session, tournament, version, day)
    except ValueError as exc:
        raise _simulation_http(exc) from exc


@router.post("/desk/tournaments/{tournament_id}/simulate-results")
def simulate_results(
    tournament_id: int,
    payload: SimulateSlotRequest,
    session: Session = Depends(get_session),
):
    from app.services.result_simulator import simulate_time_slot

    tournament, version = _draft_version_or_400(session, tournament_id, payload.version_id)
    try:
        day = date.fromisoformat(payload.day_date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="day_date must be YYYY-MM-DD") from exc
    try:
        result = simulate_time_slot(session, tournament, version, day, payload.slot_time)
    except ValueError as exc:
        raise _simulation_http(exc) from exc
    _bump_desk_snapshot()
    return result


@router.post("/desk/tournaments/{tournament_id}/simulate-results/advance")
def advance_simulation_slot(
    tournament_id: int,
    payload: SimulateSlotRequest,
    session: Session = Depends(get_session),
):
    from app.services.result_simulator import advance_to_next_slot

    tournament, version = _draft_version_or_400(session, tournament_id, payload.version_id)
    try:
        day = date.fromisoformat(payload.day_date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="day_date must be YYYY-MM-DD") from exc
    try:
        result = advance_to_next_slot(session, tournament, version, day, payload.slot_time)
    except ValueError as exc:
        raise _simulation_http(exc) from exc
    _bump_desk_snapshot()
    return result


class TrophyDistributionRequest(BaseModel):
    version_id: int
    award_key: str
    team_id: Optional[int] = None


@router.get("/desk/tournaments/{tournament_id}/trophies")
def list_trophies(
    tournament_id: int,
    version_id: int,
    session: Session = Depends(get_session),
):
    from app.services.trophy import trophy_board

    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")
    version = session.get(ScheduleVersion, version_id)
    if not version or version.tournament_id != tournament_id:
        raise HTTPException(status_code=404, detail="Schedule version not found")
    matches = session.exec(select(Match).where(Match.schedule_version_id == version.id)).all()
    return trophy_board(session, tournament_id, matches)


@router.post("/desk/tournaments/{tournament_id}/trophies")
def distribute_trophy(
    tournament_id: int,
    payload: TrophyDistributionRequest,
    session: Session = Depends(get_session),
):
    from app.services.trophy import mark_distributed

    if payload.team_id is None:
        raise HTTPException(status_code=400, detail="team_id is required")
    tournament, version = _draft_version_or_400(session, tournament_id, payload.version_id)
    try:
        mark_distributed(session, tournament.id, version.id, payload.award_key, payload.team_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    _bump_desk_snapshot()
    return {"ok": True}


@router.post("/desk/tournaments/{tournament_id}/trophies/undo")
def undo_trophy(
    tournament_id: int,
    payload: TrophyDistributionRequest,
    session: Session = Depends(get_session),
):
    from app.services.trophy import undo_distribution

    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")
    undo_distribution(session, tournament_id, payload.award_key)
    _bump_desk_snapshot()
    return {"ok": True}


@router.post("/desk/tournaments/{tournament_id}/matches/{match_id}/dashboard/activate")
def activate_dashboard_match(
    tournament_id: int,
    match_id: int,
    payload: DashboardActivateRequest,
    session: Session = Depends(get_session),
):
    from app.services.dashboard_progression import staff_activate

    tournament, version = _draft_version_or_400(session, tournament_id, payload.version_id)
    match = session.get(Match, match_id)
    if not match or match.schedule_version_id != version.id:
        raise HTTPException(status_code=404, detail="Match not found")
    ok, detail = staff_activate(
        session,
        tournament,
        match,
        allow_early=payload.allow_early,
        allow_skip_earlier=payload.allow_skip_earlier,
    )
    if not ok:
        raise HTTPException(status_code=409, detail=detail)
    session.commit()
    _bump_desk_snapshot()
    return {"match_id": match.id, "status": match.runtime_status}


class CourtAvailabilityRequest(BaseModel):
    version_id: int
    day_date: str
    court_number: int
    scope: str = "slot"
    action: str = "open"
    start_time: Optional[str] = None
    end_time: Optional[str] = None


class CourtAvailabilityRestoreRequest(BaseModel):
    version_id: int
    day_date: str
    court_number: int


def _parse_hhmm(value: str) -> dt_time:
    parts = (value or "").strip().split(":")
    if len(parts) < 2 or not parts[0].isdigit() or not parts[1].isdigit():
        raise HTTPException(status_code=400, detail="Time must be HH:MM.")
    hour = int(parts[0])
    minute = int(parts[1])
    if hour > 23 or minute > 59:
        raise HTTPException(status_code=400, detail="Time must be HH:MM.")
    return dt_time(hour, minute)


@router.post("/desk/tournaments/{tournament_id}/court-availability")
def make_court_available(
    tournament_id: int,
    payload: CourtAvailabilityRequest,
    session: Session = Depends(get_session),
):
    """Open or close one court range without changing the original schedule.

    Scope "now" opens the selected court from the operational clock. It does
    not send texts and does not move matches that are already assigned.
    """
    from app.services.court_availability import (
        CourtAvailabilityConflict,
        close_court,
        open_court,
        set_operational_opening,
    )
    from app.services.dashboard_progression import operational_clock, progress_version_day

    tournament, version = _draft_version_or_400(session, tournament_id, payload.version_id)
    try:
        day = date.fromisoformat(payload.day_date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Day must be YYYY-MM-DD.") from exc
    court_slots = session.exec(
        select(ScheduleSlot).where(
            ScheduleSlot.schedule_version_id == version.id,
            ScheduleSlot.day_date == day,
            ScheduleSlot.court_number == payload.court_number,
        )
    ).all()
    scope = (payload.scope or "slot").strip().lower()
    day_ends = [slot.end_time for slot in court_slots if slot.end_time is not None]
    day_end = max(day_ends) if day_ends else dt_time(23, 59)
    if scope == "now":
        try:
            start = operational_clock(session, tournament, version, day)
            end = _parse_hhmm(payload.end_time) if payload.end_time else day_end
            set_operational_opening(
                session,
                tournament_id=tournament.id or tournament_id,
                version_id=version.id or payload.version_id,
                day=day,
                court_number=payload.court_number,
                start=start,
                end=end,
                day_end=day_end,
            )
            progress_version_day(session, tournament, version, day)
        except CourtAvailabilityConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        session.commit()
        _bump_desk_snapshot()
        return {
            "court_number": payload.court_number,
            "day_date": payload.day_date,
            "status": "available",
        }
    if not payload.start_time:
        raise HTTPException(status_code=400, detail="Time must be HH:MM.")
    start = _parse_hhmm(payload.start_time)
    if scope == "range":
        if not payload.end_time:
            raise HTTPException(status_code=400, detail="A time range needs an end time.")
        end = _parse_hhmm(payload.end_time)
    elif scope == "rest":
        ends = [
            slot.end_time
            for slot in court_slots
            if slot.end_time is not None and slot.start_time is not None and slot.start_time >= start
        ]
        end = max(ends) if ends else dt_time(23, 59)
    else:
        selected = next((slot for slot in court_slots if slot.start_time == start), None)
        if selected is None or selected.end_time is None:
            raise HTTPException(status_code=404, detail="That court time is not on the schedule.")
        end = selected.end_time
    action = (payload.action or "open").strip().lower()
    if action not in {"open", "close"}:
        raise HTTPException(status_code=400, detail="Availability action must be open or close.")
    try:
        if action == "close":
            close_court(
                session,
                tournament_id=tournament.id or tournament_id,
                version_id=version.id or payload.version_id,
                day=day,
                court_number=payload.court_number,
                start=start,
                end=end,
            )
        else:
            open_court(
                session,
                tournament_id=tournament.id or tournament_id,
                version_id=version.id or payload.version_id,
                day=day,
                court_number=payload.court_number,
                start=start,
                end=end,
            )
            progress_version_day(session, tournament, version, day)
    except CourtAvailabilityConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    session.commit()
    _bump_desk_snapshot()
    return {
        "court_number": payload.court_number,
        "day_date": payload.day_date,
        "status": "unavailable" if action == "close" else "available",
    }


@router.post("/desk/tournaments/{tournament_id}/court-availability/restore")
def restore_court_availability(
    tournament_id: int,
    payload: CourtAvailabilityRestoreRequest,
    session: Session = Depends(get_session),
):
    """Put one court back on its configured schedule when no live assignment depends on the override."""
    from app.services.court_availability import CourtAvailabilityConflict, restore_court

    _tournament, version = _draft_version_or_400(session, tournament_id, payload.version_id)
    try:
        day = date.fromisoformat(payload.day_date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Day must be YYYY-MM-DD.") from exc
    try:
        restore_court(
            session,
            version_id=version.id or payload.version_id,
            day=day,
            court_number=payload.court_number,
        )
    except CourtAvailabilityConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    session.commit()
    _bump_desk_snapshot()
    return {
        "court_number": payload.court_number,
        "day_date": payload.day_date,
        "status": "restored",
    }


# ── Match Move endpoint ──────────────────────────────────────────────────


class MoveMatchRequest(BaseModel):
    version_id: int
    target_slot_id: int


class MoveMatchResponse(BaseModel):
    success: bool
    match: DeskMatchItem
    warnings: List[str] = []


@router.patch(
    "/desk/tournaments/{tournament_id}/matches/{match_id}/move",
    response_model=MoveMatchResponse,
)
def move_match(
    tournament_id: int,
    match_id: int,
    payload: MoveMatchRequest,
    session: Session = Depends(get_session),
):
    """Move a match to a different slot (court/time). DRAFT only."""
    from app.utils.manual_assignment import (
        validate_slot_available,
    )

    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")

    version = session.get(ScheduleVersion, payload.version_id)
    if not version or version.tournament_id != tournament_id:
        raise HTTPException(status_code=404, detail="Schedule version not found")
    if version.status != "draft":
        raise HTTPException(status_code=400, detail="Moves only allowed on DRAFT versions")

    match = session.get(Match, match_id)
    if not match or match.schedule_version_id != payload.version_id:
        raise HTTPException(status_code=404, detail="Match not found in version")
    live_move = (match.runtime_status or "SCHEDULED").upper() in ("IN_PROGRESS", "PAUSED")

    target_slot = session.get(ScheduleSlot, payload.target_slot_id)
    if not target_slot or target_slot.schedule_version_id != payload.version_id:
        raise HTTPException(status_code=404, detail="Target slot not found in version")
    from app.services.court_availability import slot_effectively_active

    if not slot_effectively_active(session, target_slot):
        raise HTTPException(status_code=409, detail="That court is not available")

    available, reason = validate_slot_available(
        session,
        payload.target_slot_id,
        payload.version_id,
        exclude_match_id=match_id,
    )
    if not available:
        occupant = session.exec(
            select(MatchAssignment).where(
                MatchAssignment.schedule_version_id == payload.version_id,
                MatchAssignment.slot_id == payload.target_slot_id,
            )
        ).first()
        occupant_id = occupant.match_id if occupant else None
        raise HTTPException(
            status_code=409,
            detail={
                "message": reason,
                "occupant_match_id": occupant_id,
            },
        )

    # A neighboring window, such as a 9:00-10:30 slot beside 10:00, must not
    # stop a manual drop onto this empty cell. Exact occupancy is checked above.
    existing_assignment = session.exec(
        select(MatchAssignment).where(
            MatchAssignment.schedule_version_id == payload.version_id,
            MatchAssignment.match_id == match_id,
        )
    ).first()

    warnings: List[str] = []

    previous_slot_id = existing_assignment.slot_id if existing_assignment else None
    previous_slot = session.get(ScheduleSlot, previous_slot_id) if previous_slot_id else None

    try:
        validate_assignment_ownership(
            session,
            tournament_id=tournament_id,
            schedule_version_id=payload.version_id,
            match_id=match_id,
            slot_id=payload.target_slot_id,
        )
    except AssignmentOwnershipError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if existing_assignment:
        existing_assignment.slot_id = payload.target_slot_id
        existing_assignment.assigned_by = "DESK_MOVE"
        existing_assignment.assigned_at = datetime.utcnow()
        existing_assignment.locked = True
        session.add(existing_assignment)
    else:
        create_owned_assignment(
            session,
            tournament_id=tournament_id,
            schedule_version_id=payload.version_id,
            match_id=match_id,
            slot_id=payload.target_slot_id,
            assigned_by="DESK_MOVE",
            assigned_at=datetime.utcnow(),
            locked=True,
        )

    session.commit()
    _bump_desk_snapshot()
    session.refresh(match)
    if not live_move:
        _progress_started_days(session, tournament, version)

    try:
        automation = SmsAutomationEngine(session, tournament, payload.version_id)
        automation.handle_court_change(
            match=match,
            previous_slot_id=previous_slot_id,
            new_slot_id=payload.target_slot_id,
        )
    except Exception:
        logger.exception(
            "SMS automation court-change trigger failed for tournament=%s match=%s",
            tournament_id,
            match_id,
        )

    # A live move only changes the court. Leave the match playing and do not
    # fill the court it left, so staff can close that court afterward.
    if not live_move:
        try:
            reevaluate_match(session, tournament, match)
        except Exception:
            logger.exception(
                "preassigned reevaluate after move failed tournament=%s match=%s",
                tournament_id,
                match_id,
            )
    if not live_move and previous_slot is not None and (
        previous_slot.court_number != target_slot.court_number or previous_slot.day_date != target_slot.day_date
    ):
        try:
            dispatch_after_court_freed(
                session,
                tournament,
                version_id=payload.version_id,
                day_date=previous_slot.day_date,
                court_number=previous_slot.court_number,
            )
        except Exception:
            logger.exception(
                "preassigned dispatch after move (previous court) failed tournament=%s match=%s",
                tournament_id,
                match_id,
            )

    session.refresh(match)
    item = _match_to_desk_item(match, session, tournament)
    return MoveMatchResponse(success=True, match=item, warnings=warnings)


# ── WF_14 placement-day repair ───────────────────────────────────────────


class RepairPlacementDayRequest(BaseModel):
    version_id: int
    event_id: Optional[int] = None


class RepairPlacementDayResponse(BaseModel):
    success: bool
    moved: int
    needs_slot: int
    cleared_locks: int
    created: int = 0
    messages: List[str] = []


def _ensure_wf14_cross_placement_matches(
    session: Session,
    existing: List[Match],
    version_id: int,
) -> int:
    """Create any missing WF_14 Sunday cross-placement matches (C1/D1..C3/D3).

    Older/duplicated events may have been generated before the full set of
    ``CONS_PLACEMENT_PAIRINGS`` existed, leaving e.g. only CONS_SUN_01/02. We
    reconstruct the missing ones from an existing sibling so the whole Division
    III placement round is present. Returns the number created.
    """
    from app.services.wf_14_format import CONS_PLACEMENT_PAIRINGS

    if not existing:
        # Nothing to template from and no event context to safely create — skip.
        return 0

    template = existing[0]
    prefix = ""
    code = template.match_code or ""
    marker = "CONS_SUN_"
    if marker in code:
        prefix = code[: code.index(marker)]

    have_seq = set()
    for m in existing:
        c = (m.match_code or "").upper()
        if "CONS_SUN_" in c:
            try:
                have_seq.add(int(c.rsplit("_", 1)[1]))
            except (ValueError, IndexError):
                pass

    created = 0
    for idx, (slot_a, slot_b) in enumerate(CONS_PLACEMENT_PAIRINGS, start=1):
        if idx in have_seq:
            continue
        session.add(
            Match(
                tournament_id=template.tournament_id,
                event_id=template.event_id,
                schedule_version_id=version_id,
                match_code=f"{prefix}CONS_SUN_{idx:02d}",
                match_type="PLACEMENT",
                round_number=1,
                round_index=1,
                sequence_in_round=idx,
                placeholder_side_a=slot_a,
                placeholder_side_b=slot_b,
                placement_type="WF14_CONS_CROSS",
                duration_minutes=template.duration_minutes,
            )
        )
        created += 1
    return created


def _repair_wf14_placement_day(
    session: Session,
    version_id: int,
    event_id: Optional[int] = None,
) -> Dict[str, object]:
    """Backfill + place all WF_14 Division III cross-placement matches on the final day.

    Best-effort and side-effecting but does NOT commit (the caller commits). Safe
    to call from both the dedicated repair endpoint and the Split Pools flow.
    Never deletes an existing assignment (non-destructive).
    """
    result: Dict[str, object] = {
        "moved": 0,
        "needs_slot": 0,
        "cleared_locks": 0,
        "created": 0,
        "messages": [],
    }
    messages: List[str] = []

    slots = session.exec(
        select(ScheduleSlot).where(
            ScheduleSlot.schedule_version_id == version_id,
            ScheduleSlot.is_active,
        )
    ).all()
    last_day = max((s.day_date for s in slots if s.day_date is not None), default=None)

    q = select(Match).where(
        Match.schedule_version_id == version_id,
        Match.placement_type == "WF14_CONS_CROSS",
    )
    if event_id is not None:
        q = q.where(Match.event_id == event_id)
    cross_matches = session.exec(q).all()

    # Some events were generated before the 3rd cross-placement pairing (C3 vs D3)
    # existed, so only CONS_SUN_01/02 were ever created. Backfill any missing
    # Sunday cross-placement matches so all of Division III's placement round is
    # present before we try to schedule it.
    created_matches = _ensure_wf14_cross_placement_matches(session, cross_matches, version_id)
    if created_matches:
        session.flush()
        cross_matches = session.exec(q).all()
    result["created"] = created_matches

    # Without dated slots we can still have created the missing match(es); just
    # can't place them yet.
    if not slots or last_day is None:
        if created_matches:
            messages.insert(0, f"Created {created_matches} missing placement match(es) (e.g. C3 vs D3)")
        result["needs_slot"] = len(
            [m for m in cross_matches if (m.runtime_status or "SCHEDULED").upper() not in ("FINAL",)]
        )
        result["messages"] = messages
        return result

    assignments = session.exec(select(MatchAssignment).where(MatchAssignment.schedule_version_id == version_id)).all()
    assign_by_match = {a.match_id: a for a in assignments}
    occupied = {a.slot_id for a in assignments}
    blocked = {
        sl.slot_id
        for sl in session.exec(
            select(SlotLock).where(
                SlotLock.schedule_version_id == version_id,
                SlotLock.status == "BLOCKED",
            )
        ).all()
    }

    last_day_slots = sorted(
        (s for s in slots if s.day_date == last_day),
        key=lambda s: (s.start_time or dt_time(0, 0), s.court_number or 0, s.id or 0),
    )

    moved = 0
    needs_slot = 0
    cleared_locks = 0

    for m in cross_matches:
        if (m.runtime_status or "SCHEDULED").upper() in ("IN_PROGRESS", "PAUSED", "FINAL"):
            continue
        a = assign_by_match.get(m.id)
        cur_slot = session.get(ScheduleSlot, a.slot_id) if a else None
        if cur_slot is not None and cur_slot.day_date == last_day:
            continue  # already on the final day

        open_slot = next((s for s in last_day_slots if s.id not in occupied and s.id not in blocked), None)
        if open_slot is None:
            # Nowhere to put it on the final day. Leave the match exactly where it
            # is (do NOT delete its assignment — that would make it vanish from the
            # schedule). Report so the desk knows to free a final-day court/slot.
            needs_slot += 1
            messages.append(
                f"{m.match_code}: no open slot on {last_day}; add/free a court on the final day, then run again"
            )
            continue

        # Clear any schedule-builder lock pinning this match to the wrong day.
        for lk in session.exec(
            select(MatchLock).where(
                MatchLock.schedule_version_id == version_id,
                MatchLock.match_id == m.id,
            )
        ).all():
            session.delete(lk)
            cleared_locks += 1

        if a is not None:
            validate_assignment_ownership(
                session,
                schedule_version_id=version_id,
                match_id=m.id,
                slot_id=open_slot.id,
            )
            occupied.discard(a.slot_id)
            a.slot_id = open_slot.id
            a.assigned_by = "WF14_PLACEMENT_FIX"
            a.assigned_at = datetime.utcnow()
            a.locked = False
            session.add(a)
        else:
            a = create_owned_assignment(
                session,
                schedule_version_id=version_id,
                match_id=m.id,
                slot_id=open_slot.id,
                assigned_by="WF14_PLACEMENT_FIX",
                assigned_at=datetime.utcnow(),
                locked=False,
            )
            assign_by_match[m.id] = a
        occupied.add(open_slot.id)
        moved += 1
        messages.append(f"{m.match_code}: moved to {last_day} {open_slot.start_time} court {open_slot.court_label}")

    if created_matches:
        messages.insert(0, f"Created {created_matches} missing placement match(es) (e.g. C3 vs D3)")

    result.update(moved=moved, needs_slot=needs_slot, cleared_locks=cleared_locks, messages=messages)
    return result


@router.post(
    "/desk/tournaments/{tournament_id}/repair-placement-day",
    response_model=RepairPlacementDayResponse,
)
def repair_placement_day(
    tournament_id: int,
    payload: RepairPlacementDayRequest,
    session: Session = Depends(get_session),
):
    """
    Ensure the WF_14 Division III cross-placement matches (C1/D1..C3/D3) exist and
    sit on an open slot on the final tournament day.

    These matches are the tournament's last round and must be played on the final
    day. Older/duplicated events may be missing the C3-vs-D3 match entirely, or
    carry a leftover assignment/lock that pins one to an earlier day; this
    reconstructs any missing match and moves them to the last day.
    """
    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")
    version = session.get(ScheduleVersion, payload.version_id)
    if not version or version.tournament_id != tournament_id:
        raise HTTPException(status_code=404, detail="Schedule version not found")

    res = _repair_wf14_placement_day(session, payload.version_id, payload.event_id)
    session.commit()
    return RepairPlacementDayResponse(
        success=True,
        moved=int(res["moved"]),
        needs_slot=int(res["needs_slot"]),
        cleared_locks=int(res["cleared_locks"]),
        created=int(res["created"]),
        messages=list(res["messages"]),
    )


# ── Match Swap endpoint ──────────────────────────────────────────────────


class SwapMatchesRequest(BaseModel):
    version_id: int
    match_a_id: int
    match_b_id: int


class SwapMatchesResponse(BaseModel):
    success: bool
    match_a: DeskMatchItem
    match_b: DeskMatchItem
    warnings: List[str] = []


@router.post(
    "/desk/tournaments/{tournament_id}/matches/swap",
    response_model=SwapMatchesResponse,
)
def swap_matches(
    tournament_id: int,
    payload: SwapMatchesRequest,
    session: Session = Depends(get_session),
):
    """Swap two matches' slots atomically. DRAFT only."""
    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")

    version = session.get(ScheduleVersion, payload.version_id)
    if not version or version.tournament_id != tournament_id:
        raise HTTPException(status_code=404, detail="Schedule version not found")
    if version.status != "draft":
        raise HTTPException(status_code=400, detail="Swaps only allowed on DRAFT versions")

    match_a = session.get(Match, payload.match_a_id)
    match_b = session.get(Match, payload.match_b_id)
    if not match_a or match_a.schedule_version_id != payload.version_id:
        raise HTTPException(status_code=404, detail="Match A not found in version")
    if not match_b or match_b.schedule_version_id != payload.version_id:
        raise HTTPException(status_code=404, detail="Match B not found in version")
    if (match_a.runtime_status or "SCHEDULED").upper() in ("IN_PROGRESS", "PAUSED"):
        raise HTTPException(
            status_code=409,
            detail="Currently playing matches cannot be swapped until score/winner is entered.",
        )
    if (match_b.runtime_status or "SCHEDULED").upper() in ("IN_PROGRESS", "PAUSED"):
        raise HTTPException(
            status_code=409,
            detail="Currently playing matches cannot be swapped until score/winner is entered.",
        )

    assign_a = session.exec(
        select(MatchAssignment).where(
            MatchAssignment.schedule_version_id == payload.version_id,
            MatchAssignment.match_id == payload.match_a_id,
        )
    ).first()
    assign_b = session.exec(
        select(MatchAssignment).where(
            MatchAssignment.schedule_version_id == payload.version_id,
            MatchAssignment.match_id == payload.match_b_id,
        )
    ).first()

    if not assign_a or not assign_b:
        raise HTTPException(
            status_code=400,
            detail="Both matches must be assigned to slots to swap",
        )

    slot_a = assign_a.slot_id
    slot_b = assign_b.slot_id

    session.delete(assign_a)
    session.delete(assign_b)
    session.flush()

    try:
        create_owned_assignment(
            session,
            tournament_id=tournament_id,
            schedule_version_id=payload.version_id,
            match_id=payload.match_a_id,
            slot_id=slot_b,
            assigned_by="DESK_SWAP",
            assigned_at=datetime.utcnow(),
            locked=True,
        )
        create_owned_assignment(
            session,
            tournament_id=tournament_id,
            schedule_version_id=payload.version_id,
            match_id=payload.match_b_id,
            slot_id=slot_a,
            assigned_by="DESK_SWAP",
            assigned_at=datetime.utcnow(),
            locked=True,
        )
    except AssignmentOwnershipError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    session.commit()
    _bump_desk_snapshot()

    session.refresh(match_a)
    session.refresh(match_b)

    try:
        automation = SmsAutomationEngine(session, tournament, payload.version_id)
        automation.handle_court_change(
            match=match_a,
            previous_slot_id=slot_a,
            new_slot_id=slot_b,
        )
        automation.handle_court_change(
            match=match_b,
            previous_slot_id=slot_b,
            new_slot_id=slot_a,
        )
    except Exception:
        logger.exception(
            "SMS automation swap trigger failed for tournament=%s matches=(%s,%s)",
            tournament_id,
            payload.match_a_id,
            payload.match_b_id,
        )

    item_a = _match_to_desk_item(match_a, session, tournament)
    item_b = _match_to_desk_item(match_b, session, tournament)

    return SwapMatchesResponse(success=True, match_a=item_a, match_b=item_b)


# ── Add Time Slot endpoint ───────────────────────────────────────────────


class AddSlotRequest(BaseModel):
    version_id: int
    day_date: str  # ISO date string
    start_time: str  # HH:MM
    end_time: str  # HH:MM
    court_numbers: List[int]


class AddSlotItem(BaseModel):
    slot_id: int
    day_date: str
    start_time: str
    end_time: str
    court_number: int
    court_label: str
    block_minutes: int


class AddSlotResponse(BaseModel):
    success: bool
    created_slots: List[AddSlotItem]


class DeleteSlotRequest(BaseModel):
    version_id: int
    day_date: str  # ISO date string
    start_time: str  # HH:MM
    court_numbers: List[int]


class DeleteSlotItem(BaseModel):
    slot_id: int
    day_date: str
    start_time: str
    court_number: int
    court_label: str


class DeleteSlotBlockedItem(BaseModel):
    slot_id: int
    day_date: str
    start_time: str
    court_number: int
    court_label: str
    match_id: Optional[int] = None
    match_code: Optional[str] = None


class DeleteSlotResponse(BaseModel):
    success: bool
    deleted_slots: List[DeleteSlotItem]
    blocked_slots: List[DeleteSlotBlockedItem]


@router.post(
    "/desk/tournaments/{tournament_id}/slots",
    response_model=AddSlotResponse,
)
def add_time_slots(
    tournament_id: int,
    payload: AddSlotRequest,
    session: Session = Depends(get_session),
):
    """Add individual time slots for specified courts. DRAFT only."""
    from datetime import date as date_type
    from datetime import time as time_type

    from app.utils.courts import court_label_for_index

    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")

    version = session.get(ScheduleVersion, payload.version_id)
    if not version or version.tournament_id != tournament_id:
        raise HTTPException(status_code=404, detail="Schedule version not found")
    if version.status != "draft":
        raise HTTPException(status_code=400, detail="Slot creation only allowed on DRAFT versions")

    day = date_type.fromisoformat(payload.day_date)
    st_parts = payload.start_time.split(":")
    et_parts = payload.end_time.split(":")
    st = time_type(int(st_parts[0]), int(st_parts[1]))
    et = time_type(int(et_parts[0]), int(et_parts[1]))

    start_min = st.hour * 60 + st.minute
    end_min = et.hour * 60 + et.minute
    block = end_min - start_min if end_min > start_min else 60

    created: List[AddSlotItem] = []
    day_slots = session.exec(
        select(ScheduleSlot).where(
            ScheduleSlot.schedule_version_id == payload.version_id,
            ScheduleSlot.day_date == day,
        )
    ).all()

    def _minutes(value: time_type) -> int:
        return value.hour * 60 + value.minute

    def _window(slot: ScheduleSlot) -> tuple[int, int]:
        begin = _minutes(slot.start_time)
        finish = _minutes(slot.end_time) if slot.end_time else begin
        if finish <= begin:
            finish = begin + int(slot.block_minutes or 60)
        return begin, finish

    new_window = (start_min, start_min + block)
    overlapped = False

    for cn in payload.court_numbers:
        if any(
            slot.court_number == cn and new_window[0] < _window(slot)[1] and _window(slot)[0] < new_window[1]
            for slot in day_slots
        ):
            overlapped = True
            continue

        label = court_label_for_index(tournament.court_names, cn)
        slot = ScheduleSlot(
            tournament_id=tournament_id,
            schedule_version_id=payload.version_id,
            day_date=day,
            start_time=st,
            end_time=et,
            court_number=cn,
            court_label=label,
            block_minutes=block,
            is_active=True,
        )
        session.add(slot)
        session.flush()

        created.append(
            AddSlotItem(
                slot_id=slot.id,
                day_date=day.isoformat(),
                start_time=payload.start_time,
                end_time=payload.end_time,
                court_number=cn,
                court_label=label,
                block_minutes=block,
            )
        )

    if not created and overlapped:
        raise HTTPException(
            status_code=409,
            detail="That time overlaps a slot already on those courts.",
        )

    session.commit()
    _bump_desk_snapshot()
    return AddSlotResponse(success=True, created_slots=created)


@router.post(
    "/desk/tournaments/{tournament_id}/slots/delete",
    response_model=DeleteSlotResponse,
)
def delete_time_slots(
    tournament_id: int,
    payload: DeleteSlotRequest,
    session: Session = Depends(get_session),
):
    """Delete unassigned time slots for specified day/start/courts. DRAFT only."""
    from datetime import date as date_type
    from datetime import time as time_type

    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")

    version = session.get(ScheduleVersion, payload.version_id)
    if not version or version.tournament_id != tournament_id:
        raise HTTPException(status_code=404, detail="Schedule version not found")
    if version.status != "draft":
        raise HTTPException(status_code=400, detail="Slot deletion only allowed on DRAFT versions")

    day = date_type.fromisoformat(payload.day_date)
    st_parts = payload.start_time.split(":")
    st = time_type(int(st_parts[0]), int(st_parts[1]))

    slots = session.exec(
        select(ScheduleSlot).where(
            ScheduleSlot.schedule_version_id == payload.version_id,
            ScheduleSlot.day_date == day,
            ScheduleSlot.start_time == st,
            ScheduleSlot.court_number.in_(payload.court_numbers),  # type: ignore
        )
    ).all()
    if not slots:
        return DeleteSlotResponse(success=True, deleted_slots=[], blocked_slots=[])

    slot_ids = [s.id for s in slots if s.id is not None]
    assignments = session.exec(
        select(MatchAssignment).where(
            MatchAssignment.schedule_version_id == payload.version_id,
            MatchAssignment.slot_id.in_(slot_ids),  # type: ignore
        )
    ).all()
    assignment_by_slot = {a.slot_id: a for a in assignments}

    match_ids = [a.match_id for a in assignments if a.match_id is not None]
    matches = (
        session.exec(
            select(Match).where(Match.id.in_(match_ids))  # type: ignore
        ).all()
        if match_ids
        else []
    )
    match_by_id = {m.id: m for m in matches if m.id is not None}

    slot_locks = (
        session.exec(
            select(SlotLock).where(
                SlotLock.schedule_version_id == payload.version_id,
                SlotLock.slot_id.in_(slot_ids),  # type: ignore
            )
        ).all()
        if slot_ids
        else []
    )
    locks_by_slot: Dict[int, List[SlotLock]] = {}
    for lock in slot_locks:
        locks_by_slot.setdefault(lock.slot_id, []).append(lock)

    deleted: List[DeleteSlotItem] = []
    blocked: List[DeleteSlotBlockedItem] = []

    for slot in slots:
        if slot.id is None:
            continue
        assignment = assignment_by_slot.get(slot.id)
        if assignment is not None:
            match = match_by_id.get(assignment.match_id)
            blocked.append(
                DeleteSlotBlockedItem(
                    slot_id=slot.id,
                    day_date=slot.day_date.isoformat(),
                    start_time=payload.start_time,
                    court_number=slot.court_number,
                    court_label=slot.court_label,
                    match_id=assignment.match_id,
                    match_code=match.match_code if match is not None else None,
                )
            )
            continue

        for lock in locks_by_slot.get(slot.id, []):
            session.delete(lock)
        session.delete(slot)
        deleted.append(
            DeleteSlotItem(
                slot_id=slot.id,
                day_date=slot.day_date.isoformat(),
                start_time=payload.start_time,
                court_number=slot.court_number,
                court_label=slot.court_label,
            )
        )

    session.commit()
    return DeleteSlotResponse(
        success=True,
        deleted_slots=deleted,
        blocked_slots=blocked,
    )


# ── Add Court endpoint ───────────────────────────────────────────────────


class AddCourtRequest(BaseModel):
    version_id: int
    court_label: str
    create_matching_slots: bool = False


class AddCourtResponse(BaseModel):
    success: bool
    court_label: str
    court_number: int
    courts: List[str]
    created_slots: int = 0


class UpdateCourtRequest(BaseModel):
    version_id: int
    new_court_label: str


class UpdateCourtResponse(BaseModel):
    success: bool
    old_court_label: str
    new_court_label: str
    court_number: int
    updated_slots: int = 0


class DeleteCourtRequest(BaseModel):
    version_id: int
    delete_matching_slots: bool = False


class DeleteCourtResponse(BaseModel):
    success: bool
    court_label: str
    court_number: int
    removed_slots: int = 0
    remaining_courts: List[str]


class FillCourtSlotsRequest(BaseModel):
    version_id: int


class FillCourtSlotsResponse(BaseModel):
    success: bool
    court_label: str
    court_number: int
    created_slots: int = 0


class RemapCourtsRequest(BaseModel):
    version_id: int
    # Example: {"1": 15, "2": 16}
    mapping: Dict[str, int]


class RemapCourtsResponse(BaseModel):
    success: bool
    version_id: int
    remapped_slots: int
    remapped_states: int
    mapping: Dict[str, int]


@router.post(
    "/desk/tournaments/{tournament_id}/courts",
    response_model=AddCourtResponse,
)
def add_court(
    tournament_id: int,
    payload: AddCourtRequest,
    session: Session = Depends(get_session),
):
    """Add a court to the tournament and optionally create matching time slots."""

    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")

    version = session.get(ScheduleVersion, payload.version_id)
    if not version or version.tournament_id != tournament_id:
        raise HTTPException(status_code=404, detail="Schedule version not found")
    if version.status != "draft":
        raise HTTPException(status_code=400, detail="Court addition only allowed on DRAFT versions")

    court_names = list(tournament.court_names or [])
    if payload.court_label in court_names:
        raise HTTPException(status_code=400, detail=f"Court '{payload.court_label}' already exists")

    court_names.append(payload.court_label)
    tournament.court_names = court_names
    new_court_number = len(court_names)

    created_slots = 0
    if payload.create_matching_slots:
        existing_slots = session.exec(
            select(ScheduleSlot).where(
                ScheduleSlot.schedule_version_id == payload.version_id,
            )
        ).all()

        seen_times: set = set()
        for es in existing_slots:
            key = (es.day_date, es.start_time, es.end_time)
            if key not in seen_times:
                seen_times.add(key)
                slot = ScheduleSlot(
                    tournament_id=tournament_id,
                    schedule_version_id=payload.version_id,
                    day_date=es.day_date,
                    start_time=es.start_time,
                    end_time=es.end_time,
                    court_number=new_court_number,
                    court_label=payload.court_label,
                    block_minutes=es.block_minutes,
                    is_active=True,
                )
                session.add(slot)
                created_slots += 1

    session.add(tournament)
    session.commit()

    return AddCourtResponse(
        success=True,
        court_label=payload.court_label,
        court_number=new_court_number,
        courts=court_names,
        created_slots=created_slots,
    )


@router.patch(
    "/desk/tournaments/{tournament_id}/courts/{court_label}",
    response_model=UpdateCourtResponse,
)
def update_court(
    tournament_id: int,
    court_label: str,
    payload: UpdateCourtRequest,
    session: Session = Depends(get_session),
):
    """Rename a court label. Updates tournament court names and slot labels."""
    from app.models.court_state import TournamentCourtState

    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")

    version = session.get(ScheduleVersion, payload.version_id)
    if not version or version.tournament_id != tournament_id:
        raise HTTPException(status_code=404, detail="Schedule version not found")
    if version.status != "draft":
        raise HTTPException(status_code=400, detail="Court edit only allowed on DRAFT versions")

    old_label = (court_label or "").strip()
    new_label = (payload.new_court_label or "").strip()
    if not old_label:
        raise HTTPException(status_code=400, detail="court_label is required")
    if not new_label:
        raise HTTPException(status_code=400, detail="new_court_label is required")

    court_names = list(tournament.court_names or [])
    if not court_names:
        raise HTTPException(status_code=400, detail="Tournament has no courts to edit")

    old_idx = next((i for i, c in enumerate(court_names) if (c or "").strip().lower() == old_label.lower()), None)
    if old_idx is None:
        raise HTTPException(status_code=404, detail=f"Court '{old_label}' not found")

    dup_idx = next((i for i, c in enumerate(court_names) if (c or "").strip().lower() == new_label.lower()), None)
    if dup_idx is not None and dup_idx != old_idx:
        raise HTTPException(status_code=400, detail=f"Court '{new_label}' already exists")

    court_number = old_idx + 1
    court_names[old_idx] = new_label
    tournament.court_names = court_names
    session.add(tournament)

    slots_to_update = session.exec(
        select(ScheduleSlot).where(
            ScheduleSlot.tournament_id == tournament_id,
            ScheduleSlot.court_number == court_number,
        )
    ).all()
    for slot in slots_to_update:
        slot.court_label = new_label
        session.add(slot)

    states = session.exec(
        select(TournamentCourtState).where(
            TournamentCourtState.tournament_id == tournament_id,
            TournamentCourtState.court_label == old_label,
        )
    ).all()
    for state in states:
        state.court_label = new_label
        session.add(state)

    session.commit()
    return UpdateCourtResponse(
        success=True,
        old_court_label=old_label,
        new_court_label=new_label,
        court_number=court_number,
        updated_slots=len(slots_to_update),
    )


@router.post(
    "/desk/tournaments/{tournament_id}/courts/remap",
    response_model=RemapCourtsResponse,
)
def remap_courts(
    tournament_id: int,
    payload: RemapCourtsRequest,
    session: Session = Depends(get_session),
):
    """
    Remap court numbers for an entire schedule version without changing draw/match assignments.

    This mutates only ScheduleSlot court_number/court_label (+ court state labels),
    preserving all MatchAssignment rows as-is.
    """
    from app.models.court_state import TournamentCourtState

    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")

    version = session.get(ScheduleVersion, payload.version_id)
    if not version or version.tournament_id != tournament_id:
        raise HTTPException(status_code=404, detail="Schedule version not found")
    if version.status != "draft":
        raise HTTPException(status_code=400, detail="Court remap only allowed on DRAFT versions")

    if not payload.mapping:
        raise HTTPException(status_code=400, detail="mapping is required")

    parsed_map: Dict[int, int] = {}
    for old_raw, new_num in payload.mapping.items():
        try:
            old_num = int(str(old_raw).strip())
        except Exception:
            raise HTTPException(status_code=400, detail=f"Invalid source court key: {old_raw}")
        if old_num <= 0 or new_num <= 0:
            raise HTTPException(status_code=400, detail="Court numbers must be >= 1")
        parsed_map[old_num] = int(new_num)

    target_nums = list(parsed_map.values())
    if len(set(target_nums)) != len(target_nums):
        raise HTTPException(status_code=400, detail="Mapping has duplicate target court numbers")

    slots = session.exec(
        select(ScheduleSlot).where(
            ScheduleSlot.schedule_version_id == payload.version_id,
        )
    ).all()
    if not slots:
        return RemapCourtsResponse(
            success=True,
            version_id=payload.version_id,
            remapped_slots=0,
            remapped_states=0,
            mapping={str(k): v for k, v in sorted(parsed_map.items())},
        )

    # Validate no collisions by (day, time, end, new_court_number)
    seen: Dict[Tuple[Any, dt_time, dt_time, int], int] = {}
    for s in slots:
        new_court = parsed_map.get(s.court_number, s.court_number)
        key = (s.day_date, s.start_time, s.end_time, new_court)
        existing_slot_id = seen.get(key)
        if existing_slot_id is not None and existing_slot_id != s.id:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Remap collision at {s.day_date} {s.start_time}-{s.end_time} "
                    f"court {new_court} (slot IDs {existing_slot_id} and {s.id})"
                ),
            )
        seen[key] = s.id

    remapped_slots = 0
    for s in slots:
        new_court = parsed_map.get(s.court_number)
        if not new_court:
            continue
        if s.court_number == new_court and (s.court_label or "").strip() == str(new_court):
            continue
        s.court_number = new_court
        s.court_label = str(new_court)
        session.add(s)
        remapped_slots += 1

    # Update tournament court names to include remapped numbers (numeric labels).
    current_names = list(tournament.court_names or [])
    max_existing = len(current_names)
    max_slot_court = max((slot.court_number for slot in slots), default=0)
    max_target = max(target_nums, default=0)
    max_num = max(max_existing, max_slot_court, max_target)
    if max_num > 0:
        normalized = [str(i + 1) for i in range(max_num)]
        tournament.court_names = normalized
        session.add(tournament)

    # Update court-state labels for affected numeric courts
    remapped_states = 0
    for old_num, new_num in parsed_map.items():
        old_label = str(old_num)
        new_label = str(new_num)
        states = session.exec(
            select(TournamentCourtState).where(
                TournamentCourtState.tournament_id == tournament_id,
                TournamentCourtState.court_label == old_label,
            )
        ).all()
        for state in states:
            state.court_label = new_label
            session.add(state)
            remapped_states += 1

    session.commit()
    return RemapCourtsResponse(
        success=True,
        version_id=payload.version_id,
        remapped_slots=remapped_slots,
        remapped_states=remapped_states,
        mapping={str(k): v for k, v in sorted(parsed_map.items())},
    )


@router.delete(
    "/desk/tournaments/{tournament_id}/courts/{court_label}",
    response_model=DeleteCourtResponse,
)
def delete_court(
    tournament_id: int,
    court_label: str,
    payload: DeleteCourtRequest,
    session: Session = Depends(get_session),
):
    """Delete a court safely.

    Guardrails:
    - DRAFT only.
    - If matching slots exist, caller must opt-in with delete_matching_slots.
    - Assigned slots cannot be deleted.
    """
    from app.models.court_state import TournamentCourtState

    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")

    version = session.get(ScheduleVersion, payload.version_id)
    if not version or version.tournament_id != tournament_id:
        raise HTTPException(status_code=404, detail="Schedule version not found")
    if version.status != "draft":
        raise HTTPException(status_code=400, detail="Court delete only allowed on DRAFT versions")

    label = (court_label or "").strip()
    if not label:
        raise HTTPException(status_code=400, detail="court_label is required")

    court_names = list(tournament.court_names or [])
    if not court_names:
        raise HTTPException(status_code=400, detail="Tournament has no courts to delete")

    idx = next((i for i, c in enumerate(court_names) if (c or "").strip().lower() == label.lower()), None)
    if idx is None:
        raise HTTPException(status_code=404, detail=f"Court '{label}' not found")

    court_number = idx + 1
    slots = session.exec(
        select(ScheduleSlot).where(
            ScheduleSlot.schedule_version_id == payload.version_id,
            ScheduleSlot.court_number == court_number,
        )
    ).all()

    removed_slots = 0
    if slots:
        slot_ids = [s.id for s in slots]
        assignments = session.exec(
            select(MatchAssignment).where(
                MatchAssignment.schedule_version_id == payload.version_id,
                MatchAssignment.slot_id.in_(slot_ids),  # type: ignore
            )
        ).all()
        if assignments:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Cannot delete court: {len(assignments)} slot(s) still have assigned matches. "
                    "Move/unassign matches first."
                ),
            )

        locks = session.exec(
            select(SlotLock).where(
                SlotLock.schedule_version_id == payload.version_id,
                SlotLock.slot_id.in_(slot_ids),  # type: ignore
            )
        ).all()
        locks_by_slot: Dict[int, List[SlotLock]] = {}
        for lk in locks:
            locks_by_slot.setdefault(lk.slot_id, []).append(lk)

        for s in slots:
            for lk in locks_by_slot.get(s.id, []):
                session.delete(lk)
            session.delete(s)
            removed_slots += 1

    shifted_slots = session.exec(
        select(ScheduleSlot).where(
            ScheduleSlot.schedule_version_id == payload.version_id,
            ScheduleSlot.court_number > court_number,
        )
    ).all()
    for slot in shifted_slots:
        slot.court_number -= 1
        session.add(slot)

    states = session.exec(
        select(TournamentCourtState).where(
            TournamentCourtState.tournament_id == tournament_id,
            TournamentCourtState.court_label == court_names[idx],
        )
    ).all()
    for state in states:
        session.delete(state)

    court_names.pop(idx)
    tournament.court_names = court_names
    session.add(tournament)
    session.commit()
    _bump_desk_snapshot()

    return DeleteCourtResponse(
        success=True,
        court_label=label,
        court_number=court_number,
        removed_slots=removed_slots,
        remaining_courts=court_names,
    )


@router.post(
    "/desk/tournaments/{tournament_id}/courts/{court_label}/slots/fill",
    response_model=FillCourtSlotsResponse,
)
def fill_court_slots(
    tournament_id: int,
    court_label: str,
    payload: FillCourtSlotsRequest,
    session: Session = Depends(get_session),
):
    """Create missing open slots for a court using existing version time windows."""
    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")

    version = session.get(ScheduleVersion, payload.version_id)
    if not version or version.tournament_id != tournament_id:
        raise HTTPException(status_code=404, detail="Schedule version not found")
    if version.status != "draft":
        raise HTTPException(status_code=400, detail="Court slot fill only allowed on DRAFT versions")

    label = (court_label or "").strip()
    if not label:
        raise HTTPException(status_code=400, detail="court_label is required")

    court_names = list(tournament.court_names or [])
    idx = next((i for i, c in enumerate(court_names) if (c or "").strip().lower() == label.lower()), None)
    if idx is None:
        raise HTTPException(status_code=404, detail=f"Court '{label}' not found")
    court_number = idx + 1

    existing_slots = session.exec(
        select(ScheduleSlot).where(
            ScheduleSlot.schedule_version_id == payload.version_id,
        )
    ).all()
    if not existing_slots:
        return FillCourtSlotsResponse(
            success=True,
            court_label=label,
            court_number=court_number,
            created_slots=0,
        )

    # Reference windows are all unique day/start/end tuples from existing slots.
    reference_windows: Dict[Tuple[Any, Any, Any], int] = {}
    for s in existing_slots:
        key = (s.day_date, s.start_time, s.end_time)
        if key not in reference_windows:
            reference_windows[key] = s.block_minutes

    existing_on_target = {
        (s.day_date, s.start_time, s.end_time) for s in existing_slots if s.court_number == court_number
    }

    created = 0
    for (day_date, start_time, end_time), block_minutes in reference_windows.items():
        key = (day_date, start_time, end_time)
        if key in existing_on_target:
            continue
        session.add(
            ScheduleSlot(
                tournament_id=tournament_id,
                schedule_version_id=payload.version_id,
                day_date=day_date,
                start_time=start_time,
                end_time=end_time,
                court_number=court_number,
                court_label=label,
                block_minutes=block_minutes,
                is_active=True,
            )
        )
        created += 1

    session.commit()
    return FillCourtSlotsResponse(
        success=True,
        court_label=label,
        court_number=court_number,
        created_slots=created,
    )


# ── Reschedule models ────────────────────────────────────────────────────


class FeasibilityRequest(BaseModel):
    version_id: int
    mode: str
    affected_day: str
    target_days: Optional[List[str]] = None


class FormatFeasibilityItem(BaseModel):
    format: str
    duration: int
    label: str
    fits: bool
    utilization: int


class FeasibilityResponse(BaseModel):
    affected_count: int
    formats: List[FormatFeasibilityItem]


class ReschedulePreviewRequest(BaseModel):
    version_id: int
    mode: str  # PARTIAL_DAY | FULL_WASHOUT | COURT_LOSS
    affected_day: str  # ISO date
    unavailable_from: Optional[str] = None  # HH:MM
    available_from: Optional[str] = None  # HH:MM
    unavailable_courts: Optional[List[int]] = None
    target_days: Optional[List[str]] = None
    extend_day_end: Optional[str] = None  # HH:MM
    add_time_slots: bool = True
    block_minutes: int = 60
    scoring_format: Optional[str] = None  # REGULAR | PRO_SET_8 | PRO_SET_4


class ProposedMoveItem(BaseModel):
    match_id: int
    match_number: int
    match_code: str
    event_name: str
    stage: str
    old_slot_id: Optional[int] = None
    old_court: Optional[str] = None
    old_time: Optional[str] = None
    old_day: Optional[str] = None
    new_slot_id: int
    new_court: str
    new_time: str
    new_day: str


class UnplaceableItem(BaseModel):
    match_id: int
    match_number: int
    match_code: str
    event_name: str
    stage: str
    reason: str


class ReschedulePreviewResponse(BaseModel):
    proposed_moves: List[ProposedMoveItem]
    unplaceable: List[UnplaceableItem]
    new_slots_created: int
    stats: Dict[str, int]
    format_applied: Optional[str] = None
    duration_updates: Optional[Dict[int, int]] = None


class RescheduleApplyRequest(BaseModel):
    version_id: int
    moves: List[Dict[str, Any]]
    duration_updates: Optional[Dict[str, int]] = None  # match_id (str key) -> new duration


class RescheduleApplyResponse(BaseModel):
    updated_matches: int
    applied_moves: int


# ── Reschedule endpoints ─────────────────────────────────────────────────


@router.post(
    "/desk/tournaments/{tournament_id}/reschedule/feasibility",
    response_model=FeasibilityResponse,
)
def reschedule_feasibility(
    tournament_id: int,
    payload: FeasibilityRequest,
    session: Session = Depends(get_session),
):
    from datetime import date as _date

    version = session.get(ScheduleVersion, payload.version_id)
    if not version or version.tournament_id != tournament_id:
        raise HTTPException(404, "Schedule version not found")
    if version.status != "draft":
        raise HTTPException(400, "Feasibility only on DRAFT versions")

    params = RescheduleParams(
        version_id=payload.version_id,
        mode=payload.mode,
        affected_day=_date.fromisoformat(payload.affected_day),
        target_days=[_date.fromisoformat(d) for d in payload.target_days] if payload.target_days else None,
    )
    result = compute_feasibility(session, tournament_id, params)
    return FeasibilityResponse(
        affected_count=result.affected_count,
        formats=[
            FormatFeasibilityItem(
                format=f.format,
                duration=f.duration,
                label=f.label,
                fits=f.fits,
                utilization=f.utilization,
            )
            for f in result.formats
        ],
    )


@router.post(
    "/desk/tournaments/{tournament_id}/reschedule/preview",
    response_model=ReschedulePreviewResponse,
)
def reschedule_preview(
    tournament_id: int,
    payload: ReschedulePreviewRequest,
    session: Session = Depends(get_session),
):
    from datetime import date as _date
    from datetime import time as _time

    version = session.get(ScheduleVersion, payload.version_id)
    if not version or version.tournament_id != tournament_id:
        raise HTTPException(404, "Schedule version not found")
    if version.status != "draft":
        raise HTTPException(400, "Reschedule preview only on DRAFT versions")

    params = RescheduleParams(
        version_id=payload.version_id,
        mode=payload.mode,
        affected_day=_date.fromisoformat(payload.affected_day),
        unavailable_from=_time.fromisoformat(payload.unavailable_from) if payload.unavailable_from else None,
        available_from=_time.fromisoformat(payload.available_from) if payload.available_from else None,
        unavailable_courts=payload.unavailable_courts,
        target_days=[_date.fromisoformat(d) for d in payload.target_days] if payload.target_days else None,
        extend_day_end=_time.fromisoformat(payload.extend_day_end) if payload.extend_day_end else None,
        add_time_slots=payload.add_time_slots,
        block_minutes=payload.block_minutes,
        scoring_format=payload.scoring_format,
    )

    preview = compute_reschedule(session, tournament_id, params)
    return ReschedulePreviewResponse(
        proposed_moves=[
            ProposedMoveItem(
                match_id=m.match_id,
                match_number=m.match_number,
                match_code=m.match_code,
                event_name=m.event_name,
                stage=m.stage,
                old_slot_id=m.old_slot_id,
                old_court=m.old_court,
                old_time=m.old_time,
                old_day=m.old_day,
                new_slot_id=m.new_slot_id,
                new_court=m.new_court,
                new_time=m.new_time,
                new_day=m.new_day,
            )
            for m in preview.proposed_moves
        ],
        unplaceable=[
            UnplaceableItem(
                match_id=u.match_id,
                match_number=u.match_number,
                match_code=u.match_code,
                event_name=u.event_name,
                stage=u.stage,
                reason=u.reason,
            )
            for u in preview.unplaceable
        ],
        new_slots_created=preview.new_slots_created,
        stats=preview.stats,
        format_applied=preview.format_applied,
        duration_updates=preview.duration_updates if preview.duration_updates else None,
    )


@router.post(
    "/desk/tournaments/{tournament_id}/reschedule/apply",
    response_model=RescheduleApplyResponse,
)
def reschedule_apply(
    tournament_id: int,
    payload: RescheduleApplyRequest,
    session: Session = Depends(get_session),
):
    version = session.get(ScheduleVersion, payload.version_id)
    if not version or version.tournament_id != tournament_id:
        raise HTTPException(404, "Schedule version not found")
    if version.status != "draft":
        raise HTTPException(400, "Reschedule apply only on DRAFT versions")

    dur_updates: Optional[Dict[int, int]] = None
    if payload.duration_updates:
        dur_updates = {int(k): v for k, v in payload.duration_updates.items()}

    result = apply_reschedule(session, tournament_id, payload.version_id, payload.moves, dur_updates)

    try:
        tournament = session.get(Tournament, tournament_id)
        if tournament:
            automation = SmsAutomationEngine(session, tournament, payload.version_id)
            for move in payload.moves:
                match_id_raw = move.get("match_id")
                old_slot_id_raw = move.get("old_slot_id")
                new_slot_id_raw = move.get("new_slot_id")
                if match_id_raw is None or old_slot_id_raw is None or new_slot_id_raw is None:
                    continue
                try:
                    match_id = int(match_id_raw)
                    old_slot_id = int(old_slot_id_raw)
                    new_slot_id = int(new_slot_id_raw)
                except (TypeError, ValueError):
                    continue
                moved_match = session.get(Match, match_id)
                if not moved_match or moved_match.schedule_version_id != payload.version_id:
                    continue
                automation.handle_court_change(
                    match=moved_match,
                    previous_slot_id=old_slot_id,
                    new_slot_id=new_slot_id,
                )
    except Exception:
        logger.exception(
            "SMS automation reschedule trigger failed for tournament=%s version=%s",
            tournament_id,
            payload.version_id,
        )

    return RescheduleApplyResponse(**result)


# ── Rebuild Remaining Schedule ──────────────────────────────────────────


class RebuildDayConfigItem(BaseModel):
    date: str  # ISO date
    start_time: str  # HH:MM
    end_time: str  # HH:MM
    courts: int
    format: str  # REGULAR | PRO_SET_8 | PRO_SET_4


class RebuildRequest(BaseModel):
    version_id: int
    days: List[RebuildDayConfigItem]
    drop_consolation: str = "none"
    day1_max_matches: Optional[int] = None


class RebuildMatchItemResponse(BaseModel):
    match_id: int
    match_number: int
    match_code: str
    event_name: str
    stage: str
    team1: str
    team2: str
    status: str
    rank: int
    assigned_day: Optional[str] = None
    assigned_time: Optional[str] = None


class RebuildDaySummary(BaseModel):
    date: str
    slots: int
    courts: int
    format: str
    block_minutes: int


class RebuildPreviewResponse(BaseModel):
    remaining_matches: int
    in_progress_matches: int
    total_slots: int
    fits: bool
    overflow: int
    matches: List[RebuildMatchItemResponse]
    per_day: List[RebuildDaySummary]
    dropped_count: int = 0
    day1_match_count: int = 0


class RebuildApplyResponse(BaseModel):
    assigned: int
    unplaceable: int
    slots_created: int
    duration_updates: int
    dropped_count: int = 0


def _parse_day_configs(items: List[RebuildDayConfigItem]) -> List[RebuildDayConfigDC]:
    from datetime import date as _date
    from datetime import time as _time

    configs = []
    for item in items:
        configs.append(
            RebuildDayConfigDC(
                day_date=_date.fromisoformat(item.date),
                start_time=_time.fromisoformat(item.start_time),
                end_time=_time.fromisoformat(item.end_time),
                courts=item.courts,
                format=item.format,
            )
        )
    return configs


@router.post(
    "/desk/tournaments/{tournament_id}/rebuild/preview",
    response_model=RebuildPreviewResponse,
)
def rebuild_preview(
    tournament_id: int,
    payload: RebuildRequest,
    session: Session = Depends(get_session),
):
    version = session.get(ScheduleVersion, payload.version_id)
    if not version or version.tournament_id != tournament_id:
        raise HTTPException(404, "Schedule version not found")

    day_configs = _parse_day_configs(payload.days)
    preview = compute_rebuild_preview(
        session,
        tournament_id,
        payload.version_id,
        day_configs,
        drop_consolation=payload.drop_consolation,
        day1_max_matches=payload.day1_max_matches,
    )

    return RebuildPreviewResponse(
        remaining_matches=preview.remaining_matches,
        in_progress_matches=preview.in_progress_matches,
        total_slots=preview.total_slots,
        fits=preview.fits,
        overflow=preview.overflow,
        matches=[
            RebuildMatchItemResponse(
                match_id=m.match_id,
                match_number=m.match_number,
                match_code=m.match_code,
                event_name=m.event_name,
                stage=m.stage,
                team1=m.team1,
                team2=m.team2,
                status=m.status,
                rank=m.rank,
                assigned_day=m.assigned_day,
                assigned_time=m.assigned_time,
            )
            for m in preview.matches
        ],
        per_day=[RebuildDaySummary(**d) for d in preview.per_day],
        dropped_count=preview.dropped_count,
        day1_match_count=preview.day1_match_count,
    )


@router.post(
    "/desk/tournaments/{tournament_id}/rebuild/apply",
    response_model=RebuildApplyResponse,
)
def rebuild_apply(
    tournament_id: int,
    payload: RebuildRequest,
    session: Session = Depends(get_session),
):
    version = session.get(ScheduleVersion, payload.version_id)
    if not version or version.tournament_id != tournament_id:
        raise HTTPException(404, "Schedule version not found")
    if version.status != "draft":
        raise HTTPException(400, "Rebuild only allowed on DRAFT versions")

    day_configs = _parse_day_configs(payload.days)
    result = apply_rebuild(
        session,
        tournament_id,
        payload.version_id,
        day_configs,
        drop_consolation=payload.drop_consolation,
        day1_max_matches=payload.day1_max_matches,
    )

    return RebuildApplyResponse(
        assigned=result.assigned,
        unplaceable=result.unplaceable,
        slots_created=result.slots_created,
        duration_updates=result.duration_updates,
        dropped_count=result.dropped_count,
    )
