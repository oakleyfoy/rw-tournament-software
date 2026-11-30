import json
import re
from datetime import date, datetime, time, timedelta
from io import BytesIO
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, field_validator, model_validator
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlmodel import Session, func, select, text

from app.database import get_session
from app.models.court_state import TournamentCourtState
from app.models.event import Event
from app.models.match import Match
from app.models.match_assignment import MatchAssignment
from app.models.match_checkin import MatchCheckIn
from app.models.match_lock import MatchLock
from app.models.match_player_checkin import MatchPlayerCheckIn
from app.models.opening_slot_release import OpeningSlotRelease
from app.models.player import Player
from app.models.policy_run import PolicyRun
from app.models.schedule_slot import ScheduleSlot
from app.models.schedule_version import ScheduleVersion
from app.models.slot_lock import SlotLock
from app.models.sms_log import SmsLog
from app.models.sms_template import SmsTemplate
from app.models.start_over_baseline_assignment import StartOverBaselineAssignment
from app.models.team import Team
from app.models.team_avoid_edge import TeamAvoidEdge
from app.models.team_photo import TeamOfficialPhoto
from app.models.team_player import TeamPlayer
from app.models.temporary_player_lookup import TemporaryPlayerLookup
from app.models.tournament import Tournament
from app.models.tournament_day import TournamentDay
from app.models.tournament_import import TournamentDrawPlan, TournamentImport
from app.models.tournament_sms_settings import TournamentSmsSettings
from app.models.tournament_time_window import TournamentTimeWindow
from app.services.assignment_ownership import create_owned_assignment, validate_assignment_ownership
from app.services.court_names_sync import CourtSyncStats, sync_court_names_to_drafts
from app.utils.courts import parse_court_names
from app.utils.event_schedule_orders import remap_event_schedule_day_orders_json

router = APIRouter()

PRINT_PACKET_PAGE_SIZE = (32 * 72, 24 * 72)  # 32x24 in, points
_PRINT_CATEGORY_LABEL = {
    "womens": "Women's",
    "mixed": "Mixed",
}


def _clone_team_sort_key(team: Team) -> tuple:
    """Stable source order so every team row is copied before match remaps."""
    return (team.event_id or 0, team.id or 0)


def _assignment_is_newer(candidate: MatchAssignment, current: MatchAssignment) -> bool:
    candidate_at = candidate.assigned_at or datetime.min
    current_at = current.assigned_at or datetime.min
    if candidate_at != current_at:
        return candidate_at > current_at
    return (candidate.id or 0) > (current.id or 0)


def _one_assignment_per_match(assignments: List[MatchAssignment]) -> List[MatchAssignment]:
    """Keep the latest row when one match was assigned more than once."""
    chosen: Dict[Tuple[int, int], MatchAssignment] = {}
    for assignment in assignments:
        key = (assignment.schedule_version_id, assignment.match_id)
        current = chosen.get(key)
        if current is None or _assignment_is_newer(assignment, current):
            chosen[key] = assignment
    return list(chosen.values())


def _record_start_over_baseline_assignments(
    session: Session,
    *,
    tournament_id: int,
    assignments: List[MatchAssignment],
) -> None:
    assignments = _one_assignment_per_match(assignments)
    if not assignments:
        return
    version_ids = sorted({a.schedule_version_id for a in assignments})
    # A later query would flush these inserts early and abort the copy.
    with session.no_autoflush:
        existing = session.exec(
            select(StartOverBaselineAssignment).where(
                StartOverBaselineAssignment.tournament_id == tournament_id,
                StartOverBaselineAssignment.schedule_version_id.in_(version_ids),  # type: ignore[arg-type]
            )
        ).all()
    for row in existing:
        session.delete(row)
    session.flush()
    for assignment in assignments:
        try:
            with session.begin_nested():
                session.add(
                    StartOverBaselineAssignment(
                        tournament_id=tournament_id,
                        schedule_version_id=assignment.schedule_version_id,
                        match_id=assignment.match_id,
                        slot_id=assignment.slot_id,
                        assigned_at=assignment.assigned_at,
                        assigned_by=assignment.assigned_by,
                        locked=assignment.locked,
                    )
                )
                session.flush()
        except IntegrityError:
            continue


class TournamentCreate(BaseModel):
    name: str
    location: str
    timezone: str
    start_date: date
    end_date: date
    notes: Optional[str] = None

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, v):
        if not v or not v.strip():
            raise ValueError("timezone is required")
        return v.strip()

    @model_validator(mode="after")
    def validate_date_range(self):
        if self.end_date < self.start_date:
            raise ValueError("end_date must be >= start_date")
        return self


class TournamentUpdate(BaseModel):
    name: Optional[str] = None
    location: Optional[str] = None
    timezone: Optional[str] = None
    start_date: Optional[date] = None
    end_date: Optional[date] = None
    notes: Optional[str] = None
    is_archived: Optional[bool] = None
    use_time_windows: Optional[bool] = None
    court_names: Optional[List[str]] = None
    shared_screen_config_json: Optional[str] = None
    event_schedule_day_orders_json: Optional[str] = None

    @model_validator(mode="after")
    def validate_date_range(self):
        if self.start_date and self.end_date and self.end_date < self.start_date:
            raise ValueError("end_date must be >= start_date")
        return self


class CourtSyncResponse(BaseModel):
    relabeled_slots: int = 0
    removed_slots: int = 0
    capped_windows: int = 0
    capped_days: int = 0
    remapped_states: int = 0
    removed_states: int = 0


class TournamentResponse(BaseModel):
    id: int
    name: str
    location: str
    timezone: str
    start_date: date
    end_date: date
    notes: Optional[str]
    is_archived: bool
    use_time_windows: bool
    court_names: Optional[List[str]] = None
    public_schedule_version_id: Optional[int] = None
    shared_screen_config_json: Optional[str] = None
    event_schedule_day_orders_json: Optional[str] = None
    source_rw_os_tournament_id: Optional[int] = None
    source_rw_os_organization_slug: Optional[str] = None
    rw_os_import_id: Optional[int] = None
    created_at: datetime
    updated_at: datetime
    court_sync: Optional[CourtSyncResponse] = None

    @field_validator("court_names", mode="before")
    @classmethod
    def normalize_court_names(cls, v):
        """Handle legacy DB storage: court_names may be string '1,2,3' instead of list."""
        if v is None:
            return None
        return parse_court_names(v)  # handles str and list, returns List[str]

    class Config:
        from_attributes = True


class TournamentStartOverResponse(BaseModel):
    tournament_id: int
    matches_reset: int
    match_checkins_cleared: int
    player_checkins_cleared: int
    match_locks_cleared: int
    slot_locks_cleared: int
    sms_logs_cleared: int


def _resolve_print_version(session: Session, tournament: Tournament) -> Optional[ScheduleVersion]:
    """Prefer published pointer, then latest FINAL, then latest version."""
    if tournament.public_schedule_version_id:
        v = session.get(ScheduleVersion, tournament.public_schedule_version_id)
        if v and v.tournament_id == tournament.id:
            return v

    latest_final = session.exec(
        select(ScheduleVersion)
        .where(
            ScheduleVersion.tournament_id == tournament.id,
            ScheduleVersion.status == "final",
        )
        .order_by(ScheduleVersion.version_number.desc(), ScheduleVersion.id.desc())
    ).first()
    if latest_final:
        return latest_final

    return session.exec(
        select(ScheduleVersion)
        .where(ScheduleVersion.tournament_id == tournament.id)
        .order_by(ScheduleVersion.version_number.desc(), ScheduleVersion.id.desc())
    ).first()


def _score_display(score_json: Optional[dict]) -> str:
    if not score_json:
        return ""
    if isinstance(score_json, str):
        return score_json
    if isinstance(score_json, dict):
        if "display" in score_json:
            return str(score_json["display"])
        if "sets" in score_json and isinstance(score_json["sets"], list):
            return " ".join(f"{s.get('a', 0)}-{s.get('b', 0)}" for s in score_json["sets"])
        if "a" in score_json and "b" in score_json:
            return f"{score_json['a']}-{score_json['b']}"
    return str(score_json)


def _format_slot_fields(slot: Optional[ScheduleSlot]) -> Tuple[str, str, str]:
    if not slot:
        return "", "", ""

    day = slot.day_date.strftime("%a %m/%d")
    st = slot.start_time
    if isinstance(st, str):
        parts = st.split(":")
        hour = int(parts[0]) if parts else 0
        minute = int(parts[1]) if len(parts) > 1 else 0
        ampm = "AM" if hour < 12 else "PM"
        h12 = hour % 12 or 12
        time_str = f"{h12}:{minute:02d} {ampm}"
    else:
        time_str = st.strftime("%I:%M %p").lstrip("0") if st else ""

    cl = slot.court_label or str(slot.court_number)
    court = f"Court {cl}" if cl and not str(cl).lower().startswith("court") else str(cl)
    return day, time_str, court


def _pool_from_match_code(match_code: str) -> str:
    code = (match_code or "").upper()
    for marker in ("POOLA", "POOLB", "POOLC", "POOLD", "POOLE", "POOLF", "POOLG", "POOLH", "POOLI"):
        if f"_{marker}_" in code:
            return marker
    return ""


def _build_print_packet_pdf(
    tournament: Tournament,
    category: str,
    version: ScheduleVersion,
    events: List[Event],
    matches_by_event: Dict[int, List[Match]],
    assignment_by_match: Dict[int, MatchAssignment],
    slot_map: Dict[int, ScheduleSlot],
    team_map: Dict[int, Team],
) -> bytes:
    import math

    from reportlab.pdfgen import canvas

    C_BLACK = 0.0
    C_DARK = 0.2
    C_MID = 0.45
    C_LIGHT = 0.75
    C_BG = 0.95

    pool_label_map = {
        "POOLA": "Division I",
        "POOLB": "Division II",
        "POOLC": "Division III",
        "POOLD": "Division IV",
        "POOLE": "Division V",
        "POOLF": "Division VI",
        "POOLG": "Division VII",
        "POOLH": "Division VIII",
        "POOLI": "Division IX",
    }
    dest_label_map = {
        "BWW": "Division I",
        "BWL": "Division II",
        "BLW": "Division III",
        "BLL": "Division IV",
    }

    def _team_name(team_id: Optional[int], placeholder: Optional[str]) -> str:
        if team_id and team_id in team_map:
            t = team_map[team_id]
            return t.display_name or t.name or f"Team {team_id}"
        return placeholder or "TBD"

    def _status_for(match: Match) -> str:
        rt = (match.runtime_status or "").upper()
        if rt in {"FINAL", "IN_PROGRESS"}:
            return rt
        return "SCHEDULED" if match.id in assignment_by_match else "UNSCHEDULED"

    def _clip(c: canvas.Canvas, text: str, font: str, size: float, max_w: float) -> str:
        if not text:
            return ""
        raw = str(text)
        if c.stringWidth(raw, font, size) <= max_w:
            return raw
        ell = "..."
        s = raw
        while s and c.stringWidth(s + ell, font, size) > max_w:
            s = s[:-1]
        return (s + ell) if s else ell

    def _match_top_line(match: Match) -> str:
        status = _status_for(match)
        score = _score_display(match.score_json) if status == "FINAL" else ""
        base = f"Match #{match.id}"
        if score:
            return f"{base} - {score}"
        asgn = assignment_by_match.get(match.id)
        slot = slot_map.get(asgn.slot_id) if asgn else None
        if not slot:
            return base
        day, tm, court = _format_slot_fields(slot)
        parts = [base]
        if court:
            parts.append(court)
        if day:
            parts.append(day)
        if tm:
            parts.append(tm)
        return " - ".join(parts)

    def _draw_header(c: canvas.Canvas, title: str, subtitle: str) -> None:
        width, height = PRINT_PACKET_PAGE_SIZE
        top = height - 28
        bar_h = 42
        c.setFillGray(C_BLACK)
        c.rect(24, top - bar_h, width - 48, bar_h, stroke=0, fill=1)
        c.setFillGray(1.0)
        c.setFont("Helvetica-Bold", 18)
        c.drawString(36, top - 17, _clip(c, title.upper(), "Helvetica-Bold", 18, width - 80))
        c.setFillGray(C_DARK)
        c.setFont("Helvetica", 10)
        c.drawString(36, top - bar_h - 14, _clip(c, subtitle, "Helvetica", 10, width - 72))
        c.setStrokeGray(C_LIGHT)
        c.setLineWidth(1)
        c.line(24, top - bar_h - 18, width - 24, top - bar_h - 18)

    def _draw_footer(c: canvas.Canvas) -> None:
        width, _ = PRINT_PACKET_PAGE_SIZE
        c.setFillGray(C_MID)
        c.setFont("Helvetica", 9)
        c.drawCentredString(width / 2, 14, f"Page {c.getPageNumber()}")

    def _draw_arrow(c: canvas.Canvas, x1: float, y: float, x2: float) -> None:
        c.setStrokeGray(C_LIGHT)
        c.setFillGray(C_LIGHT)
        c.setLineWidth(1)
        c.line(x1, y, x2, y)
        if abs(x2 - x1) < 8:
            return
        if x2 > x1:
            c.line(x2 - 5, y + 3, x2, y)
            c.line(x2 - 5, y - 3, x2, y)
        else:
            c.line(x2 + 5, y + 3, x2, y)
            c.line(x2 + 5, y - 3, x2, y)

    def _draw_match_card(
        c: canvas.Canvas,
        match: Match,
        x: float,
        y: float,
        w: float,
        h: float,
        variant: str,
    ) -> None:
        status = _status_for(match)
        score = _score_display(match.score_json) if status == "FINAL" else ""

        base_fill = C_BG
        if variant == "winner":
            base_fill = 0.93
        elif variant == "loser":
            base_fill = 0.90
        elif variant == "center":
            base_fill = 0.95
        if status == "FINAL":
            base_fill = max(0.84, base_fill - 0.06)

        c.setFillGray(base_fill)
        c.setStrokeGray(C_LIGHT)
        c.rect(x, y, w, h, stroke=1, fill=1)

        top_line = _match_top_line(match)
        team_a = _team_name(match.team_a_id, match.placeholder_side_a)
        team_b = _team_name(match.team_b_id, match.placeholder_side_b)

        team_a_won = status == "FINAL" and match.winner_team_id and match.team_a_id == match.winner_team_id
        team_b_won = status == "FINAL" and match.winner_team_id and match.team_b_id == match.winner_team_id

        top_y = y + h - 13
        c.setFillGray(C_DARK)
        c.setFont("Helvetica-Bold", 9)
        c.drawString(x + 6, top_y, _clip(c, top_line, "Helvetica-Bold", 9, w - 12))

        t1_y = top_y - 14
        c.setFont("Helvetica-Bold" if team_a_won else "Helvetica", 10)
        c.setFillGray(C_BLACK if team_a_won else C_DARK)
        c.drawString(x + 6, t1_y, _clip(c, team_a, c._fontname, 10, w - 12))

        vs_y = t1_y - 11
        c.setFont("Helvetica-Oblique", 8)
        c.setFillGray(C_MID)
        c.drawCentredString(x + (w / 2), vs_y, "vs")

        t2_y = vs_y - 10
        c.setFont("Helvetica-Bold" if team_b_won else "Helvetica", 10)
        c.setFillGray(C_BLACK if team_b_won else C_DARK)
        c.drawString(x + 6, t2_y, _clip(c, team_b, c._fontname, 10, w - 12))

        if score:
            c.setFont("Helvetica-Bold", 9)
            c.setFillGray(C_BLACK)
            c.drawRightString(x + w - 6, y + 7, _clip(c, score, "Helvetica-Bold", 9, 90))
        elif status in {"IN_PROGRESS", "SCHEDULED", "UNSCHEDULED"}:
            c.setFont("Helvetica", 8)
            c.setFillGray(C_MID)
            c.drawRightString(x + w - 6, y + 7, status.replace("_", " "))

    def _draw_dest_card(
        c: canvas.Canvas, x: float, y: float, w: float, h: float, label: str, team_name: Optional[str]
    ) -> None:
        c.setFillGray(0.97)
        c.setStrokeGray(C_LIGHT)
        c.rect(x, y, w, h, stroke=1, fill=1)
        text_y = y + h - 15
        if team_name:
            c.setFont("Helvetica-Bold", 10)
            c.setFillGray(C_BLACK)
            c.drawCentredString(x + (w / 2), text_y, _clip(c, team_name, "Helvetica-Bold", 10, w - 10))
            text_y -= 14
            c.setStrokeGray(C_LIGHT)
            c.line(x + 6, text_y + 4, x + w - 6, text_y + 4)
        c.setFillGray(C_DARK)
        c.setFont("Helvetica", 8.5)
        for raw in (label or "").split("\n"):
            if text_y < y + 8:
                break
            c.drawCentredString(x + (w / 2), text_y, _clip(c, raw, "Helvetica", 8.5, w - 10))
            text_y -= 11

    def _dest_lines(event_name: str, r2_role: str, r2_seq: int, r2_winner_count: int) -> str:
        if r2_role == "WINNER":
            win_div = dest_label_map["BWW"]
            lose_div = dest_label_map["BWL"]
            letter = chr(ord("A") + r2_seq - 1)
        else:
            win_div = dest_label_map["BLW"]
            lose_div = dest_label_map["BLL"]
            letter = chr(ord("A") + r2_seq - r2_winner_count - 1)
        return f"Winner to {event_name} {win_div} - {letter}\nLoser to {event_name} {lose_div} - {letter}"

    def _build_wf_rows(event: Event, wf_matches: List[Match]) -> List[Dict[str, Any]]:
        all_matches = {m.id: m for m in wf_matches}
        r1_matches = sorted(
            [m for m in wf_matches if (m.round_index or 0) == 1],
            key=lambda m: (m.sequence_in_round or 0, m.id),
        )
        r2_matches = [m for m in wf_matches if (m.round_index or 0) == 2]
        if not r1_matches:
            return []

        r1_to_winner: Dict[int, Match] = {}
        r1_to_loser: Dict[int, Match] = {}
        for r2 in r2_matches:
            is_winner_match = (r2.source_a_role or "").upper() == "WINNER"
            is_loser_match = (r2.source_a_role or "").upper() == "LOSER"
            for src_id in [r2.source_match_a_id, r2.source_match_b_id]:
                if not src_id or src_id not in all_matches:
                    continue
                if is_winner_match:
                    r1_to_winner[src_id] = r2
                elif is_loser_match:
                    r1_to_loser[src_id] = r2

        r1_by_id = {m.id: m for m in r1_matches}
        ordered_r1: List[Match] = []
        seen: set[int] = set()
        for r2w in sorted(
            [r2 for r2 in r2_matches if (r2.source_a_role or "").upper() == "WINNER"],
            key=lambda m: (m.sequence_in_round or 0, m.id),
        ):
            src_ids = [sid for sid in [r2w.source_match_a_id, r2w.source_match_b_id] if sid and sid in r1_by_id]
            src_ids.sort(key=lambda sid: (r1_by_id[sid].sequence_in_round or 0, sid))
            for sid in src_ids:
                if sid not in seen:
                    ordered_r1.append(r1_by_id[sid])
                    seen.add(sid)
        for r1 in r1_matches:
            if r1.id not in seen:
                ordered_r1.append(r1)

        r2_winner_count = sum(1 for r2 in r2_matches if (r2.source_a_role or "").upper() == "WINNER")
        rows: List[Dict[str, Any]] = []
        for r1 in ordered_r1:
            winner_match = r1_to_winner.get(r1.id)
            loser_match = r1_to_loser.get(r1.id)
            winner_dest = None
            loser_dest = None
            if winner_match and winner_match.sequence_in_round:
                winner_dest = _dest_lines(event.name, "WINNER", winner_match.sequence_in_round, r2_winner_count)
            if loser_match and loser_match.sequence_in_round:
                loser_dest = _dest_lines(event.name, "LOSER", loser_match.sequence_in_round, r2_winner_count)

            r2_winner_name = (
                _team_name(winner_match.winner_team_id, None) if winner_match and winner_match.winner_team_id else None
            )
            r2_loser_name = (
                _team_name(loser_match.winner_team_id, None) if loser_match and loser_match.winner_team_id else None
            )

            rows.append(
                {
                    "center": r1,
                    "winner": winner_match,
                    "loser": loser_match,
                    "winner_dest": winner_dest,
                    "loser_dest": loser_dest,
                    "r2_winner_name": r2_winner_name,
                    "r2_loser_name": r2_loser_name,
                }
            )
        return rows

    def _draw_wf_page(c: canvas.Canvas, event: Event, wf_matches: List[Match], category_label: str) -> None:
        width, height = PRINT_PACKET_PAGE_SIZE
        generated = datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC")
        _draw_header(
            c,
            f"{event.name} - {category_label} Waterfall",
            f"{tournament.name} | Version #{version.version_number} ({version.status.upper()}) | {generated}",
        )

        rows = _build_wf_rows(event, wf_matches)
        if not rows:
            c.setFillGray(C_DARK)
            c.setFont("Helvetica", 14)
            c.drawString(44, height - 120, "No waterfall matches.")
            _draw_footer(c)
            c.showPage()
            return

        pairs: List[Tuple[Dict[str, Any], Optional[Dict[str, Any]]]] = []
        idx = 0
        while idx < len(rows):
            first = rows[idx]
            second = rows[idx + 1] if idx + 1 < len(rows) else None
            pairs.append((first, second))
            idx += 2

        left = 24
        right = width - 24
        top = height - 112
        bottom = 34

        conn_w = 24.0
        dest_w = 210.0
        side_w = 320.0
        center_w = 540.0
        bundle_w = (2 * dest_w) + (2 * side_w) + center_w + (4 * conn_w)
        available_w = right - left
        if bundle_w > available_w:
            scale = available_w / bundle_w
            conn_w *= scale
            dest_w *= scale
            side_w *= scale
            center_w *= scale
            bundle_w = available_w
        start_x = left + ((available_w - bundle_w) / 2.0)
        x_dest_left = start_x
        x_loser = x_dest_left + dest_w + conn_w
        x_center = x_loser + side_w + conn_w
        x_winner = x_center + center_w + conn_w
        x_dest_right = x_winner + side_w + conn_w

        pair_count = max(1, len(pairs))
        pair_gap = 20.0
        available_h = max(120.0, top - bottom)
        pair_h = (available_h - (pair_gap * (pair_count - 1))) / pair_count
        if pair_h < 120:
            pair_h = 120
            pair_gap = 12

        for pi, (row_a, row_b) in enumerate(pairs):
            y_top = top - (pi * (pair_h + pair_gap))
            y_bottom = y_top - pair_h
            if y_bottom < bottom:
                break

            if row_b:
                center_gap = 10.0
                center_h = (pair_h - center_gap) / 2.0
                c1_y = y_bottom + center_h + center_gap
                c2_y = y_bottom
                _draw_match_card(c, row_a["center"], x_center, c1_y, center_w, center_h, "center")
                _draw_match_card(c, row_b["center"], x_center, c2_y, center_w, center_h, "center")
                center_mid_ys = [c1_y + center_h / 2.0, c2_y + center_h / 2.0]
            else:
                center_h = pair_h
                c_y = y_bottom
                _draw_match_card(c, row_a["center"], x_center, c_y, center_w, center_h, "center")
                center_mid_ys = [c_y + center_h / 2.0]

            loser_match = row_a.get("loser") or (row_b.get("loser") if row_b else None)
            winner_match = row_a.get("winner") or (row_b.get("winner") if row_b else None)
            loser_dest = row_a.get("loser_dest") or (row_b.get("loser_dest") if row_b else None)
            winner_dest = row_a.get("winner_dest") or (row_b.get("winner_dest") if row_b else None)
            loser_team_name = row_a.get("r2_loser_name") or (row_b.get("r2_loser_name") if row_b else None)
            winner_team_name = row_a.get("r2_winner_name") or (row_b.get("r2_winner_name") if row_b else None)

            if loser_match:
                _draw_match_card(c, loser_match, x_loser, y_bottom, side_w, pair_h, "loser")
            if winner_match:
                _draw_match_card(c, winner_match, x_winner, y_bottom, side_w, pair_h, "winner")

            if loser_dest:
                _draw_dest_card(c, x_dest_left, y_bottom, dest_w, pair_h, loser_dest, loser_team_name)
            if winner_dest:
                _draw_dest_card(c, x_dest_right, y_bottom, dest_w, pair_h, winner_dest, winner_team_name)

            left_mid_y = y_bottom + pair_h / 2.0
            right_mid_y = left_mid_y

            if loser_match:
                for cy in center_mid_ys:
                    _draw_arrow(c, x_center, cy, x_loser + side_w)
                _draw_arrow(c, x_loser, left_mid_y, x_dest_left + dest_w)
            if winner_match:
                for cy in center_mid_ys:
                    _draw_arrow(c, x_center + center_w, cy, x_winner)
                _draw_arrow(c, x_winner + side_w, right_mid_y, x_dest_right)

        _draw_footer(c)
        c.showPage()

    def _draw_rr_match_card(c: canvas.Canvas, match: Match, x: float, y: float, w: float, h: float) -> None:
        status = _status_for(match)
        score = _score_display(match.score_json) if status == "FINAL" else None
        team_a = _team_name(match.team_a_id, match.placeholder_side_a)
        team_b = _team_name(match.team_b_id, match.placeholder_side_b)
        asgn = assignment_by_match.get(match.id)
        slot = slot_map.get(asgn.slot_id) if asgn else None
        _, tm, court = _format_slot_fields(slot)

        c.setFillGray(1.0)
        c.setStrokeGray(C_LIGHT)
        c.rect(x, y, w, h, stroke=1, fill=1)

        c.setFont("Helvetica-Bold", 9.5)
        c.setFillGray(C_BLACK)
        c.drawString(x + 6, y + h - 13, _clip(c, team_a, "Helvetica-Bold", 9.5, w - 12))

        meta = f"Match #{match.id}"
        if court:
            meta += f" - {court}"
        c.setFont("Helvetica", 8)
        c.setFillGray(C_MID)
        c.drawString(x + 6, y + h - 25, _clip(c, meta, "Helvetica", 8, w - 12))

        state_text = score if score else status.replace("_", " ")
        c.setFont("Helvetica-Bold", 8.5)
        c.setFillGray(C_DARK)
        c.drawCentredString(x + (w / 2), y + h - 38, _clip(c, state_text, "Helvetica-Bold", 8.5, w - 12))

        if tm and not score:
            c.setFont("Helvetica", 7.5)
            c.setFillGray(C_MID)
            c.drawCentredString(x + (w / 2), y + h - 49, _clip(c, tm, "Helvetica", 7.5, w - 12))

        c.setStrokeGray(C_BG)
        c.line(x + 6, y + 24, x + w - 6, y + 24)
        c.setFont("Helvetica-Bold", 9.5)
        c.setFillGray(C_BLACK)
        c.drawString(x + 6, y + 10, _clip(c, team_b, "Helvetica-Bold", 9.5, w - 12))

    def _draw_rr_page(c: canvas.Canvas, event: Event, rr_matches: List[Match], category_label: str) -> None:
        width, height = PRINT_PACKET_PAGE_SIZE
        generated = datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC")
        _draw_header(
            c,
            f"{event.name} - {category_label} Round Robin",
            f"{tournament.name} | Version #{version.version_number} ({version.status.upper()}) | {generated}",
        )

        pools: Dict[str, List[Match]] = {}
        for m in rr_matches:
            p = _pool_from_match_code(m.match_code or "") or "POOL"
            pools.setdefault(p, []).append(m)
        for p in pools:
            pools[p].sort(key=lambda m: (m.round_index or 0, m.sequence_in_round or 0, m.id))

        ordered_pool_keys = sorted(
            pools.keys(),
            key=lambda p: {
                "POOLA": 1,
                "POOLB": 2,
                "POOLC": 3,
                "POOLD": 4,
                "POOLE": 5,
                "POOLF": 6,
                "POOLG": 7,
                "POOLH": 8,
                "POOLI": 9,
            }.get(p, 99),
        )
        if not ordered_pool_keys:
            c.setFillGray(C_DARK)
            c.setFont("Helvetica", 14)
            c.drawString(44, height - 120, "No round robin matches.")
            _draw_footer(c)
            c.showPage()
            return

        left = 28
        right = width - 28
        top = height - 112
        bottom = 34
        cols = 2 if len(ordered_pool_keys) > 1 else 1
        rows = max(1, math.ceil(len(ordered_pool_keys) / cols))
        col_gap = 18.0
        row_gap = 18.0
        card_w = (right - left - (col_gap * (cols - 1))) / cols
        card_h = (top - bottom - (row_gap * (rows - 1))) / rows

        for idx, pool_code in enumerate(ordered_pool_keys):
            row = idx // cols
            col = idx % cols
            x = left + (col * (card_w + col_gap))
            y_top = top - (row * (card_h + row_gap))
            y_bottom = y_top - card_h
            if y_bottom < bottom:
                continue

            c.setFillGray(C_BG)
            c.setStrokeGray(C_LIGHT)
            c.rect(x, y_bottom, card_w, card_h, stroke=1, fill=1)

            title = f"{category_label.upper()} ROUND ROBIN {pool_label_map.get(pool_code, pool_code).upper()}"
            title_h = 18.0
            c.setFillGray(C_BLACK)
            c.rect(x, y_top - title_h, card_w, title_h, stroke=0, fill=1)
            c.setFillGray(1.0)
            c.setFont("Helvetica-Bold", 9.5)
            c.drawString(x + 6, y_top - 12.5, _clip(c, title, "Helvetica-Bold", 9.5, card_w - 12))

            matches = pools.get(pool_code, [])
            rounds_map: Dict[int, List[Match]] = {}
            for m in matches:
                rounds_map.setdefault(m.round_index or 1, []).append(m)
            round_keys = sorted(rounds_map.keys())

            content_top = y_top - title_h - 8
            content_bottom = y_bottom + 8
            content_h = max(20.0, content_top - content_bottom)
            if not round_keys:
                c.setFillGray(C_MID)
                c.setFont("Helvetica-Oblique", 9)
                c.drawString(x + 8, content_top - 10, "No matches.")
                continue

            row_h = content_h / len(round_keys)
            if row_h < 52:
                line_y = content_top - 11
                for m in matches:
                    if line_y < content_bottom + 8:
                        c.setFillGray(C_MID)
                        c.setFont("Helvetica-Oblique", 8)
                        c.drawString(x + 8, content_bottom + 2, "... more matches")
                        break
                    desc = f"R{m.round_index or 1}  {_team_name(m.team_a_id, m.placeholder_side_a)} vs {_team_name(m.team_b_id, m.placeholder_side_b)}"
                    c.setFillGray(C_DARK)
                    c.setFont("Helvetica", 8)
                    c.drawString(x + 8, line_y, _clip(c, desc, "Helvetica", 8, card_w - 16))
                    line_y -= 10
                continue

            for rk_index, rk in enumerate(round_keys):
                matches_in_round = sorted(rounds_map[rk], key=lambda m: (m.sequence_in_round or 0, m.id))
                ry_top = content_top - (rk_index * row_h)
                ry_bottom = ry_top - row_h
                if ry_bottom < content_bottom:
                    break

                round_label_w = 76.0
                c.setFillGray(C_DARK)
                c.setFont("Helvetica-Bold", 8.5)
                c.drawCentredString(x + (round_label_w / 2.0), ry_bottom + (row_h / 2.0) - 3, f"Round {rk}")

                area_x = x + round_label_w + 6
                area_w = card_w - round_label_w - 12
                match_count = max(1, len(matches_in_round))
                gap = 8.0
                m_w = (area_w - (gap * (match_count - 1))) / match_count
                m_h = min(86.0, row_h - 8)
                m_y = ry_bottom + ((row_h - m_h) / 2.0)
                for mi, m in enumerate(matches_in_round):
                    mx = area_x + (mi * (m_w + gap))
                    _draw_rr_match_card(c, m, mx, m_y, m_w, m_h)

        _draw_footer(c)
        c.showPage()

    buffer = BytesIO()
    c = canvas.Canvas(buffer, pagesize=PRINT_PACKET_PAGE_SIZE)
    category_label = _PRINT_CATEGORY_LABEL.get(category, category.title())

    events_sorted = sorted(events, key=lambda e: (e.name or "").lower())
    rendered_any = False

    for event in events_sorted:
        event_matches = matches_by_event.get(event.id, [])
        wf = sorted(
            [m for m in event_matches if (m.match_type or "").upper() == "WF"],
            key=lambda m: (m.round_index or 0, m.sequence_in_round or 0, m.id),
        )
        rr = sorted(
            [m for m in event_matches if (m.match_type or "").upper() == "RR"],
            key=lambda m: (
                _pool_from_match_code(m.match_code or ""),
                m.round_index or 0,
                m.sequence_in_round or 0,
                m.id,
            ),
        )
        if wf:
            _draw_wf_page(c, event, wf, category_label)
            rendered_any = True
        if rr:
            _draw_rr_page(c, event, rr, category_label)
            rendered_any = True

    if not rendered_any:
        generated = datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC")
        _draw_header(
            c,
            f"{tournament.name} — {category_label} Draw Packet",
            f"Version #{version.version_number} ({version.status.upper()}) | {generated}",
        )
        c.setFont("Helvetica", 14)
        c.drawString(40, PRINT_PACKET_PAGE_SIZE[1] - 100, f"No {category_label.lower()} WF/RR matches found.")
        _draw_footer(c)
        c.showPage()

    c.save()
    return buffer.getvalue()


def generate_tournament_days(session: Session, tournament_id: int, start_date: date, end_date: date):
    """Generate tournament days for the date range"""
    current_date = start_date
    while current_date <= end_date:
        # Check if day already exists
        existing = session.exec(
            select(TournamentDay).where(
                TournamentDay.tournament_id == tournament_id, TournamentDay.date == current_date
            )
        ).first()

        if not existing:
            day = TournamentDay(
                tournament_id=tournament_id,
                date=current_date,
                is_active=True,
                start_time=time(8, 0),
                end_time=time(18, 0),
                courts_available=0,
            )
            session.add(day)
        current_date += timedelta(days=1)
    session.commit()


@router.get("/tournaments", response_model=List[TournamentResponse])
def list_tournaments(session: Session = Depends(get_session)):
    """List all tournaments"""
    tournaments = session.exec(select(Tournament)).all()
    return tournaments


@router.post("/tournaments", response_model=TournamentResponse, status_code=201)
def create_tournament(tournament_data: TournamentCreate, session: Session = Depends(get_session)):
    """Create a new tournament and auto-generate days"""
    tournament = Tournament(**tournament_data.model_dump())
    session.add(tournament)
    session.commit()
    session.refresh(tournament)

    # Auto-generate days
    generate_tournament_days(session, tournament.id, tournament.start_date, tournament.end_date)

    return tournament


def _latest_rw_os_import_id(session: Session, tournament_id: int) -> Optional[int]:
    return session.exec(
        select(TournamentImport.id)
        .where(TournamentImport.tournament_id == tournament_id)
        .order_by(TournamentImport.id.desc())
    ).first()


def _tournament_response(session: Session, tournament: Tournament) -> TournamentResponse:
    response = TournamentResponse.model_validate(tournament)
    return response.model_copy(update={"rw_os_import_id": _latest_rw_os_import_id(session, tournament.id)})


@router.get("/tournaments/{tournament_id}", response_model=TournamentResponse)
def get_tournament(tournament_id: int, session: Session = Depends(get_session)):
    """Get a tournament by ID"""
    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")
    return _tournament_response(session, tournament)


@router.get("/tournaments/{tournament_id}/who-knows-who-summary")
def get_tournament_who_knows_who_summary(tournament_id: int, session: Session = Depends(get_session)):
    """Tournament-wide RW-OS Who Knows Who graph vs current bracket placements."""
    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")
    from app.services.rw_os_wkw import build_tournament_wkw_graph_report

    return build_tournament_wkw_graph_report(session, tournament_id)


@router.get("/tournaments/{tournament_id}/print-packet/{category}.pdf")
def download_print_packet_pdf(
    tournament_id: int,
    category: str,
    session: Session = Depends(get_session),
):
    """Download a 32x24 B/W print packet PDF for one category."""
    cat = (category or "").strip().lower()
    if cat not in _PRINT_CATEGORY_LABEL:
        raise HTTPException(status_code=400, detail="category must be 'womens' or 'mixed'")

    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")

    version = _resolve_print_version(session, tournament)
    if not version:
        raise HTTPException(status_code=400, detail="No schedule version found for this tournament")

    events = session.exec(
        select(Event).where(
            Event.tournament_id == tournament_id,
            Event.category == cat,
        )
    ).all()
    event_ids = [e.id for e in events]

    matches = (
        session.exec(
            select(Match).where(
                Match.tournament_id == tournament_id,
                Match.schedule_version_id == version.id,
                Match.event_id.in_(event_ids),  # type: ignore
                Match.match_type.in_(["WF", "RR"]),  # type: ignore
            )
        ).all()
        if event_ids
        else []
    )
    matches_by_event: Dict[int, List[Match]] = {}
    for m in matches:
        matches_by_event.setdefault(m.event_id, []).append(m)

    match_ids = [m.id for m in matches]
    assignments = (
        session.exec(
            select(MatchAssignment).where(
                MatchAssignment.schedule_version_id == version.id,
                MatchAssignment.match_id.in_(match_ids),  # type: ignore
            )
        ).all()
        if match_ids
        else []
    )
    assignment_by_match = {a.match_id: a for a in assignments}

    slot_ids = list({a.slot_id for a in assignments})
    slots = session.exec(select(ScheduleSlot).where(ScheduleSlot.id.in_(slot_ids))).all() if slot_ids else []
    slot_map = {s.id: s for s in slots}

    team_ids = set()
    for m in matches:
        if m.team_a_id:
            team_ids.add(m.team_a_id)
        if m.team_b_id:
            team_ids.add(m.team_b_id)
    teams = session.exec(select(Team).where(Team.id.in_(list(team_ids)))).all() if team_ids else []
    team_map = {t.id: t for t in teams}

    try:
        pdf_bytes = _build_print_packet_pdf(
            tournament=tournament,
            category=cat,
            version=version,
            events=events,
            matches_by_event=matches_by_event,
            assignment_by_match=assignment_by_match,
            slot_map=slot_map,
            team_map=team_map,
        )
    except ModuleNotFoundError as exc:
        if "reportlab" in str(exc):
            raise HTTPException(status_code=500, detail="PDF dependency missing: reportlab") from exc
        raise

    safe_name = re.sub(r"[^A-Za-z0-9_-]+", "_", tournament.name).strip("_") or "tournament"
    filename = f"{safe_name}_{cat}_draw_packet.pdf"
    headers = {"Content-Disposition": f'attachment; filename="{filename}"'}
    return Response(content=pdf_bytes, media_type="application/pdf", headers=headers)


def _strip_schedule_order_from_tournament_events(session: Session, tournament_id: int) -> None:
    """Drop legacy per-draw schedule_order when tournament day event lists are updated."""
    events = session.exec(select(Event).where(Event.tournament_id == tournament_id)).all()
    for event in events:
        raw = event.schedule_profile_json
        if not raw or not str(raw).strip():
            continue
        try:
            data = json.loads(raw)
        except (TypeError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict) or "schedule_order" not in data:
            continue
        data = dict(data)
        data.pop("schedule_order", None)
        new_json = json.dumps(data)
        if new_json != raw:
            event.schedule_profile_json = new_json
            session.add(event)


@router.put("/tournaments/{tournament_id}", response_model=TournamentResponse)
def update_tournament(tournament_id: int, tournament_data: TournamentUpdate, session: Session = Depends(get_session)):
    """Update a tournament and manage days based on date range changes"""
    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")

    old_start = tournament.start_date
    old_end = tournament.end_date
    old_court_names = list(tournament.court_names or []) if tournament.court_names is not None else None

    # Update tournament fields
    update_data = tournament_data.model_dump(exclude_unset=True)
    for field, value in update_data.items():
        setattr(tournament, field, value)

    if "event_schedule_day_orders_json" in update_data:
        _strip_schedule_order_from_tournament_events(session, tournament_id)

    court_sync_stats: Optional[CourtSyncStats] = None
    if "court_names" in update_data:
        try:
            court_sync_stats = sync_court_names_to_drafts(
                session,
                tournament,
                old_names=old_court_names,
                new_names=tournament.court_names,
            )
        except ValueError as exc:
            session.rollback()
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    tournament.updated_at = datetime.utcnow()
    session.add(tournament)
    session.commit()

    # Handle date range changes
    new_start = tournament.start_date
    new_end = tournament.end_date

    if old_start != new_start or old_end != new_end:
        # Remove days outside the new range
        session.exec(
            select(TournamentDay)
            .where(TournamentDay.tournament_id == tournament_id)
            .where((TournamentDay.date < new_start) | (TournamentDay.date > new_end))
        )
        days_to_remove = session.exec(
            select(TournamentDay).where(
                TournamentDay.tournament_id == tournament_id,
                (TournamentDay.date < new_start) | (TournamentDay.date > new_end),
            )
        ).all()
        for day in days_to_remove:
            session.delete(day)

        # Add missing days for new range
        generate_tournament_days(session, tournament_id, new_start, new_end)

    session.refresh(tournament)
    response = _tournament_response(session, tournament)
    if court_sync_stats is not None and court_sync_stats.applied:
        response = response.model_copy(
            update={"court_sync": CourtSyncResponse(**court_sync_stats.as_dict())}
        )
    return response


def _towel_lookup_text(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    text_value = str(value).strip()
    return text_value or None


def _towel_lookup_identity(lookup: TemporaryPlayerLookup) -> Optional[Tuple[str, str, int]]:
    """Identity enforced by uq_rwos_lookup_source_identity.

    SQLite treats NULL index columns as distinct, so rows missing source,
    source_team_key, or lineup_slot are not collapsed. Whitespace around the
    source and team key is ignored because those rows are the same towel slot.
    """
    source = _towel_lookup_text(lookup.source)
    source_team_key = _towel_lookup_text(lookup.source_team_key)
    if source is None or source_team_key is None or lookup.lineup_slot is None:
        return None
    return (source, source_team_key, int(lookup.lineup_slot))


def _dedupe_towel_lookups_for_copy(lookups: List[TemporaryPlayerLookup]) -> List[TemporaryPlayerLookup]:
    """Keep one row per RW-OS towel identity so duplicate does not hit the unique index."""
    chosen: Dict[Tuple[str, str, int], TemporaryPlayerLookup] = {}
    by_rw_id: Dict[str, TemporaryPlayerLookup] = {}
    passthrough: List[TemporaryPlayerLookup] = []
    for lookup in lookups:
        rw_id = (lookup.source_rw_id or "").strip()
        if rw_id:
            existing_rw = by_rw_id.get(rw_id)
            if existing_rw is None or _towel_lookup_is_newer(lookup, existing_rw):
                by_rw_id[rw_id] = lookup
            continue
        identity = _towel_lookup_identity(lookup)
        if identity is None:
            passthrough.append(lookup)
            continue
        existing = chosen.get(identity)
        if existing is None or _towel_lookup_is_newer(lookup, existing):
            chosen[identity] = lookup
    return passthrough + list(chosen.values()) + list(by_rw_id.values())


def _towel_lookup_stamp(lookup: TemporaryPlayerLookup) -> Tuple[datetime, int]:
    value = lookup.updated_at or lookup.created_at or datetime.min
    if value.tzinfo is not None:
        value = value.replace(tzinfo=None)
    return (value, lookup.id or 0)


def _towel_lookup_is_newer(candidate: TemporaryPlayerLookup, existing: TemporaryPlayerLookup) -> bool:
    return _towel_lookup_stamp(candidate) >= _towel_lookup_stamp(existing)


def _is_towel_lookup_identity_conflict(exc: IntegrityError) -> bool:
    message = str(exc).lower()
    if "temporary_player_lookup" not in message:
        return False
    if "source_rw_id" in message:
        return True
    return "source_team_key" in message and "lineup_slot" in message


def _checkin_stamp(row) -> Tuple[datetime, int]:
    value = getattr(row, "updated_at", None) or getattr(row, "checked_in_at", None) or datetime.min
    if getattr(value, "tzinfo", None) is not None:
        value = value.replace(tzinfo=None)
    return (value, getattr(row, "id", None) or 0)


def _dedupe_match_checkins_for_copy(rows: List[MatchCheckIn]) -> List[MatchCheckIn]:
    """Keep one check-in per version/match/side (source may predate the unique index)."""
    chosen: Dict[Tuple[int, int, str], MatchCheckIn] = {}
    for row in rows:
        key = (row.schedule_version_id, row.match_id, (row.side or "").upper())
        current = chosen.get(key)
        if current is None or _checkin_stamp(row) >= _checkin_stamp(current):
            chosen[key] = row
    return list(chosen.values())


def _dedupe_player_checkins_for_copy(rows: List[MatchPlayerCheckIn]) -> List[MatchPlayerCheckIn]:
    """Keep one player check-in per version/match/side/player."""
    chosen: Dict[Tuple[int, int, str, int], MatchPlayerCheckIn] = {}
    for row in rows:
        key = (row.schedule_version_id, row.match_id, (row.side or "").upper(), row.player_id)
        current = chosen.get(key)
        if current is None or _checkin_stamp(row) >= _checkin_stamp(current):
            chosen[key] = row
    return list(chosen.values())


def _is_match_checkin_conflict(exc: IntegrityError) -> bool:
    message = str(exc).lower()
    return "matchcheckin" in message and (
        "schedule_version_id" in message or "uq_matchcheckin_version_match_side" in message
    )


def _is_player_checkin_conflict(exc: IntegrityError) -> bool:
    message = str(exc).lower()
    return "matchplayercheckin" in message and (
        "schedule_version_id" in message or "uq_matchplayercheckin_version_match_side_player" in message
    )


def _reset_duplicated_desk_play_state(session: Session, tournament_id: int) -> None:
    """Ensure a duplicated tournament starts the Check-In desk on the first slot."""
    tournament = session.get(Tournament, tournament_id)
    if tournament is not None:
        tournament.desk_management_mode = "checkin_management"
        session.add(tournament)

    matches = session.exec(select(Match).where(Match.tournament_id == tournament_id)).all()
    for match in matches:
        match.runtime_status = "SCHEDULED"
        match.status = "scheduled"
        match.score_json = None
        match.winner_team_id = None
        match.started_at = None
        match.completed_at = None
        match.checkin_reset_pending = False
        match.court_queued = False
        match.start_held = False
        session.add(match)

    for row in session.exec(select(MatchCheckIn).where(MatchCheckIn.tournament_id == tournament_id)).all():
        session.delete(row)
    for row in session.exec(
        select(MatchPlayerCheckIn).where(MatchPlayerCheckIn.tournament_id == tournament_id)
    ).all():
        session.delete(row)
    for row in session.exec(
        select(OpeningSlotRelease).where(OpeningSlotRelease.tournament_id == tournament_id)
    ).all():
        session.delete(row)
    _delete_if_present(
        session,
        "DELETE FROM deskdayrun WHERE tournament_id = :tournament_id",
        {"tournament_id": tournament_id},
    )


@router.post("/tournaments/{tournament_id}/duplicate", response_model=TournamentResponse, status_code=201)
def duplicate_tournament(tournament_id: int, session: Session = Depends(get_session)):
    """
    Exact deep-duplicate of tournament setup at click time.

    Copies teams (including partnership copies), draws, schedule, assignments,
    photos, towels, and RW-OS import/draw-plan state. Desk play state starts
    clean: no check-ins, no opening-slot releases, no scores/winners, so the
    Check-In board matches a fresh day on the same draw. Unique-index
    collisions only rename/clear the conflicting field; teams are never merged.
    """
    try:
        source_tournament = session.get(Tournament, tournament_id)
        if not source_tournament:
            raise HTTPException(status_code=404, detail="Tournament not found")
        # A previous delete can leave child rows behind. SQLite then reuses the
        # freed ids, so those rows would attach to this new copy.
        _delete_orphaned_tournament_rows(session)

        # 1) Create destination tournament shell (exact config snapshot).
        new_tournament = Tournament(
            name=f"{source_tournament.name} (Copy)",
            location=source_tournament.location,
            timezone=source_tournament.timezone,
            start_date=source_tournament.start_date,
            end_date=source_tournament.end_date,
            notes=source_tournament.notes,
            use_time_windows=source_tournament.use_time_windows,
            desk_management_mode="checkin_management",
            shared_screen_config_json=source_tournament.shared_screen_config_json,
            court_names=list(source_tournament.court_names or []),
            source_rw_os_tournament_id=source_tournament.source_rw_os_tournament_id,
            source_rw_os_organization_slug=source_tournament.source_rw_os_organization_slug,
            duplicated_from_tournament_id=source_tournament.id,
        )
        session.add(new_tournament)
        session.flush()
        _delete_if_present(
            session,
            "DELETE FROM trophydistribution WHERE tournament_id = :tournament_id",
            {"tournament_id": new_tournament.id},
        )
        _delete_if_present(
            session,
            "DELETE FROM matchscorecorrection WHERE tournament_id = :tournament_id",
            {"tournament_id": new_tournament.id},
        )
        _delete_if_present(
            session,
            "DELETE FROM courtavailabilityoverride WHERE tournament_id = :tournament_id",
            {"tournament_id": new_tournament.id},
        )
        _delete_if_present(
            session,
            "DELETE FROM courtavailabilityclosure WHERE tournament_id = :tournament_id",
            {"tournament_id": new_tournament.id},
        )

        source_days = session.exec(select(TournamentDay).where(TournamentDay.tournament_id == tournament_id)).all()
        source_windows = session.exec(
            select(TournamentTimeWindow).where(TournamentTimeWindow.tournament_id == tournament_id)
        ).all()
        source_events = session.exec(select(Event).where(Event.tournament_id == tournament_id)).all()
        source_versions = session.exec(
            select(ScheduleVersion)
            .where(ScheduleVersion.tournament_id == tournament_id)
            .order_by(ScheduleVersion.version_number.asc(), ScheduleVersion.id.asc())
        ).all()
        source_slots = session.exec(select(ScheduleSlot).where(ScheduleSlot.tournament_id == tournament_id)).all()
        source_matches = session.exec(select(Match).where(Match.tournament_id == tournament_id)).all()
        source_court_state = session.exec(
            select(TournamentCourtState).where(TournamentCourtState.tournament_id == tournament_id)
        ).all()
        source_sms_settings = session.exec(
            select(TournamentSmsSettings).where(TournamentSmsSettings.tournament_id == tournament_id)
        ).first()
        source_sms_templates = session.exec(select(SmsTemplate).where(SmsTemplate.tournament_id == tournament_id)).all()

        source_event_ids = [e.id for e in source_events if e.id is not None]
        source_teams = (
            session.exec(
                select(Team).where(Team.event_id.in_(source_event_ids))  # type: ignore
            ).all()
            if source_event_ids
            else []
        )
        source_team_ids = [t.id for t in source_teams if t.id is not None]

        source_avoid_edges = (
            session.exec(
                select(TeamAvoidEdge).where(TeamAvoidEdge.event_id.in_(source_event_ids))  # type: ignore
            ).all()
            if source_event_ids
            else []
        )

        source_players = session.exec(select(Player).where(Player.tournament_id == tournament_id)).all()
        source_towel_lookups = session.exec(
            select(TemporaryPlayerLookup).where(TemporaryPlayerLookup.tournament_id == tournament_id)
        ).all()
        source_team_players = (
            session.exec(
                select(TeamPlayer).where(TeamPlayer.team_id.in_(source_team_ids))  # type: ignore
            ).all()
            if source_team_ids
            else []
        )
        source_official_photos = session.exec(
            select(TeamOfficialPhoto).where(TeamOfficialPhoto.tournament_id == tournament_id)
        ).all()
        source_imports = session.exec(
            select(TournamentImport).where(TournamentImport.tournament_id == tournament_id)
        ).all()
        source_draw_plans = session.exec(
            select(TournamentDrawPlan).where(TournamentDrawPlan.tournament_id == tournament_id)
        ).all()

        event_has_wf: Dict[int, bool] = {}
        for match in source_matches:
            if match.event_id is None:
                continue
            if (match.match_type or "").upper() == "WF":
                event_has_wf[match.event_id] = True

        source_version_ids = [v.id for v in source_versions if v.id is not None]

        source_assignments = (
            session.exec(
                select(MatchAssignment).where(
                    MatchAssignment.schedule_version_id.in_(source_version_ids)  # type: ignore
                )
            ).all()
            if source_version_ids
            else []
        )
        source_match_locks = (
            session.exec(
                select(MatchLock).where(
                    MatchLock.schedule_version_id.in_(source_version_ids)  # type: ignore
                )
            ).all()
            if source_version_ids
            else []
        )
        source_slot_locks = (
            session.exec(
                select(SlotLock).where(
                    SlotLock.schedule_version_id.in_(source_version_ids)  # type: ignore
                )
            ).all()
            if source_version_ids
            else []
        )
        source_policy_runs = (
            session.exec(
                select(PolicyRun).where(
                    PolicyRun.schedule_version_id.in_(source_version_ids)  # type: ignore
                )
            ).all()
            if source_version_ids
            else []
        )

        # 2) Copy day/time-window metadata.
        for day in source_days:
            session.add(
                TournamentDay(
                    tournament_id=new_tournament.id,  # type: ignore[arg-type]
                    date=day.date,
                    is_active=day.is_active,
                    start_time=day.start_time,
                    end_time=day.end_time,
                    courts_available=day.courts_available,
                )
            )
        for window in source_windows:
            session.add(
                TournamentTimeWindow(
                    tournament_id=new_tournament.id,  # type: ignore[arg-type]
                    day_date=window.day_date,
                    start_time=window.start_time,
                    end_time=window.end_time,
                    courts_available=window.courts_available,
                    extra_courts=window.extra_courts,
                    block_minutes=window.block_minutes,
                    label=window.label,
                    is_active=window.is_active,
                )
            )

        # 3) Copy event + team graph.
        event_id_map: dict[int, int] = {}
        for event in source_events:
            if event.id is None:
                continue
            cloned = Event(
                tournament_id=new_tournament.id,  # type: ignore[arg-type]
                category=event.category,
                name=event.name,
                team_count=event.team_count,
                notes=event.notes,
                draw_plan_json=event.draw_plan_json,
                draw_plan_version=event.draw_plan_version,
                draw_status=event.draw_status,
                wf_block_minutes=event.wf_block_minutes,
                standard_block_minutes=event.standard_block_minutes,
                guarantee_selected=event.guarantee_selected,
                schedule_profile_json=event.schedule_profile_json,
                court_assignment_by_date_json=event.court_assignment_by_date_json,
            )
            session.add(cloned)
            session.flush()
            event_id_map[event.id] = cloned.id  # type: ignore[index]

        remapped_day_orders = remap_event_schedule_day_orders_json(
            getattr(source_tournament, "event_schedule_day_orders_json", None),
            event_id_map,
        )
        if remapped_day_orders:
            new_tournament.event_schedule_day_orders_json = remapped_day_orders
            session.add(new_tournament)

        team_id_map: dict[int, int] = {}
        for team in sorted(source_teams, key=_clone_team_sort_key):
            if team.id is None:
                continue
            mapped_event_id = event_id_map.get(team.event_id)
            if mapped_event_id is None:
                continue
            # Exact snapshot: keep every source team row, including (N) copies and
            # source_team_key. Only mutate name/seed/key when a unique index forces it.
            base_name = (team.name or "").strip() or f"Team {team.id}"
            candidate_name = base_name
            candidate_seed = team.seed
            candidate_source_key = team.source_team_key
            suffix = 2

            cloned: Optional[Team] = None
            while True:
                trial = Team(
                    event_id=mapped_event_id,
                    name=candidate_name,
                    seed=candidate_seed,
                    rating=team.rating,
                    registration_timestamp=team.registration_timestamp,
                    wf_group_index=team.wf_group_index,
                    avoid_group=team.avoid_group,
                    display_name=team.display_name,
                    player1_cellphone=team.player1_cellphone,
                    player1_email=team.player1_email,
                    player2_cellphone=team.player2_cellphone,
                    player2_email=team.player2_email,
                    p1_cell=team.p1_cell,
                    p1_email=team.p1_email,
                    p2_cell=team.p2_cell,
                    p2_email=team.p2_email,
                    is_defaulted=team.is_defaulted,
                    notes=team.notes,
                    source_team_key=candidate_source_key,
                    player1_rw_id=team.player1_rw_id,
                    player2_rw_id=team.player2_rw_id,
                    created_at=team.created_at,
                )
                try:
                    with session.begin_nested():
                        session.add(trial)
                        session.flush()
                    cloned = trial
                    break
                except IntegrityError as e:
                    msg = str(e).lower()
                    if "team.event_id, team.name" in msg or "uq_event_team_name" in msg:
                        candidate_name = f"{base_name} ({suffix})"
                        suffix += 1
                        continue
                    if ("team.event_id, team.seed" in msg or "uq_event_seed" in msg) and candidate_seed is not None:
                        candidate_seed = None
                        continue
                    if (
                        "team.event_id, team.source_team_key" in msg or "uq_event_source_team_key" in msg
                    ) and candidate_source_key is not None:
                        candidate_source_key = f"{candidate_source_key}__copy_{team.id}"
                        continue
                    raise

            if cloned is None:
                raise HTTPException(status_code=500, detail="Failed to clone team row")
            team_id_map[team.id] = cloned.id  # type: ignore[index]

        for edge in source_avoid_edges:
            mapped_event_id = event_id_map.get(edge.event_id)
            mapped_a = team_id_map.get(edge.team_id_a)
            mapped_b = team_id_map.get(edge.team_id_b)
            if mapped_event_id is None or mapped_a is None or mapped_b is None:
                continue
            session.add(
                TeamAvoidEdge(
                    event_id=mapped_event_id,
                    team_id_a=min(mapped_a, mapped_b),
                    team_id_b=max(mapped_a, mapped_b),
                    reason=edge.reason,
                    created_at=edge.created_at,
                )
            )

        # 4) Copy player/contact graph used by SMS/player targeting.
        player_id_map: dict[int, int] = {}
        used_player_phones: set[str] = set()
        for player in source_players:
            if player.id is None:
                continue
            candidate_phone = (player.phone_e164 or "").strip() or None
            if candidate_phone and candidate_phone in used_player_phones:
                candidate_phone = None

            cloned: Optional[Player] = None
            while True:
                trial = Player(
                    tournament_id=new_tournament.id,  # type: ignore[arg-type]
                    full_name=player.full_name,
                    display_name=player.display_name,
                    phone_e164=candidate_phone,
                    email=player.email,
                    sms_consent_status=player.sms_consent_status,
                    sms_consent_source=player.sms_consent_source,
                    sms_consent_updated_at=player.sms_consent_updated_at,
                    sms_consented_at=player.sms_consented_at,
                    sms_opted_out_at=player.sms_opted_out_at,
                    created_at=player.created_at,
                    updated_at=player.updated_at,
                )
                try:
                    with session.begin_nested():
                        session.add(trial)
                        session.flush()
                    cloned = trial
                    break
                except IntegrityError as e:
                    msg = str(e).lower()
                    if (
                        "player.tournament_id, player.phone_e164" in msg or "uq_player_tournament_phone" in msg
                    ) and candidate_phone is not None:
                        candidate_phone = None
                        continue
                    raise

            if cloned is None:
                raise HTTPException(status_code=500, detail="Failed to clone player row")
            if candidate_phone:
                used_player_phones.add(candidate_phone)
            player_id_map[player.id] = cloned.id  # type: ignore[index]

        for link in source_team_players:
            mapped_team_id = team_id_map.get(link.team_id)
            mapped_player_id = player_id_map.get(link.player_id)
            if mapped_team_id is None or mapped_player_id is None:
                continue
            session.add(
                TeamPlayer(
                    team_id=mapped_team_id,
                    player_id=mapped_player_id,
                    lineup_slot=link.lineup_slot,
                    role=link.role,
                    is_primary_contact=link.is_primary_contact,
                    created_at=link.created_at,
                    updated_at=link.updated_at,
                )
            )

        # Newest first, so a later unique-index collision keeps the latest towel.
        towel_rows = sorted(
            _dedupe_towel_lookups_for_copy(list(source_towel_lookups)),
            key=_towel_lookup_stamp,
            reverse=True,
        )
        for lookup in towel_rows:
            mapped_player_id = player_id_map.get(lookup.player_id) if lookup.player_id else None
            try:
                with session.begin_nested():
                    session.add(
                        TemporaryPlayerLookup(
                            tournament_id=new_tournament.id,  # type: ignore[arg-type]
                            player_id=mapped_player_id,
                            source_name=lookup.source_name,
                            normalized_name=lookup.normalized_name,
                            source_phone=lookup.source_phone,
                            normalized_phone=lookup.normalized_phone,
                            source_email=lookup.source_email,
                            normalized_email=lookup.normalized_email,
                            towel_color=lookup.towel_color,
                            report_url=lookup.report_url,
                            source=lookup.source,
                            source_team_key=lookup.source_team_key,
                            lineup_slot=lookup.lineup_slot,
                            source_rw_id=lookup.source_rw_id,
                            created_at=lookup.created_at,
                            updated_at=lookup.updated_at,
                        )
                    )
                    session.flush()
            except IntegrityError as exc:
                if not _is_towel_lookup_identity_conflict(exc):
                    raise

        # 5) Copy schedule graph (versions -> slots/matches -> assignments/locks).
        version_id_map: dict[int, int] = {}
        for version in source_versions:
            if version.id is None:
                continue
            cloned = ScheduleVersion(
                tournament_id=new_tournament.id,  # type: ignore[arg-type]
                version_number=version.version_number,
                status=version.status,
                created_at=version.created_at,
                created_by=version.created_by,
                notes=version.notes,
                finalized_at=version.finalized_at,
                finalized_checksum=version.finalized_checksum,
            )
            session.add(cloned)
            session.flush()
            version_id_map[version.id] = cloned.id  # type: ignore[index]

        slot_id_map: dict[int, int] = {}
        for slot in source_slots:
            if slot.id is None:
                continue
            mapped_version_id = version_id_map.get(slot.schedule_version_id)
            if mapped_version_id is None:
                continue
            cloned = ScheduleSlot(
                tournament_id=new_tournament.id,  # type: ignore[arg-type]
                schedule_version_id=mapped_version_id,
                day_date=slot.day_date,
                start_time=slot.start_time,
                end_time=slot.end_time,
                court_number=slot.court_number,
                court_label=slot.court_label,
                block_minutes=slot.block_minutes,
                label=slot.label,
                is_active=slot.is_active,
                is_manual_only=slot.is_manual_only,
            )
            session.add(cloned)
            session.flush()
            slot_id_map[slot.id] = cloned.id  # type: ignore[index]

        match_id_map: dict[int, int] = {}
        pending_match_source_links: List[tuple[Match, Optional[int], Optional[int]]] = []
        for match in source_matches:
            if match.id is None:
                continue
            mapped_event_id = event_id_map.get(match.event_id)
            mapped_version_id = version_id_map.get(match.schedule_version_id)
            if mapped_event_id is None or mapped_version_id is None:
                continue
            # Fresh desk: keep R1 (and non-feeder) team slots; clear advanced
            # slots that only exist because play already happened on the source.
            team_a_id = team_id_map.get(match.team_a_id) if match.team_a_id else None
            team_b_id = team_id_map.get(match.team_b_id) if match.team_b_id else None
            has_wf = event_has_wf.get(match.event_id, False)
            is_wf_round_one = (match.match_type or "").upper() == "WF" and int(match.round_index or 1) == 1
            if has_wf and not is_wf_round_one:
                team_a_id = None
                team_b_id = None
            else:
                if match.source_match_a_id is not None:
                    team_a_id = None
                if match.source_match_b_id is not None:
                    team_b_id = None
            cloned = Match(
                tournament_id=new_tournament.id,  # type: ignore[arg-type]
                event_id=mapped_event_id,
                schedule_version_id=mapped_version_id,
                match_code=match.match_code,
                match_type=match.match_type,
                round_number=match.round_number,
                round_index=match.round_index,
                sequence_in_round=match.sequence_in_round,
                duration_minutes=match.duration_minutes,
                consolation_tier=match.consolation_tier,
                placement_type=match.placement_type,
                team_a_id=team_a_id,
                team_b_id=team_b_id,
                placeholder_side_a=match.placeholder_side_a,
                placeholder_side_b=match.placeholder_side_b,
                preferred_day=match.preferred_day,
                source_match_a_id=None,
                source_match_b_id=None,
                source_a_role=match.source_a_role,
                source_b_role=match.source_b_role,
                status="scheduled",
                created_at=match.created_at,
                runtime_status="SCHEDULED",
                score_json=None,
                winner_team_id=None,
                started_at=None,
                completed_at=None,
                checkin_reset_pending=False,
                court_queued=False,
                start_held=False,
            )
            session.add(cloned)
            session.flush()
            match_id_map[match.id] = cloned.id  # type: ignore[index]
            pending_match_source_links.append((cloned, match.source_match_a_id, match.source_match_b_id))

        for cloned_match, old_a_id, old_b_id in pending_match_source_links:
            cloned_match.source_match_a_id = match_id_map.get(old_a_id) if old_a_id else None
            cloned_match.source_match_b_id = match_id_map.get(old_b_id) if old_b_id else None
            session.add(cloned_match)

        mapped_assignments: List[MatchAssignment] = []
        for assignment in source_assignments:
            mapped_version_id = version_id_map.get(assignment.schedule_version_id)
            mapped_match_id = match_id_map.get(assignment.match_id)
            mapped_slot_id = slot_id_map.get(assignment.slot_id)
            if mapped_version_id is None or mapped_match_id is None or mapped_slot_id is None:
                continue
            mapped_assignments.append(
                MatchAssignment(
                    schedule_version_id=mapped_version_id,
                    match_id=mapped_match_id,
                    slot_id=mapped_slot_id,
                    assigned_at=assignment.assigned_at,
                    assigned_by=assignment.assigned_by,
                    locked=assignment.locked,
                )
            )
        for assignment in _one_assignment_per_match(mapped_assignments):
            create_owned_assignment(
                session,
                tournament_id=new_tournament.id,
                schedule_version_id=assignment.schedule_version_id,
                match_id=assignment.match_id,
                slot_id=assignment.slot_id,
                assigned_at=assignment.assigned_at,
                assigned_by=assignment.assigned_by,
                locked=assignment.locked,
            )

        cloned_assignments = session.exec(
            select(MatchAssignment).where(
                MatchAssignment.schedule_version_id.in_(list(version_id_map.values()))  # type: ignore[arg-type]
            )
        ).all()
        _record_start_over_baseline_assignments(
            session,
            tournament_id=new_tournament.id,  # type: ignore[arg-type]
            assignments=cloned_assignments,
        )

        for lock in source_match_locks:
            mapped_version_id = version_id_map.get(lock.schedule_version_id)
            mapped_match_id = match_id_map.get(lock.match_id)
            mapped_slot_id = slot_id_map.get(lock.slot_id)
            if mapped_version_id is None or mapped_match_id is None or mapped_slot_id is None:
                continue
            session.add(
                MatchLock(
                    schedule_version_id=mapped_version_id,
                    match_id=mapped_match_id,
                    slot_id=mapped_slot_id,
                    created_at=lock.created_at,
                    created_by=lock.created_by,
                )
            )

        for lock in source_slot_locks:
            mapped_version_id = version_id_map.get(lock.schedule_version_id)
            mapped_slot_id = slot_id_map.get(lock.slot_id)
            if mapped_version_id is None or mapped_slot_id is None:
                continue
            session.add(
                SlotLock(
                    schedule_version_id=mapped_version_id,
                    slot_id=mapped_slot_id,
                    status=lock.status,
                    created_at=lock.created_at,
                )
            )

        for run in source_policy_runs:
            mapped_version_id = version_id_map.get(run.schedule_version_id)
            if mapped_version_id is None:
                continue
            session.add(
                PolicyRun(
                    tournament_id=new_tournament.id,  # type: ignore[arg-type]
                    schedule_version_id=mapped_version_id,
                    day_date=run.day_date,
                    policy_version=run.policy_version,
                    created_at=run.created_at,
                    input_hash=run.input_hash,
                    output_hash=run.output_hash,
                    ok=run.ok,
                    total_assigned=run.total_assigned,
                    total_failed=run.total_failed,
                    total_reserved_spares=run.total_reserved_spares,
                    duration_ms=run.duration_ms,
                    snapshot_json=run.snapshot_json,
                )
            )

        # 6) Copy desk/UI state and SMS config artifacts.
        for row in source_court_state:
            session.add(
                TournamentCourtState(
                    tournament_id=new_tournament.id,  # type: ignore[arg-type]
                    court_label=row.court_label,
                    is_closed=False,
                    note=None,
                    updated_at=row.updated_at,
                )
            )

        if source_sms_settings:
            existing_sms_settings = session.exec(
                select(TournamentSmsSettings).where(
                    TournamentSmsSettings.tournament_id == new_tournament.id  # type: ignore[arg-type]
                )
            ).first()
            if existing_sms_settings:
                existing_sms_settings.auto_first_match = False
                existing_sms_settings.auto_post_match_next = False
                existing_sms_settings.auto_on_deck = False
                existing_sms_settings.auto_up_next = False
                existing_sms_settings.auto_court_change = False
                existing_sms_settings.texts_enabled = False
                existing_sms_settings.delivery_mode = getattr(source_sms_settings, "delivery_mode", "live")
                existing_sms_settings.test_mode = source_sms_settings.test_mode
                existing_sms_settings.test_allowlist = source_sms_settings.test_allowlist
                existing_sms_settings.redirect_phone = getattr(source_sms_settings, "redirect_phone", None)
                existing_sms_settings.player_contacts_only = source_sms_settings.player_contacts_only
                existing_sms_settings.updated_at = source_sms_settings.updated_at
                session.add(existing_sms_settings)
            else:
                session.add(
                    TournamentSmsSettings(
                        tournament_id=new_tournament.id,  # type: ignore[arg-type]
                        auto_first_match=False,
                        auto_post_match_next=False,
                        auto_on_deck=False,
                        auto_up_next=False,
                        auto_court_change=False,
                        texts_enabled=False,
                        delivery_mode=getattr(source_sms_settings, "delivery_mode", "live"),
                        test_mode=source_sms_settings.test_mode,
                        test_allowlist=source_sms_settings.test_allowlist,
                        redirect_phone=getattr(source_sms_settings, "redirect_phone", None),
                        player_contacts_only=source_sms_settings.player_contacts_only,
                        created_at=source_sms_settings.created_at,
                        updated_at=source_sms_settings.updated_at,
                    )
                )
        else:
            session.add(
                TournamentSmsSettings(
                    tournament_id=new_tournament.id,  # type: ignore[arg-type]
                    texts_enabled=False,
                    auto_court_change=False,
                )
            )

        # Source data may contain historical duplicate message types; keep the
        # latest template per type and upsert into the destination tournament.
        source_templates_by_type: Dict[str, SmsTemplate] = {}
        for template in source_sms_templates:
            message_type_key = (template.message_type or "").strip()
            if not message_type_key:
                continue
            existing = source_templates_by_type.get(message_type_key)
            if existing is None:
                source_templates_by_type[message_type_key] = template
                continue
            existing_sort = existing.updated_at or existing.created_at or datetime.min
            candidate_sort = template.updated_at or template.created_at or datetime.min
            if candidate_sort >= existing_sort:
                source_templates_by_type[message_type_key] = template

        for message_type, template in source_templates_by_type.items():
            try:
                with session.begin_nested():
                    session.add(
                        SmsTemplate(
                            tournament_id=new_tournament.id,  # type: ignore[arg-type]
                            message_type=message_type,
                            template_body=template.template_body,
                            is_active=template.is_active,
                            created_at=template.created_at,
                            updated_at=template.updated_at,
                        )
                    )
                    session.flush()
            except IntegrityError as e:
                msg = str(e).lower()
                if (
                    "sms_template.tournament_id, sms_template.message_type" not in msg
                    and "uq_sms_template_tournament_message_type" not in msg
                ):
                    raise
                existing_template = session.exec(
                    select(SmsTemplate).where(
                        SmsTemplate.tournament_id == new_tournament.id,  # type: ignore[arg-type]
                        SmsTemplate.message_type == message_type,
                    )
                ).first()
                if not existing_template:
                    raise
                existing_template.template_body = template.template_body
                existing_template.is_active = template.is_active
                existing_template.updated_at = template.updated_at
                session.add(existing_template)

        for photo in source_official_photos:
            mapped_team_id = team_id_map.get(photo.team_id)
            if mapped_team_id is None:
                continue
            session.add(
                TeamOfficialPhoto(
                    team_id=mapped_team_id,
                    tournament_id=new_tournament.id,  # type: ignore[arg-type]
                    storage_key=photo.storage_key,
                    content_type=photo.content_type,
                    byte_size=photo.byte_size,
                    photographer_user_id=photo.photographer_user_id,
                    last_client_upload_id=photo.last_client_upload_id,
                    captured_at=photo.captured_at,
                    updated_at=photo.updated_at,
                )
            )

        import_id_map: dict[int, int] = {}
        for imported in source_imports:
            if imported.id is None:
                continue
            cloned_import = TournamentImport(
                tournament_id=new_tournament.id,  # type: ignore[arg-type]
                organization_slug=imported.organization_slug,
                source_tournament_id=imported.source_tournament_id,
                event_name=imported.event_name,
                event_date=imported.event_date,
                imported_at=imported.imported_at,
                source_updated_at=imported.source_updated_at,
                source_version=imported.source_version,
                source_team_count=imported.source_team_count,
                source_hash=imported.source_hash,
                snapshot_json=imported.snapshot_json,
                waitlist_json=imported.waitlist_json,
                validation_status=imported.validation_status,
                validation_issues_json=imported.validation_issues_json,
                refresh_diff_json=imported.refresh_diff_json,
                plan_status=imported.plan_status,
                forecast_json=imported.forecast_json,
                approved_source_hash=imported.approved_source_hash,
                approved_at=imported.approved_at,
                created_at=imported.created_at,
                updated_at=imported.updated_at,
            )
            session.add(cloned_import)
            session.flush()
            import_id_map[imported.id] = cloned_import.id  # type: ignore[index]

        for plan in source_draw_plans:
            mapped_import_id = import_id_map.get(plan.import_id)
            if mapped_import_id is None:
                continue
            session.add(
                TournamentDrawPlan(
                    import_id=mapped_import_id,
                    tournament_id=new_tournament.id,  # type: ignore[arg-type]
                    draw_kind=plan.draw_kind,
                    draw_label=plan.draw_label,
                    team_count=plan.team_count,
                    option_key=plan.option_key,
                    is_recommended=plan.is_recommended,
                    approved=plan.approved,
                    option_json=plan.option_json,
                    brackets_json=plan.brackets_json,
                    created_at=plan.created_at,
                    updated_at=plan.updated_at,
                )
            )

        # Preserve the source tournament's public version pointer if possible.
        source_public_version_id = source_tournament.public_schedule_version_id
        if source_public_version_id is not None:
            new_tournament.public_schedule_version_id = version_id_map.get(source_public_version_id)
            session.add(new_tournament)

        # Belt-and-suspenders: never inherit mid-day Check-In / Ready To Go progress.
        _reset_duplicated_desk_play_state(session, new_tournament.id)  # type: ignore[arg-type]

        session.commit()
        session.refresh(new_tournament)

        return new_tournament
    except HTTPException:
        raise
    except Exception as e:
        session.rollback()
        raise HTTPException(status_code=500, detail=f"Failed to duplicate tournament: {str(e)}")


def _delete_if_present(session: Session, statement: str, params: Optional[dict] = None) -> None:
    """Run one cleanup statement. A missing table on an older database is skipped."""
    try:
        with session.begin_nested():
            session.execute(text(statement), params or {})
    except OperationalError as exc:
        message = str(exc).lower()
        if "no such table" in message or "does not exist" in message:
            return
        raise


def _delete_orphaned_tournament_rows(session: Session) -> None:
    """Drop child rows whose parent was already deleted.

    SQLite reuses the highest freed id. Without this, a new copy can inherit
    the previous copy's day run, players, and team memberships.
    """
    statements = [
        "DELETE FROM team_player WHERE team_id NOT IN (SELECT id FROM team)",
        "DELETE FROM team_avoid_edge WHERE event_id NOT IN (SELECT id FROM event)",
        "DELETE FROM team WHERE event_id NOT IN (SELECT id FROM event)",
        "DELETE FROM player WHERE tournament_id NOT IN (SELECT id FROM tournament)",
        "DELETE FROM player_note WHERE tournament_id NOT IN (SELECT id FROM tournament)",
        "DELETE FROM trophydistribution WHERE tournament_id NOT IN (SELECT id FROM tournament)",
        "DELETE FROM matchscorecorrection WHERE tournament_id NOT IN (SELECT id FROM tournament)",
        "DELETE FROM courtavailabilityoverride WHERE tournament_id NOT IN (SELECT id FROM tournament)",
        "DELETE FROM courtavailabilityclosure WHERE tournament_id NOT IN (SELECT id FROM tournament)",
        "DELETE FROM deskdayrun WHERE tournament_id NOT IN (SELECT id FROM tournament) OR schedule_version_id NOT IN (SELECT id FROM scheduleversion)",
        "DELETE FROM openingslotrelease WHERE tournament_id NOT IN (SELECT id FROM tournament)",
        "DELETE FROM matchplayercheckin WHERE tournament_id NOT IN (SELECT id FROM tournament)",
        "DELETE FROM matchcheckin WHERE tournament_id NOT IN (SELECT id FROM tournament)",
        "DELETE FROM tournamentcourtstate WHERE tournament_id NOT IN (SELECT id FROM tournament)",
        "DELETE FROM sms_log WHERE tournament_id NOT IN (SELECT id FROM tournament)",
        "DELETE FROM temporary_player_lookup WHERE tournament_id NOT IN (SELECT id FROM tournament)",
        "DELETE FROM team_official_photo WHERE tournament_id NOT IN (SELECT id FROM tournament)",
        "DELETE FROM courtdispatchlock WHERE schedule_version_id NOT IN (SELECT id FROM scheduleversion)",
    ]
    for statement in statements:
        _delete_if_present(session, statement)


def _purge_tournament_owned_rows(session: Session, tournament_id: int) -> None:
    """Remove every operational and roster row owned by one tournament."""
    params = {"tournament_id": tournament_id}
    for statement in (
        "DELETE FROM trophydistribution WHERE tournament_id = :tournament_id",
        "DELETE FROM matchscorecorrection WHERE tournament_id = :tournament_id",
        "DELETE FROM courtavailabilityoverride WHERE tournament_id = :tournament_id",
        "DELETE FROM courtavailabilityclosure WHERE tournament_id = :tournament_id",
        "DELETE FROM deskdayrun WHERE tournament_id = :tournament_id OR schedule_version_id IN (SELECT id FROM scheduleversion WHERE tournament_id = :tournament_id)",
        "DELETE FROM courtdispatchlock WHERE schedule_version_id IN (SELECT id FROM scheduleversion WHERE tournament_id = :tournament_id)",
        "DELETE FROM openingslotrelease WHERE tournament_id = :tournament_id",
        "DELETE FROM matchplayercheckin WHERE tournament_id = :tournament_id",
        "DELETE FROM matchcheckin WHERE tournament_id = :tournament_id",
        "DELETE FROM matchlock WHERE schedule_version_id IN (SELECT id FROM scheduleversion WHERE tournament_id = :tournament_id)",
        "DELETE FROM slotlock WHERE schedule_version_id IN (SELECT id FROM scheduleversion WHERE tournament_id = :tournament_id)",
        "DELETE FROM policyrun WHERE tournament_id = :tournament_id",
        "DELETE FROM startoverbaselineassignment WHERE tournament_id = :tournament_id",
        "DELETE FROM tournamentcourtstate WHERE tournament_id = :tournament_id",
        "DELETE FROM sms_log WHERE tournament_id = :tournament_id",
        "DELETE FROM sms_template WHERE tournament_id = :tournament_id",
        "DELETE FROM tournament_sms_settings WHERE tournament_id = :tournament_id",
        "DELETE FROM sms_phone_list_member WHERE phone_list_id IN (SELECT id FROM sms_phone_list WHERE tournament_id = :tournament_id)",
        "DELETE FROM sms_phone_list WHERE tournament_id = :tournament_id",
        "DELETE FROM sms_consent_event WHERE tournament_id = :tournament_id",
        "DELETE FROM player_note WHERE tournament_id = :tournament_id",
        "DELETE FROM temporary_player_lookup WHERE tournament_id = :tournament_id",
        "DELETE FROM team_photo_print WHERE tournament_id = :tournament_id",
        "DELETE FROM team_photo_capture WHERE tournament_id = :tournament_id",
        "DELETE FROM team_photo_watermark WHERE tournament_id = :tournament_id",
        "DELETE FROM team_official_photo WHERE tournament_id = :tournament_id",
        "DELETE FROM tournament_photo_watermark WHERE tournament_id = :tournament_id",
        "DELETE FROM tournament_group_photo_print WHERE tournament_id = :tournament_id",
        "DELETE FROM tournament_group_photo WHERE tournament_id = :tournament_id",
        "DELETE FROM photographer_tournament_access WHERE tournament_id = :tournament_id",
        "DELETE FROM team_player WHERE team_id IN (SELECT team.id FROM team JOIN event ON event.id = team.event_id WHERE event.tournament_id = :tournament_id)",
        "DELETE FROM team_avoid_edge WHERE event_id IN (SELECT id FROM event WHERE tournament_id = :tournament_id)",
        "DELETE FROM team WHERE event_id IN (SELECT id FROM event WHERE tournament_id = :tournament_id)",
        "DELETE FROM player WHERE tournament_id = :tournament_id",
    ):
        _delete_if_present(session, statement, params)


@router.delete("/tournaments/{tournament_id}", status_code=204)
def delete_tournament(tournament_id: int, session: Session = Depends(get_session)):
    """Delete a tournament and all its related data (events, days, time windows, etc.)"""
    try:
        # Check if tournament exists (without loading it into session to avoid relationship handling)
        tournament_exists = session.exec(select(func.count(Tournament.id)).where(Tournament.id == tournament_id)).one()

        if tournament_exists == 0:
            raise HTTPException(status_code=404, detail="Tournament not found")

        # Delete related records using raw SQL to completely bypass SQLAlchemy ORM
        # This prevents any relationship handling or tracking
        # Using parameterized queries to prevent SQL injection
        # Order matters: delete child records before parent records

        # Child rows are removed explicitly. SQLite does not enforce these foreign
        # keys, and it reuses the highest deleted id for the next insert.
        _purge_tournament_owned_rows(session, tournament_id)

        # 0. Delete RW-OS import/planning rows owned by this tournament.
        # These have FKs to tournament.id but are not covered by the later deletes.
        session.execute(
            text("DELETE FROM tournament_draw_plan WHERE tournament_id = :tournament_id"),
            {"tournament_id": tournament_id},
        )
        session.execute(
            text("DELETE FROM tournament_import WHERE tournament_id = :tournament_id"),
            {"tournament_id": tournament_id},
        )

        # 1. Delete events (and their related data will be cascade deleted if configured)
        session.execute(
            text("DELETE FROM event WHERE tournament_id = :tournament_id"), {"tournament_id": tournament_id}
        )

        # 2. Delete time windows using raw SQL
        session.execute(
            text("DELETE FROM tournamenttimewindow WHERE tournament_id = :tournament_id"),
            {"tournament_id": tournament_id},
        )

        # 3. Delete tournament days using raw SQL
        session.execute(
            text("DELETE FROM tournamentday WHERE tournament_id = :tournament_id"), {"tournament_id": tournament_id}
        )

        # 4. Delete schedule-related data (if any exists)
        # Schedule versions, slots, matches, assignments
        session.execute(
            text(
                "DELETE FROM matchassignment WHERE schedule_version_id IN (SELECT id FROM scheduleversion WHERE tournament_id = :tournament_id)"
            ),
            {"tournament_id": tournament_id},
        )
        session.execute(
            text("DELETE FROM match WHERE tournament_id = :tournament_id"), {"tournament_id": tournament_id}
        )
        session.execute(
            text("DELETE FROM scheduleslot WHERE tournament_id = :tournament_id"), {"tournament_id": tournament_id}
        )
        session.execute(
            text("DELETE FROM scheduleversion WHERE tournament_id = :tournament_id"), {"tournament_id": tournament_id}
        )

        # 5. Delete the tournament itself using raw SQL
        session.execute(text("DELETE FROM tournament WHERE id = :tournament_id"), {"tournament_id": tournament_id})

        session.commit()

        return Response(status_code=204)
    except HTTPException:
        raise
    except Exception as e:
        session.rollback()
        raise HTTPException(status_code=500, detail=f"Failed to delete tournament: {str(e)}")


@router.post("/tournaments/{tournament_id}/start-over", response_model=TournamentStartOverResponse)
def start_over_tournament(tournament_id: int, session: Session = Depends(get_session)):
    """
    Clear runtime results/state so staff can restart tournament play without
    deleting setup, teams, draws, slots, or baseline assignments.
    """
    tournament = session.get(Tournament, tournament_id)
    if not tournament:
        raise HTTPException(status_code=404, detail="Tournament not found")
    tournament.desk_management_mode = "checkin_management"
    session.add(tournament)

    versions = session.exec(select(ScheduleVersion).where(ScheduleVersion.tournament_id == tournament_id)).all()
    version_ids = [v.id for v in versions if v.id is not None]

    matches = session.exec(select(Match).where(Match.tournament_id == tournament_id)).all()
    event_has_wf: Dict[int, bool] = {}
    for m in matches:
        event_has_wf[m.event_id] = event_has_wf.get(m.event_id, False) or ((m.match_type or "").upper() == "WF")
    for m in matches:
        m.runtime_status = "SCHEDULED"
        m.score_json = None
        m.winner_team_id = None
        m.started_at = None
        m.completed_at = None
        has_wf_in_event = event_has_wf.get(m.event_id, False)
        is_wf_round_one = (m.match_type or "").upper() == "WF" and (m.round_index or 1) == 1
        if has_wf_in_event and not is_wf_round_one:
            # WF events restart from first-wave WF matches only; all downstream
            # (including RR/main/placement) team slots must be unresolved again.
            m.team_a_id = None
            m.team_b_id = None
        else:
            # For non-WF events, still reset any source-fed slots that may have
            # been auto-populated from prior finalized feeder results.
            if m.source_match_a_id is not None:
                m.team_a_id = None
            if m.source_match_b_id is not None:
                m.team_b_id = None
        session.add(m)

    match_checkins = session.exec(select(MatchCheckIn).where(MatchCheckIn.tournament_id == tournament_id)).all()
    for row in match_checkins:
        session.delete(row)

    player_checkins = session.exec(
        select(MatchPlayerCheckIn).where(MatchPlayerCheckIn.tournament_id == tournament_id)
    ).all()
    for row in player_checkins:
        session.delete(row)

    if version_ids:
        assignments = session.exec(
            select(MatchAssignment).where(
                MatchAssignment.schedule_version_id.in_(version_ids)  # type: ignore[arg-type]
            )
        ).all()
        # Prefer restoring draft versions from the tournament's published layout
        # when available, so start-over returns to the intended event schedule
        # chronology (e.g. finals on Sunday) even if desk runtime moved matches.
        restored_from_public = False
        latest_final_version_id = next(
            (
                v.id
                for v in sorted(
                    [v for v in versions if v.id is not None],
                    key=lambda it: (it.version_number, it.id or 0),
                    reverse=True,
                )
                if (v.status or "").lower() == "final"
            ),
            None,
        )
        canonical_version_id = (
            tournament.public_schedule_version_id
            if tournament.public_schedule_version_id in version_ids
            else latest_final_version_id
        )
        draft_version_ids = {v.id for v in versions if v.id is not None and (v.status or "").lower() == "draft"}
        if canonical_version_id and draft_version_ids:
            canonical_assignments = [a for a in assignments if a.schedule_version_id == canonical_version_id]
            if canonical_assignments:
                all_version_matches = session.exec(
                    select(Match).where(Match.schedule_version_id.in_(version_ids))  # type: ignore[arg-type]
                ).all()
                all_version_slots = session.exec(
                    select(ScheduleSlot).where(ScheduleSlot.schedule_version_id.in_(version_ids))  # type: ignore[arg-type]
                ).all()
                match_by_version_code = {
                    (m.schedule_version_id, m.match_code): m
                    for m in all_version_matches
                    if m.id is not None and m.match_code
                }

                def _slot_key(slot: ScheduleSlot) -> Tuple[date, time, time, int, str]:
                    return (
                        slot.day_date,
                        slot.start_time,
                        slot.end_time,
                        slot.court_number,
                        slot.court_label or str(slot.court_number),
                    )

                slot_by_version_key = {
                    (s.schedule_version_id, _slot_key(s)): s for s in all_version_slots if s.id is not None
                }
                slot_by_version_timekey: Dict[Tuple[int, date, time, time], List[ScheduleSlot]] = {}
                for s in all_version_slots:
                    if s.id is None:
                        continue
                    tk = (s.schedule_version_id, s.day_date, s.start_time, s.end_time)
                    slot_by_version_timekey.setdefault(tk, []).append(s)
                for arr in slot_by_version_timekey.values():
                    arr.sort(key=lambda sl: (sl.court_number, sl.court_label or "", sl.id or 0))
                slot_by_id = {s.id: s for s in all_version_slots if s.id is not None}
                desired_by_version_match: Dict[Tuple[int, int], Tuple[int, datetime, bool]] = {}
                for assignment in canonical_assignments:
                    canonical_match = next(
                        (
                            m
                            for m in all_version_matches
                            if m.id == assignment.match_id and m.schedule_version_id == canonical_version_id
                        ),
                        None,
                    )
                    canonical_slot = slot_by_id.get(assignment.slot_id)
                    if not canonical_match or not canonical_match.match_code or not canonical_slot:
                        continue
                    canonical_slot_key = _slot_key(canonical_slot)
                    canonical_time_key = (
                        canonical_slot.day_date,
                        canonical_slot.start_time,
                        canonical_slot.end_time,
                    )
                    for draft_version_id in draft_version_ids:
                        draft_match = match_by_version_code.get((draft_version_id, canonical_match.match_code))
                        draft_slot = slot_by_version_key.get((draft_version_id, canonical_slot_key))
                        if not draft_slot:
                            same_time_slots = slot_by_version_timekey.get((draft_version_id, *canonical_time_key)) or []
                            preferred = next(
                                (sl for sl in same_time_slots if sl.court_number == canonical_slot.court_number),
                                None,
                            )
                            draft_slot = preferred or (same_time_slots[0] if same_time_slots else None)
                        if not draft_match or not draft_slot:
                            continue
                        desired_by_version_match[(draft_version_id, draft_match.id)] = (
                            draft_slot.id,
                            assignment.assigned_at,
                            assignment.locked,
                        )

                if desired_by_version_match:
                    current_draft_assignments = [a for a in assignments if a.schedule_version_id in draft_version_ids]
                    current_by_version_match = {
                        (a.schedule_version_id, a.match_id): a for a in current_draft_assignments
                    }
                    for key, current_row in current_by_version_match.items():
                        desired = desired_by_version_match.get(key)
                        if desired is None:
                            session.delete(current_row)
                            continue
                        desired_slot_id, desired_at, desired_locked = desired
                        validate_assignment_ownership(
                            session,
                            tournament_id=tournament_id,
                            schedule_version_id=current_row.schedule_version_id,
                            match_id=current_row.match_id,
                            slot_id=desired_slot_id,
                        )
                        current_row.slot_id = desired_slot_id
                        current_row.assigned_at = desired_at
                        current_row.assigned_by = None
                        current_row.locked = desired_locked
                        session.add(current_row)
                    for key, desired in desired_by_version_match.items():
                        if key in current_by_version_match:
                            continue
                        draft_version_id, draft_match_id = key
                        desired_slot_id, desired_at, desired_locked = desired
                        create_owned_assignment(
                            session,
                            tournament_id=tournament_id,
                            schedule_version_id=draft_version_id,
                            match_id=draft_match_id,
                            slot_id=desired_slot_id,
                            assigned_at=desired_at,
                            assigned_by=None,
                            locked=desired_locked,
                        )
                    restored_from_public = True

        if not restored_from_public:
            baseline_rows = session.exec(
                select(StartOverBaselineAssignment).where(
                    StartOverBaselineAssignment.tournament_id == tournament_id,
                    StartOverBaselineAssignment.schedule_version_id.in_(version_ids),  # type: ignore[arg-type]
                )
            ).all()
            if not baseline_rows:
                # Backward-compatibility: tournaments created before baseline snapshots
                # existed should keep their assignment map on start-over.
                for row in assignments:
                    row.assigned_by = None if (row.assigned_by or "").upper() == "CHECKIN_DESK" else row.assigned_by
                    session.add(row)
            else:
                baseline_by_version_match = {(row.schedule_version_id, row.match_id): row for row in baseline_rows}
                current_by_version_match = {(row.schedule_version_id, row.match_id): row for row in assignments}
                for key, current_row in current_by_version_match.items():
                    baseline = baseline_by_version_match.get(key)
                    if baseline is None:
                        # No baseline for this row means it was introduced by runtime desk operations.
                        session.delete(current_row)
                        continue
                    validate_assignment_ownership(
                        session,
                        tournament_id=tournament_id,
                        schedule_version_id=current_row.schedule_version_id,
                        match_id=current_row.match_id,
                        slot_id=baseline.slot_id,
                    )
                    current_row.slot_id = baseline.slot_id
                    current_row.assigned_at = baseline.assigned_at
                    current_row.assigned_by = None
                    current_row.locked = baseline.locked
                    session.add(current_row)
                for key, baseline in baseline_by_version_match.items():
                    if key in current_by_version_match:
                        continue
                    create_owned_assignment(
                        session,
                        tournament_id=tournament_id,
                        schedule_version_id=baseline.schedule_version_id,
                        match_id=baseline.match_id,
                        slot_id=baseline.slot_id,
                        assigned_at=baseline.assigned_at,
                        assigned_by=None,
                        locked=baseline.locked,
                    )

    match_locks: List[MatchLock] = []
    slot_locks: List[SlotLock] = []
    if version_ids:
        match_locks = session.exec(
            select(MatchLock).where(MatchLock.schedule_version_id.in_(version_ids))  # type: ignore[arg-type]
        ).all()
        slot_locks = session.exec(
            select(SlotLock).where(SlotLock.schedule_version_id.in_(version_ids))  # type: ignore[arg-type]
        ).all()
        for row in match_locks:
            session.delete(row)
        for row in slot_locks:
            session.delete(row)

    sms_logs = session.exec(select(SmsLog).where(SmsLog.tournament_id == tournament_id)).all()
    for row in sms_logs:
        session.delete(row)

    session.commit()

    return TournamentStartOverResponse(
        tournament_id=tournament_id,
        matches_reset=len(matches),
        match_checkins_cleared=len(match_checkins),
        player_checkins_cleared=len(player_checkins),
        match_locks_cleared=len(match_locks),
        slot_locks_cleared=len(slot_locks),
        sms_logs_cleared=len(sms_logs),
    )
