"""SMS routes for tournament texting.

Provides endpoints for:
- Sending texts (blast, team, match, timeslot)
- Viewing send history (log)
- Managing templates
- Managing auto-text settings
"""

import logging
import os
import re
from datetime import datetime, timedelta, timezone
from html import unescape
from types import SimpleNamespace
from typing import Callable, List, Optional
from urllib.parse import parse_qsl

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy import and_, or_, text
from sqlmodel import Session, select

from app.database import get_session
from app.models.event import Event
from app.models.match import Match
from app.models.match_assignment import MatchAssignment
from app.models.match_checkin import MatchCheckIn
from app.models.match_player_checkin import MatchPlayerCheckIn
from app.models.player import Player
from app.models.schedule_slot import ScheduleSlot
from app.models.schedule_version import ScheduleVersion
from app.models.sms_consent_event import SmsConsentEvent
from app.models.sms_log import SmsLog
from app.models.sms_phone_list import SmsPhoneList, SmsPhoneListMember
from app.models.sms_template import DEFAULT_SMS_TEMPLATES, SmsTemplate
from app.models.team import Team
from app.models.team_avoid_edge import TeamAvoidEdge
from app.models.team_player import TeamPlayer
from app.models.temporary_player_lookup import TemporaryPlayerLookup
from app.models.tournament import Tournament
from app.models.tournament_sms_settings import (
    SMS_DELIVERY_MODE_ALLOWLIST,
    SMS_DELIVERY_MODE_LIVE,
    SMS_DELIVERY_MODE_REDIRECT,
    SMS_DELIVERY_MODES,
    TournamentSmsSettings,
)
from app.services.sms_automation import (
    run_first_match_24h_for_tournament,
    run_rr_first_match_for_event,
)
from app.services.twilio_service import (
    format_e164,
    get_team_phone_numbers,
    get_twilio_service,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/tournaments/{tournament_id}/sms", tags=["sms"])


# ---------------------------------------------------------------------------
# Response models
# ---------------------------------------------------------------------------


class SmsSendResult(BaseModel):
    """Result of sending SMS to one recipient."""

    phone: str
    team_id: Optional[int] = None
    team_name: Optional[str] = None
    player_id: Optional[int] = None
    player_name: Optional[str] = None
    status: str  # queued|sent|dry_run|failed|sent_redirect|blocked_test_mode|blocked_consent|deduped
    error: Optional[str] = None
    intended_phone: Optional[str] = None
    delivery_phone: Optional[str] = None


class SmsSendResponse(BaseModel):
    """Response from any send endpoint."""

    total: int
    sent: int
    failed: int
    skipped_no_phone: int
    skipped_consent: int = 0
    skipped_dedupe: int = 0
    skipped_test_mode: int = 0
    skipped_unverified: int = 0
    redirected: int = 0
    message_type: str
    results: List[SmsSendResult]
    needs_review: list = []


class SmsPreviewRecipient(BaseModel):
    """Preview of who would receive a text."""

    team_id: Optional[int] = None
    team_name: Optional[str] = None
    player_id: Optional[int] = None
    player_name: Optional[str] = None
    phones: List[str]
    message: str


class SmsReviewItem(BaseModel):
    """A slot that was not texted because its number is not confirmed."""

    team_id: Optional[int] = None
    team_name: Optional[str] = None
    player_name: Optional[str] = None
    status: str
    reason: str
    slot: Optional[int] = None


class SmsPreviewResponse(BaseModel):
    """Dry-run preview of a send operation."""

    total_teams: int
    total_messages: int
    teams_without_phone: int
    recipients: List[SmsPreviewRecipient]
    needs_review: List[SmsReviewItem] = []


class SmsPhoneListMemberResponse(BaseModel):
    id: int
    raw_name: Optional[str] = None
    phone_number: str


class SmsPhoneListResponse(BaseModel):
    id: int
    tournament_id: int
    name: str
    member_count: int
    created_at: datetime
    updated_at: datetime
    members: List[SmsPhoneListMemberResponse] = []


class SmsPhoneListCreateRequest(BaseModel):
    name: str


class SmsPhoneListRenameRequest(BaseModel):
    name: str


class SmsPhoneListImportRequest(BaseModel):
    raw_text: str


class SmsPhoneListRejectedRow(BaseModel):
    line: int
    text: str
    reason: str


class SmsPhoneListImportResponse(BaseModel):
    phone_list: SmsPhoneListResponse
    imported_count: int
    rejected_rows: List[SmsPhoneListRejectedRow]


class SmsPhoneListRosterSyncContact(BaseModel):
    name: str
    phone: str
    event_name: Optional[str] = None
    member_id: Optional[int] = None


class SmsPhoneListRosterSyncResponse(BaseModel):
    phone_list_id: int
    phone_list_name: str
    add: List[SmsPhoneListRosterSyncContact]
    remove: List[SmsPhoneListRosterSyncContact]
    unchanged_count: int
    applied: bool = False
    phone_list: Optional[SmsPhoneListResponse] = None


class SmsLogResponse(BaseModel):
    """Single SMS log entry."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    tournament_id: int
    team_id: Optional[int] = None
    phone_number: str
    intended_phone_number: Optional[str] = None
    message_body: str
    message_type: str
    twilio_sid: Optional[str] = None
    status: str
    error_message: Optional[str] = None
    trigger: str
    dedupe_key: Optional[str] = None
    sent_at: datetime


class SmsSettingsResponse(BaseModel):
    """Tournament SMS settings."""

    model_config = ConfigDict(from_attributes=True)

    tournament_id: int
    auto_first_match: bool
    auto_post_match_next: bool
    auto_on_deck: bool
    auto_up_next: bool
    auto_court_change: bool
    auto_checkin_first_match: bool
    auto_checkin_slot_checkin: bool
    auto_checkin_post_match_next: bool
    auto_checkin_court_assigned: bool
    texts_enabled: bool
    delivery_mode: str
    test_mode: bool
    test_allowlist: Optional[str] = None
    redirect_phone: Optional[str] = None
    player_contacts_only: bool


class SmsSettingsUpdate(BaseModel):
    """Update request for SMS settings."""

    auto_first_match: Optional[bool] = None
    auto_post_match_next: Optional[bool] = None
    auto_on_deck: Optional[bool] = None
    auto_up_next: Optional[bool] = None
    auto_court_change: Optional[bool] = None
    auto_checkin_first_match: Optional[bool] = None
    auto_checkin_slot_checkin: Optional[bool] = None
    auto_checkin_post_match_next: Optional[bool] = None
    auto_checkin_court_assigned: Optional[bool] = None
    texts_enabled: Optional[bool] = None
    delivery_mode: Optional[str] = None
    test_mode: Optional[bool] = None
    test_allowlist: Optional[str] = None
    redirect_phone: Optional[str] = None
    player_contacts_only: Optional[bool] = None


class SmsTemplateResponse(BaseModel):
    """Single SMS template."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    tournament_id: int
    message_type: str
    template_body: str
    is_active: bool


class SmsTemplateUpdate(BaseModel):
    """Update request for a template."""

    template_body: str
    is_active: Optional[bool] = None


class SmsSendRequest(BaseModel):
    """Request body for manual send endpoints."""

    message: str
    dedupe_key: Optional[str] = None
    team_id: Optional[int] = None


class SmsContactConfirmRequest(BaseModel):
    """Staff correction for one team slot."""

    team_id: int
    slot: int
    phone: str


class SmsContactConfirmResponse(BaseModel):
    player_id: int
    player_name: str
    status: str


class SmsTimeslotRequest(BaseModel):
    """Request body for timeslot send."""

    message: str
    day_date: str  # "2026-03-15"
    start_time: str  # "10:00" or "10:00:00"
    schedule_version_id: int
    dedupe_key: Optional[str] = None


class SmsStatusResponse(BaseModel):
    """Quick status check for SMS configuration."""

    twilio_configured: bool
    from_number: Optional[str] = None
    tournament_has_settings: bool
    total_teams: int
    teams_with_phones: int
    phone_slots: int = 0
    phones_on_file: int = 0


class SmsWebhookResponse(BaseModel):
    """Response for inbound Twilio webhook processing."""

    ok: bool
    deduped: bool = False
    event_type: str
    phone_number: str
    player_id: Optional[int] = None


class SmsStatusCallbackResponse(BaseModel):
    """Response for Twilio delivery status callback processing."""

    ok: bool
    updated: bool


class SmsPlayerLookupItem(BaseModel):
    """Lookup row for selecting a player target in UI."""

    player_id: int
    player_name: str
    phone_e164: Optional[str] = None
    consent_status: str


class SmsMatchLookupItem(BaseModel):
    """Lookup row for selecting a match target in UI."""

    match_id: int
    match_code: str
    event_name: str
    team_a_name: str
    team_b_name: str
    runtime_status: str
    phase: str  # upcoming|completed
    day_date: Optional[str] = None
    start_time: Optional[str] = None
    display_label: str


class SmsDivisionLookupItem(BaseModel):
    """Lookup row for selecting a division inside an event."""

    division_label: str
    match_count: int
    team_count: int


class SmsAutomationRunResponse(BaseModel):
    """Summary from running the first-match 24h reminder job."""

    tournament_id: int
    version_id: Optional[int] = None
    disabled: bool = False
    no_active_version: bool = False
    dry_run: bool
    force_resend: bool = False
    resend_run_key: Optional[str] = None
    window_minutes: int
    timezone: Optional[str] = None
    now_utc: Optional[str] = None
    considered_teams: int
    eligible_teams: int
    outside_window: int
    sent: int
    deduped: int
    blocked_test_mode: int
    blocked_consent: int
    failed: int
    template_inactive: bool = False


class SmsRrAutomationRunResponse(BaseModel):
    """Summary from running RR first-match reminders for one event."""

    tournament_id: int
    version_id: Optional[int] = None
    event_id: int
    disabled: bool = False
    no_active_version: bool = False
    dry_run: bool
    force_resend: bool = False
    resend_run_key: Optional[str] = None
    considered_teams: int
    eligible_teams: int
    missing_slot: int
    sent: int
    deduped: int
    blocked_test_mode: int
    blocked_consent: int
    failed: int
    template_inactive: bool = False


class SmsRolloutMetricBucket(BaseModel):
    """Grouped status counts by message_type + trigger."""

    message_type: str
    trigger: str
    total: int
    sent: int
    failed: int
    blocked_test_mode: int
    blocked_consent: int
    queued_or_other: int


class SmsRolloutFailureItem(BaseModel):
    """Recent failed/undelivered send record."""

    id: int
    sent_at: datetime
    phone_number: str
    message_type: str
    trigger: Optional[str] = None
    status: str
    error_message: Optional[str] = None


class SmsRolloutMetricsResponse(BaseModel):
    """Rollout metrics summary for pilot monitoring."""

    tournament_id: int
    lookback_hours: int
    window_start: datetime
    window_end: datetime
    total_logs: int
    sent: int
    failed: int
    blocked_test_mode: int
    blocked_consent: int
    queued_or_other: int
    distinct_phones: int
    opt_out_events: int
    opt_in_events: int
    by_message_type: List[SmsRolloutMetricBucket]
    recent_failures: List[SmsRolloutFailureItem]


class SmsPlayerSyncResponse(BaseModel):
    """Summary from syncing legacy team slots into Player/TeamPlayer."""

    tournament_id: int
    players_created: int
    players_updated: int
    links_created: int
    links_updated: int
    links_removed: int
    slots_checked: int = 0
    already_correct: int = 0
    staff_message: Optional[str] = None


class SmsPlayerWipeResponse(BaseModel):
    """Summary from deleting all player/team rows for a tournament."""

    tournament_id: int
    players_deleted: int
    teams_deleted: int
    links_deleted: int
    team_checkins_deleted: int
    player_checkins_deleted: int
    lookup_rows_deleted: int
    consent_events_deleted: int
    avoid_edges_deleted: int
    sms_logs_unlinked: int
    matches_cleared: int


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_STRUCTURAL_PLACEHOLDER_PREFIXES = (
    "Seed ",
    "SEED_",
    "Winner of Match #",
    "Loser of Match #",
    "WINNER:",
    "LOSER:",
    "W(",
    "L(",
    "TBD",
    "Pool ",
)


def _is_structural_placeholder(value: Optional[str]) -> bool:
    text = (value or "").strip()
    return bool(text) and text.startswith(_STRUCTURAL_PLACEHOLDER_PREFIXES)


def _reset_match_placeholder(
    match: Match,
    side: str,
    team_by_id: dict[int, Team],
    team_ids: set[int],
) -> str:
    current = (match.placeholder_side_a if side == "A" else match.placeholder_side_b) or ""
    team_id = match.team_a_id if side == "A" else match.team_b_id
    source_match_id = match.source_match_a_id if side == "A" else match.source_match_b_id
    source_role = (match.source_a_role if side == "A" else match.source_b_role) or ""
    role_norm = source_role.upper()

    if source_match_id and role_norm in {"WINNER", "LOSER"}:
        role_label = "Winner" if role_norm == "WINNER" else "Loser"
        return f"{role_label} of Match #{source_match_id}"

    if team_id is not None and team_id in team_ids:
        team = team_by_id.get(team_id)
        if team and team.seed is not None:
            return f"Seed {team.seed}"

    if _is_structural_placeholder(current):
        return current

    return "TBD"


def _get_tournament_or_404(session: Session, tournament_id: int) -> Tournament | SimpleNamespace:
    """Get tournament or raise 404."""
    try:
        tournament = session.get(Tournament, tournament_id)
    except Exception as exc:
        # Compatibility fallback when code expects a newly added column
        # that may not exist yet on an older deployed DB schema.
        msg = str(exc).lower()
        if "no such column" in msg and "tournament.is_archived" in msg:
            row = session.exec(
                text("SELECT id, public_schedule_version_id FROM tournament WHERE id = :tournament_id"),
                {"tournament_id": tournament_id},
            ).first()
            if not row:
                raise HTTPException(404, f"Tournament {tournament_id} not found")
            logger.warning(
                "Tournament schema fallback active for tournament %s; missing is_archived column",
                tournament_id,
            )
            return SimpleNamespace(
                id=int(row[0]),
                public_schedule_version_id=row[1],
            )
        raise
    if not tournament:
        raise HTTPException(404, f"Tournament {tournament_id} not found")
    return tournament


def _get_all_teams_for_tournament(session: Session, tournament_id: int) -> List[Team]:
    """Teams on the draw. Leftover partner rows and seeds past the draw stay out."""
    events = session.exec(select(Event).where(Event.tournament_id == tournament_id)).all()
    event_ids = [e.id for e in events if e.id is not None]
    if not event_ids:
        return []

    from app.services.active_roster import visible_roster_teams

    teams = session.exec(
        select(Team).where(Team.event_id.in_(event_ids))  # type: ignore
    ).all()
    matches = session.exec(
        select(Match).where(Match.event_id.in_(event_ids))  # type: ignore
    ).all()
    draw_sizes = {event.id: event.team_count for event in events if event.id is not None and event.team_count}
    return visible_roster_teams(list(teams), list(matches), draw_sizes)


def _draw_phone_coverage(
    session: Session,
    tournament_id: int,
    teams: List[Team],
    *,
    player_contacts_only: bool,
) -> tuple[int, int]:
    """Player numbers on the draw, and how many of those numbers are on file."""
    slots = 0
    on_file = 0
    for team in teams:
        targets = _team_sms_targets(
            session=session,
            tournament_id=tournament_id,
            team=team,
            player_contacts_only=player_contacts_only,
        )
        on_file += len(targets)
        names = _team_player_names(team)
        present = 0
        for slot, name in ((1, names[0]), (2, names[1])):
            if (name or "").strip() or _team_slot_phone(team, slot):
                present += 1
        slots += max(present, len(targets))
    return slots, on_file


def _resolve_match_lookup_version(
    session: Session,
    tournament: Tournament | SimpleNamespace,
) -> Optional[ScheduleVersion]:
    """
    Resolve single schedule version for match lookup to avoid cross-version duplicates.

    Priority mirrors desk behavior:
    1) Desk Draft (draft + notes "Desk Draft")
    2) Tournament public schedule version pointer
    3) Latest final version
    4) Latest draft version (fallback)
    """
    desk_draft = session.exec(
        select(ScheduleVersion)
        .where(
            ScheduleVersion.tournament_id == tournament.id,
            ScheduleVersion.status == "draft",
            ScheduleVersion.notes == "Desk Draft",
        )
        .order_by(ScheduleVersion.version_number.desc())
    ).first()
    if desk_draft:
        return desk_draft

    if tournament.public_schedule_version_id:
        pointed = session.get(ScheduleVersion, tournament.public_schedule_version_id)
        if pointed and pointed.tournament_id == tournament.id:
            return pointed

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

    latest_draft = session.exec(
        select(ScheduleVersion)
        .where(
            ScheduleVersion.tournament_id == tournament.id,
            ScheduleVersion.status == "draft",
        )
        .order_by(ScheduleVersion.version_number.desc())
    ).first()
    return latest_draft


def _normalize_allowlist_text(raw: Optional[str]) -> str:
    """Normalize CSV/newline-separated phone list to canonical E.164 CSV."""
    if not raw or not raw.strip():
        return ""

    token_source = re.sub(r"[;\n]+", ",", raw)
    tokens = [t.strip() for t in token_source.split(",") if t.strip()]
    normalized: List[str] = []
    seen = set()
    invalid: List[str] = []
    for token in tokens:
        try:
            phone = format_e164(token)
        except ValueError:
            invalid.append(token)
            continue
        if phone not in seen:
            normalized.append(phone)
            seen.add(phone)

    if invalid:
        raise HTTPException(
            400,
            f"Invalid phone(s) in test_allowlist: {', '.join(invalid)}",
        )
    return ",".join(normalized)


def _normalize_single_phone(raw: Optional[str], *, field_name: str) -> Optional[str]:
    """Normalize a single phone to E.164 or None if blank."""
    if raw is None:
        return None
    stripped = str(raw).strip()
    if not stripped:
        return None
    try:
        return format_e164(stripped)
    except ValueError as exc:
        raise HTTPException(400, f"Invalid {field_name}: {exc}") from exc


def _allowlist_set(raw: Optional[str]) -> set[str]:
    if not raw:
        return set()
    token_source = re.sub(r"[;\n]+", ",", raw)
    tokens = [t.strip() for t in token_source.split(",") if t.strip()]
    normalized: set[str] = set()
    for token in tokens:
        try:
            normalized.add(format_e164(token))
        except ValueError:
            # Backward compatibility for legacy rows that may already be
            # persisted in non-E.164 form.
            normalized.add(token)
    return normalized


def _resolve_delivery_mode(settings: Optional[TournamentSmsSettings]) -> str:
    """Resolve mutually exclusive delivery mode from settings (+ legacy test_mode)."""
    if settings is None:
        return SMS_DELIVERY_MODE_LIVE
    raw = str(getattr(settings, "delivery_mode", "") or "").strip().lower()
    # Redirect is explicit and never implied by legacy test_mode.
    if raw == SMS_DELIVERY_MODE_REDIRECT:
        return SMS_DELIVERY_MODE_REDIRECT
    # Allowlist wins when either the new field or legacy flag says so.
    # Covers unsynced rows where delivery_mode still defaults to live.
    if raw == SMS_DELIVERY_MODE_ALLOWLIST or bool(getattr(settings, "test_mode", False)):
        return SMS_DELIVERY_MODE_ALLOWLIST
    if raw == SMS_DELIVERY_MODE_LIVE:
        return SMS_DELIVERY_MODE_LIVE
    return SMS_DELIVERY_MODE_LIVE


def _sync_delivery_mode_flags(settings: TournamentSmsSettings) -> None:
    """Keep delivery_mode and legacy test_mode mutually consistent."""
    mode = _resolve_delivery_mode(settings)
    settings.delivery_mode = mode
    settings.test_mode = mode == SMS_DELIVERY_MODE_ALLOWLIST


def _current_send_gate(session: Session, tournament_id: int) -> tuple[bool, str]:
    """Re-read texts on/off and delivery mode so an in-progress blast can be stopped."""
    row = session.exec(
        select(TournamentSmsSettings).where(TournamentSmsSettings.tournament_id == tournament_id)
    ).first()
    if row is not None:
        session.refresh(row)
    enabled = row is None or bool(getattr(row, "texts_enabled", True))
    return enabled, _resolve_delivery_mode(row)


_ALREADY_SENT_STATUSES = {"queued", "sent", "delivered", "sent_redirect"}


def _phones_already_sent_blast(session: Session, tournament_id: int, message: str) -> set[str]:
    """Phones that already accepted this exact tournament blast."""
    rows = session.exec(
        select(SmsLog).where(
            SmsLog.tournament_id == tournament_id,
            SmsLog.message_type == "tournament_blast",
            SmsLog.message_body == message,
        )
    ).all()
    phones: set[str] = set()
    for row in rows:
        if (row.status or "").lower() not in _ALREADY_SENT_STATUSES:
            continue
        if row.phone_number:
            phones.add(row.phone_number)
        if row.intended_phone_number:
            phones.add(row.intended_phone_number)
    return phones


def _redirect_body(intended_phone: str, message: str) -> str:
    """Prefix redirected bodies so the operator can identify the intended recipient."""
    header = f"[TEST redirect — intended {intended_phone}]"
    if not message:
        return header
    return f"{header}\n{message}"


def _existing_dedupe_log(
    session: Session,
    *,
    tournament_id: int,
    intended_phone: str,
    message_type: str,
    dedupe_key: str,
) -> Optional[int]:
    """Find any prior log for this intended recipient + dedupe key (any status)."""
    return session.exec(
        select(SmsLog.id).where(
            SmsLog.tournament_id == tournament_id,
            SmsLog.message_type == message_type,
            SmsLog.dedupe_key == dedupe_key,
            or_(
                SmsLog.intended_phone_number == intended_phone,
                and_(
                    SmsLog.intended_phone_number.is_(None),  # type: ignore[union-attr]
                    SmsLog.phone_number == intended_phone,
                ),
            ),
        )
    ).first()


_HTML_ANCHOR_RE = re.compile(r"(?is)<a\b[^>]*\bhref\s*=\s*(['\"])(.*?)\1[^>]*>(.*?)</a>")
_HTML_BR_RE = re.compile(r"(?is)<br\s*/?>")
_HTML_P_CLOSE_RE = re.compile(r"(?is)</p\s*>")
_HTML_P_OPEN_RE = re.compile(r"(?is)<p\b[^>]*>")
_HTML_TAG_RE = re.compile(r"(?is)<[^>]+>")


def _normalize_sms_message(message: str) -> str:
    """Convert basic HTML content to SMS-friendly plain text."""
    if not message:
        return ""

    def _anchor_to_text(match: re.Match[str]) -> str:
        href = unescape((match.group(2) or "").strip())
        label_raw = match.group(3) or ""
        label = unescape(_HTML_TAG_RE.sub("", label_raw)).strip()
        if not href:
            return label
        if not label:
            return href
        if label.lower() == href.lower():
            return href
        return f"{label}: {href}"

    normalized = _HTML_ANCHOR_RE.sub(_anchor_to_text, message)
    normalized = _HTML_BR_RE.sub("\n", normalized)
    normalized = _HTML_P_CLOSE_RE.sub("\n", normalized)
    normalized = _HTML_P_OPEN_RE.sub("", normalized)
    normalized = _HTML_TAG_RE.sub("", normalized)
    normalized = unescape(normalized)
    normalized = re.sub(r"[ \t]+\n", "\n", normalized)
    normalized = re.sub(r"\n[ \t]+", "\n", normalized)
    normalized = re.sub(r"[ \t]{2,}", " ", normalized)
    normalized = re.sub(r"\n{3,}", "\n\n", normalized)
    return normalized.strip()


def _status_callback_base_url() -> Optional[str]:
    """
    Resolve externally reachable base URL for Twilio callbacks.

    Expected to be set in environment for production deployments.
    """
    for env_key in (
        "SMS_STATUS_CALLBACK_BASE_URL",
        "PUBLIC_BASE_URL",
        "APP_BASE_URL",
        "EXTERNAL_BASE_URL",
    ):
        raw = os.getenv(env_key, "").strip()
        if raw:
            return raw.rstrip("/")
    return None


def _status_callback_url_for_tournament(
    tournament_id: int,
    request_base_url: Optional[str] = None,
) -> Optional[str]:
    base = _status_callback_base_url()
    if not base and request_base_url:
        base = request_base_url.rstrip("/")
    if not base:
        return None
    if base.endswith("/api"):
        return f"{base}/tournaments/{tournament_id}/sms/webhook/status-callback"
    return f"{base}/api/tournaments/{tournament_id}/sms/webhook/status-callback"


def _normalize_match_key(value: str) -> str:
    """Case-insensitive, punctuation-insensitive normalization for matching."""
    return re.sub(r"[^a-z0-9]+", " ", value.lower()).strip()


def _event_category_text(event: Event) -> str:
    category = event.category
    if hasattr(category, "value"):
        return str(category.value)
    return str(category)


def _event_lookup_keys(event: Event) -> set[str]:
    """Build normalized keys that may identify an event as a 'division'."""
    category = _event_category_text(event)
    category_label = "women's" if category == "womens" else "mixed"
    name = (event.name or "").strip()
    keys = {
        _normalize_match_key(name),
        _normalize_match_key(f"{category} {name}"),
        _normalize_match_key(f"{category_label} {name}"),
    }
    return {k for k in keys if k}


def _normalize_team_phone(raw: Optional[str]) -> Optional[str]:
    if raw is None:
        return None
    value = str(raw).strip()
    if not value:
        return None
    if value in {"—", "-", "N/A", "n/a", "none", "None"}:
        return None
    try:
        return format_e164(value)
    except ValueError:
        return None


def _team_slot_phone(team: Team, slot: int) -> Optional[str]:
    if slot == 1:
        return _normalize_team_phone(getattr(team, "player1_cellphone", None)) or _normalize_team_phone(
            getattr(team, "p1_cell", None)
        )
    return _normalize_team_phone(getattr(team, "player2_cellphone", None)) or _normalize_team_phone(
        getattr(team, "p2_cell", None)
    )


def _team_player_names(team: Team) -> tuple[str, str]:
    """Full names from the team. A first-name display label is not the identity."""
    from app.services.recipient_decision import slot_identity_name

    legal = getattr(team, "name", None)
    display = getattr(team, "display_name", None)
    left = slot_identity_name(legal, display, 1)
    right = slot_identity_name(legal, display, 2)
    if left or right:
        return (left, right)
    fallback = f"Team {getattr(team, 'id', 'Unknown')}"
    return (f"{fallback} Player 1", f"{fallback} Player 2")


_BRACKET_DIVISION_CODES = {
    "BWW": "Division I",
    "BWL": "Division II",
    "BLW": "Division III",
    "BLL": "Division IV",
}

_POOL_DIVISION_CODES = {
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


def _match_division_label(match_code: str, match_type: str) -> Optional[str]:
    code = (match_code or "").upper()
    mtype = (match_type or "").upper()
    if mtype == "RR":
        for pool_code, label in _POOL_DIVISION_CODES.items():
            if f"_{pool_code}_" in code:
                return label
        return None
    for div_code, label in _BRACKET_DIVISION_CODES.items():
        if f"_{div_code}_" in code:
            return label
    return None


def _canonical_division_label(value: str) -> Optional[str]:
    norm = _normalize_match_key(value)
    mapping = {
        "division i": "Division I",
        "div i": "Division I",
        "i": "Division I",
        "1": "Division I",
        "division 1": "Division I",
        "division ii": "Division II",
        "div ii": "Division II",
        "ii": "Division II",
        "2": "Division II",
        "division 2": "Division II",
        "division iii": "Division III",
        "div iii": "Division III",
        "iii": "Division III",
        "3": "Division III",
        "division 3": "Division III",
        "division iv": "Division IV",
        "div iv": "Division IV",
        "iv": "Division IV",
        "4": "Division IV",
        "division 4": "Division IV",
    }
    if norm in mapping:
        return mapping[norm]
    for label in ("Division I", "Division II", "Division III", "Division IV"):
        if norm == _normalize_match_key(label):
            return label
    return None


def _match_is_completed(match: Match) -> bool:
    runtime = (match.runtime_status or "").upper()
    status = (match.status or "").lower()
    return runtime == "FINAL" or status in {"complete", "completed"}


def _team_name_for_lookup(team: Optional[Team], placeholder: Optional[str]) -> str:
    if team:
        return (team.display_name or team.name or f"Team {team.id}").strip()
    if placeholder and placeholder.strip():
        return placeholder.strip()
    return "TBD"


def _get_match_teams_for_tournament(
    session: Session,
    tournament_id: int,
    match_id: int,
) -> tuple[Match, List[Team]]:
    """Get a match + assigned teams, ensuring it belongs to tournament."""
    match = session.get(Match, match_id)
    if not match or match.tournament_id != tournament_id:
        raise HTTPException(404, f"Match {match_id} not found in tournament")

    teams: List[Team] = []
    if match.team_a_id:
        team_a = session.get(Team, match.team_a_id)
        if team_a:
            teams.append(team_a)
    if match.team_b_id:
        team_b = session.get(Team, match.team_b_id)
        if team_b:
            teams.append(team_b)

    if not teams:
        raise HTTPException(
            400,
            "No teams assigned to this match yet (team IDs are null)",
        )
    return match, teams


def _get_teams_for_event_division(
    session: Session,
    tournament_id: int,
    event_id: int,
    division_label: str,
) -> List[Team]:
    event = session.get(Event, event_id)
    if not event or event.tournament_id != tournament_id:
        raise HTTPException(404, f"Event {event_id} not found in tournament")

    canonical = _canonical_division_label(division_label)
    if not canonical:
        raise HTTPException(
            400,
            f"Invalid division '{division_label}'. Must be Division I/II/III/IV",
        )

    tournament = _get_tournament_or_404(session, tournament_id)
    version = _resolve_match_lookup_version(session, tournament)
    if not version:
        return []

    matches = session.exec(
        select(Match).where(
            Match.tournament_id == tournament_id,
            Match.schedule_version_id == version.id,
            Match.event_id == event_id,
        )
    ).all()

    team_ids: set[int] = set()
    for match in matches:
        match_division = _match_division_label(match.match_code, match.match_type)
        if match_division != canonical:
            continue
        if match.team_a_id:
            team_ids.add(match.team_a_id)
        if match.team_b_id:
            team_ids.add(match.team_b_id)

    if not team_ids:
        return []

    teams = session.exec(
        select(Team).where(Team.id.in_(list(team_ids)))  # type: ignore
    ).all()
    return list(teams)


def _settings_to_response(
    tournament_id: int,
    settings: Optional[TournamentSmsSettings],
) -> SmsSettingsResponse:
    if not settings:
        return SmsSettingsResponse(
            tournament_id=tournament_id,
            auto_first_match=False,
            auto_post_match_next=False,
            auto_on_deck=False,
            auto_up_next=False,
            auto_court_change=True,
            auto_checkin_first_match=False,
            auto_checkin_slot_checkin=False,
            auto_checkin_post_match_next=False,
            auto_checkin_court_assigned=False,
            texts_enabled=True,
            delivery_mode=SMS_DELIVERY_MODE_LIVE,
            test_mode=False,
            test_allowlist=None,
            redirect_phone=None,
            player_contacts_only=False,
        )
    delivery_mode = _resolve_delivery_mode(settings)
    return SmsSettingsResponse(
        tournament_id=settings.tournament_id,
        auto_first_match=settings.auto_first_match,
        auto_post_match_next=settings.auto_post_match_next,
        auto_on_deck=settings.auto_on_deck,
        auto_up_next=settings.auto_up_next,
        auto_court_change=settings.auto_court_change,
        auto_checkin_first_match=bool(getattr(settings, "auto_checkin_first_match", False)),
        auto_checkin_slot_checkin=bool(getattr(settings, "auto_checkin_slot_checkin", False)),
        auto_checkin_post_match_next=bool(getattr(settings, "auto_checkin_post_match_next", False)),
        auto_checkin_court_assigned=bool(getattr(settings, "auto_checkin_court_assigned", False)),
        texts_enabled=bool(getattr(settings, "texts_enabled", True)),
        delivery_mode=delivery_mode,
        test_mode=delivery_mode == SMS_DELIVERY_MODE_ALLOWLIST,
        test_allowlist=getattr(settings, "test_allowlist", None),
        redirect_phone=getattr(settings, "redirect_phone", None),
        player_contacts_only=bool(getattr(settings, "player_contacts_only", False)),
    )


def _get_sms_settings_row(
    session: Session,
    tournament_id: int,
) -> Optional[TournamentSmsSettings]:
    return session.exec(
        select(TournamentSmsSettings).where(TournamentSmsSettings.tournament_id == tournament_id)
    ).first()


def _player_contacts_only_enabled(
    session: Session,
    tournament_id: int,
) -> bool:
    settings = _get_sms_settings_row(session, tournament_id)
    return bool(settings and getattr(settings, "player_contacts_only", False))


def _team_slot_email(team: Team, slot: int) -> Optional[str]:
    candidates = ("player1_email", "p1_email") if slot == 1 else ("player2_email", "p2_email")
    for field_name in candidates:
        raw = getattr(team, field_name, None)
        if raw is None:
            continue
        value = str(raw).strip()
        if value:
            return value
    return None


def _sync_players_and_team_links_from_team_slots(
    session: Session,
    tournament_id: int,
    *,
    teams: Optional[List[Team]] = None,
) -> dict[str, int]:
    """
    Sync legacy team phone slots into Player + TeamPlayer models.

    This keeps player-based contact resolution warm while preserving backward
    compatibility for tournaments still editing legacy team phone fields.
    """
    source_teams = teams if teams is not None else _get_all_teams_for_tournament(session, tournament_id)
    team_rows = [t for t in source_teams if t.id is not None]
    if not team_rows:
        return {
            "players_created": 0,
            "players_updated": 0,
            "links_created": 0,
            "links_updated": 0,
            "links_removed": 0,
            "slots_checked": 0,
            "already_correct": 0,
            "ambiguous_contacts": 0,
        }

    players = session.exec(select(Player).where(Player.tournament_id == tournament_id)).all()
    from app.services.player_identity import index_by_contact

    players_by_phone = index_by_contact(players, "phone_e164")

    team_ids = [t.id for t in team_rows if t.id is not None]
    links = session.exec(
        select(TeamPlayer).where(TeamPlayer.team_id.in_(team_ids))  # type: ignore
    ).all()
    links_by_team_slot: dict[tuple[int, int], TeamPlayer] = {
        (link.team_id, int(link.lineup_slot)): link for link in links if link.lineup_slot in (1, 2)
    }
    links_by_team_player: dict[tuple[int, int], TeamPlayer] = {(link.team_id, link.player_id): link for link in links}

    stats = {
        "players_created": 0,
        "players_updated": 0,
        "links_created": 0,
        "links_updated": 0,
        "links_removed": 0,
        "slots_checked": 0,
        "already_correct": 0,
        "ambiguous_contacts": 0,
    }

    for team in team_rows:
        if team.id is None:
            continue
        team_id = team.id
        p1_name, p2_name = _team_player_names(team)
        stats["slots_checked"] += 2

        desired_by_slot: dict[int, Player] = {}
        seen_player_ids: set[int] = set()
        from app.services.player_roster_sync import resolve_roster_player_for_slot

        for slot, player_name in ((1, p1_name), (2, p2_name)):
            phone_e164 = _team_slot_phone(team, slot)
            player = resolve_roster_player_for_slot(
                players=players,
                links=links,
                team_id=team_id,
                slot_name=player_name,
                slot_phone=phone_e164,
                slot_email=_team_slot_email(team, slot),
            )
            owners = players_by_phone.get(phone_e164 or "", [])
            if player is None and owners:
                from app.services.person_names import roster_names_match

                named = [
                    owner
                    for owner in owners
                    if roster_names_match(player_name, owner.full_name)
                    or roster_names_match(player_name, owner.display_name)
                ]
                if len(named) == 1:
                    player = named[0]
                elif named or not roster_names_match(player_name, player_name):
                    stats["ambiguous_contacts"] += 1
                    continue
            if player is None:
                if not phone_e164:
                    continue
                player = Player(
                    tournament_id=tournament_id,
                    full_name=player_name or f"Team {team_id} Player {slot}",
                    display_name=player_name or None,
                    phone_e164=phone_e164,
                    email=_team_slot_email(team, slot),
                    sms_consent_status="unknown",
                    sms_consent_source="team_phone_sync",
                    sms_consent_updated_at=datetime.now(timezone.utc),
                )
                session.add(player)
                session.flush()
                players.append(player)
                players_by_phone.setdefault(phone_e164, []).append(player)
                stats["players_created"] += 1
            else:
                updated = False
                # Never rename a player to a different person because the team
                # still has the replaced partner's phone.
                if player_name and (not player.full_name or player.full_name.startswith("Unknown (")):
                    player.full_name = player_name
                    player.display_name = player_name
                    updated = True
                if not player.email:
                    email = _team_slot_email(team, slot)
                    if email:
                        player.email = email
                        updated = True
                if updated:
                    player.updated_at = datetime.now(timezone.utc)
                    session.add(player)
                    stats["players_updated"] += 1

            player_id = player.id
            if player_id is None or player_id in seen_player_ids:
                continue
            seen_player_ids.add(player_id)
            desired_by_slot[slot] = player

        # Remove stale slot links where no current phone exists for that slot.
        for slot in (1, 2):
            if slot in desired_by_slot:
                continue
            stale = links_by_team_slot.get((team_id, slot))
            if stale is None:
                stats["already_correct"] += 1
                continue
            session.delete(stale)
            stats["links_removed"] += 1
            links_by_team_slot.pop((team_id, slot), None)
            links_by_team_player.pop((team_id, stale.player_id), None)

        for slot, player in desired_by_slot.items():
            player_id = player.id
            if player_id is None:
                continue
            existing_slot_link = links_by_team_slot.get((team_id, slot))
            existing_pair_link = links_by_team_player.get((team_id, player_id))

            if existing_pair_link:
                changed = False
                if existing_pair_link.lineup_slot != slot:
                    existing_pair_link.lineup_slot = slot
                    changed = True
                if existing_pair_link.role is None:
                    existing_pair_link.role = "player"
                    changed = True
                if existing_pair_link.is_primary_contact != (slot == 1):
                    existing_pair_link.is_primary_contact = slot == 1
                    changed = True
                if changed:
                    session.add(existing_pair_link)
                    stats["links_updated"] += 1
                else:
                    stats["already_correct"] += 1

                if existing_slot_link is not None and existing_slot_link.id != existing_pair_link.id:
                    session.delete(existing_slot_link)
                    stats["links_removed"] += 1
                    links_by_team_player.pop((team_id, existing_slot_link.player_id), None)
                    links_by_team_slot.pop((team_id, slot), None)

                links_by_team_slot[(team_id, slot)] = existing_pair_link
                links_by_team_player[(team_id, player_id)] = existing_pair_link
                continue

            if existing_slot_link is not None:
                old_player_id = existing_slot_link.player_id
                existing_slot_link.player_id = player_id
                existing_slot_link.role = existing_slot_link.role or "player"
                existing_slot_link.is_primary_contact = slot == 1
                session.add(existing_slot_link)
                stats["links_updated"] += 1
                links_by_team_player.pop((team_id, old_player_id), None)
                links_by_team_player[(team_id, player_id)] = existing_slot_link
                links_by_team_slot[(team_id, slot)] = existing_slot_link
                continue

            created_link = TeamPlayer(
                team_id=team_id,
                player_id=player_id,
                lineup_slot=slot,
                role="player",
                is_primary_contact=(slot == 1),
            )
            session.add(created_link)
            session.flush()
            links_by_team_slot[(team_id, slot)] = created_link
            links_by_team_player[(team_id, player_id)] = created_link
            stats["links_created"] += 1

    return stats


def _team_targets_from_player_contacts(
    session: Session,
    tournament_id: int,
    team: Team,
) -> List[dict]:
    """Resolve team recipients from TeamPlayer -> Player links only."""
    if team.id is None:
        return []
    links = session.exec(
        select(TeamPlayer).where(
            TeamPlayer.team_id == team.id,
            TeamPlayer.lineup_slot.in_([1, 2]),  # type: ignore
        )
    ).all()
    if not links:
        return []

    player_ids = [link.player_id for link in links if link.player_id is not None]
    if not player_ids:
        return []
    players = session.exec(
        select(Player).where(
            Player.id.in_(player_ids),  # type: ignore
            Player.tournament_id == tournament_id,
        )
    ).all()
    player_by_id = {p.id: p for p in players if p.id is not None}

    ordered_links = sorted(
        links,
        key=lambda link: (
            99 if link.lineup_slot is None else int(link.lineup_slot),
            0 if link.is_primary_contact else 1,
            link.id or 0,
        ),
    )

    from app.services.person_names import roster_names_match
    from app.services.player_roster_sync import identity_slot_name

    targets: List[dict] = []
    seen_phones: set[str] = set()
    for link in ordered_links:
        player = player_by_id.get(link.player_id)
        if not player or not player.phone_e164:
            continue
        slot = int(link.lineup_slot or 0)
        identity_name = identity_slot_name(team, slot) if slot in (1, 2) else ""
        player_name = player.full_name or player.display_name or ""
        if not roster_names_match(identity_name, player_name):
            _remember_contact_review(
                session,
                team,
                identity_name or player_name,
                "unverified",
                "Linked player is not confirmed by a full name.",
                slot if slot in (1, 2) else None,
            )
            continue
        try:
            phone = format_e164(player.phone_e164)
        except ValueError:
            continue
        if phone in seen_phones:
            continue
        seen_phones.add(phone)
        targets.append(
            {
                "phone": phone,
                "team_id": team.id,
                "team_name": team.name,
                "player_id": player.id,
                "player_name": player.display_name or player.full_name,
            }
        )
    return targets


def _team_sms_targets(
    session: Session,
    tournament_id: int,
    team: Team,
    *,
    player_contacts_only: bool,
) -> List[dict]:
    roster_targets = _team_targets_from_current_roster(session, tournament_id, team)
    if player_contacts_only:
        roster_targets = [target for target in roster_targets if target.get("player_id")]
    if roster_targets:
        return roster_targets
    if player_contacts_only:
        return _team_targets_from_player_contacts(session, tournament_id, team)
    return []


def _clear_sms_roster_cache(session: Session) -> None:
    session.info.pop("sms_roster_bundle", None)


def _tournament_roster_bundle(session: Session, tournament_id: int) -> tuple[list, list]:
    cache = session.info.setdefault("sms_roster_bundle", {})
    cached = cache.get(tournament_id)
    if cached is not None:
        return cached
    players = list(session.exec(select(Player).where(Player.tournament_id == tournament_id)).all())
    event_ids = [e.id for e in session.exec(select(Event).where(Event.tournament_id == tournament_id)).all() if e.id]
    teams = (
        list(session.exec(select(Team).where(Team.event_id.in_(event_ids))).all())  # type: ignore
        if event_ids
        else []
    )
    team_ids = [t.id for t in teams if t.id is not None]
    links = (
        list(session.exec(select(TeamPlayer).where(TeamPlayer.team_id.in_(team_ids))).all())  # type: ignore
        if team_ids
        else []
    )
    bundle = (players, links)
    cache[tournament_id] = bundle
    return bundle


def _rwos_slot_contacts(session: Session, tournament_id: int) -> dict[str, tuple]:
    """Authoritative RW-OS name and phone for each team key and slot. Empty when no snapshot is stored."""
    cached = session.info.get("sms_rwos_contacts")
    if cached is not None and cached[0] == tournament_id:
        return cached[1]
    contacts: dict[str, tuple] = {}
    try:
        from app.services.rw_os_import import (
            get_latest_import_for_tournament,
            import_snapshot_teams,
            parse_teams,
        )

        row = get_latest_import_for_tournament(session, tournament_id)
        if row is not None:
            for team in parse_teams(import_snapshot_teams(row)):
                contacts[team.team_key] = (
                    team.player1.name,
                    team.player1.cellphone,
                    team.player1.rw_id,
                    team.player2.name,
                    team.player2.cellphone,
                    team.player2.rw_id,
                )
    except Exception:
        contacts = {}
    session.info["sms_rwos_contacts"] = (tournament_id, contacts)
    return contacts


def _remember_contact_review(
    session: Session,
    team: Team,
    player_name: str,
    status: str,
    reason: str,
    slot: int | None = None,
) -> None:
    if not reason:
        return
    session.info.setdefault("sms_contact_review", []).append(
        {
            "team_id": team.id,
            "team_name": team.name,
            "player_name": player_name,
            "status": status,
            "reason": reason,
            "slot": slot,
        }
    )


def _team_targets_from_current_roster(
    session: Session,
    tournament_id: int,
    team: Team,
) -> List[dict]:
    if team.id is None:
        return []
    from app.services.player_roster_sync import (
        classify_text_recipient,
        identity_slot_name,
        resolve_roster_player_for_slot,
    )

    players, links = _tournament_roster_bundle(session, tournament_id)
    rwos = _rwos_slot_contacts(session, tournament_id).get(getattr(team, "source_team_key", None) or "")
    targets: List[dict] = []
    seen_phones: set[str] = set()
    for slot in (1, 2):
        identity_name = identity_slot_name(team, slot)
        slot_phone = _team_slot_phone(team, slot)
        player = resolve_roster_player_for_slot(
            players=players,
            links=links,
            team_id=team.id,
            slot_name=identity_name,
            slot_phone=slot_phone,
            slot_email=_team_slot_email(team, slot),
        )
        rwos_name = rwos[0] if rwos and slot == 1 else rwos[3] if rwos else None
        rwos_phone = rwos[1] if rwos and slot == 1 else rwos[4] if rwos else None
        rwos_rw_id = rwos[2] if rwos and slot == 1 else rwos[5] if rwos else None
        slot_rw_id = getattr(team, "player1_rw_id", None) if slot == 1 else getattr(team, "player2_rw_id", None)
        status, phone, reason = classify_text_recipient(
            identity_name=identity_name,
            slot_phone=slot_phone,
            player=player,
            rwos_name=rwos_name,
            rwos_phone=rwos_phone,
            slot_rw_id=slot_rw_id,
            rwos_rw_id=rwos_rw_id,
        )
        if status in {"unverified", "conflict"} and reason:
            _remember_contact_review(session, team, identity_name or (player.full_name if player else ""), status, reason, slot)
        if status not in {"verified", "present"} or not phone:
            continue
        if phone in seen_phones:
            continue
        seen_phones.add(phone)
        targets.append(
            {
                "phone": phone,
                "team_id": team.id,
                "team_name": team.name,
                "player_id": player.id if player is not None else None,
                "player_name": (player.full_name if player is not None and player.full_name else identity_name),
            }
        )
    return targets


def _is_phone_send_allowed(
    session: Session,
    tournament_id: int,
    phone_e164: str,
) -> tuple[bool, str]:
    """
    Determine if an operational tournament text can be sent to a phone number.

    A registered player does not need sms_consent_status opted_in. unknown,
    including a team_phone_sync source, remains eligible. STOP and opted_out
    block the number. A phone with no Player row stays eligible for the legacy
    team-field flow. This does not write consent.
    """
    players = session.exec(
        select(Player).where(
            Player.tournament_id == tournament_id,
            Player.phone_e164 == phone_e164,
        )
    ).all()
    if not players:
        return True, "unknown"

    consents = [(player.sms_consent_status or "unknown").lower() for player in players]
    if "opted_out" in consents:
        return False, "opted_out"
    return True, consents[0]


def _validate_twilio_signature(
    request: Request,
    form_values: dict[str, str],
) -> None:
    """
    Validate X-Twilio-Signature when auth token is configured.

    In local/test mode without Twilio auth token configured, validation is skipped.
    """
    twilio = get_twilio_service()
    auth_token = twilio.auth_token
    if not auth_token:
        return

    signature = request.headers.get("X-Twilio-Signature")
    if not signature:
        raise HTTPException(403, "Missing Twilio signature")

    try:
        from twilio.request_validator import RequestValidator

        validator = RequestValidator(auth_token)
        is_valid = validator.validate(
            str(request.url),
            form_values,
            signature,
        )
    except Exception as exc:
        logger.exception("Twilio signature verification error: %s", exc)
        raise HTTPException(403, "Invalid Twilio signature")

    if not is_valid:
        raise HTTPException(403, "Invalid Twilio signature")


async def _parse_twilio_form(request: Request) -> dict[str, str]:
    """
    Parse x-www-form-urlencoded Twilio webhook payload without python-multipart.
    """
    raw_body = (await request.body()).decode("utf-8")
    return {k: v for k, v in parse_qsl(raw_body, keep_blank_values=True)}


_STOP_KEYWORDS = {"STOP", "STOPALL", "UNSUBSCRIBE", "CANCEL", "END", "QUIT"}
_START_KEYWORDS = {"START", "UNSTOP"}
_HELP_KEYWORDS = {"HELP"}


def _send_to_phone_targets(
    session: Session,
    tournament_id: int,
    targets: List[dict],
    message: str,
    message_type: str,
    trigger: str = "manual",
    dedupe_key: Optional[str] = None,
    skipped_no_phone: int = 0,
    skipped_unverified: int = 0,
    status_callback_base_url: Optional[str] = None,
    send_sms: Optional[Callable[..., dict]] = None,
    sent_by_user_id: Optional[int] = None,
) -> SmsSendResponse:
    """Send to explicit phone targets with consent + dedupe + delivery-mode protections."""
    # Reading an expired row after commit opens a new write transaction.
    # Keep the loaded values in memory so the Twilio call cannot re-lock the desk.
    session.expire_on_commit = False
    twilio = get_twilio_service()
    normalized_message = _normalize_sms_message(message)
    settings = session.exec(
        select(TournamentSmsSettings).where(TournamentSmsSettings.tournament_id == tournament_id)
    ).first()
    if settings is not None and not bool(getattr(settings, "texts_enabled", True)):
        return SmsSendResponse(
            total=0,
            sent=0,
            failed=0,
            skipped_no_phone=skipped_no_phone,
            skipped_consent=0,
            skipped_dedupe=0,
            skipped_test_mode=0,
            redirected=0,
            message_type=message_type,
            results=[],
        )

    delivery_mode = _resolve_delivery_mode(settings)
    test_allowlist = _allowlist_set(getattr(settings, "test_allowlist", None) if settings else None)
    redirect_phone = str(getattr(settings, "redirect_phone", None) or "").strip() or None

    # Never silently fall back to live delivery when redirect is requested.
    if delivery_mode == SMS_DELIVERY_MODE_REDIRECT:
        if not redirect_phone:
            raise HTTPException(
                400,
                "Redirect delivery mode requires a valid redirect_phone. "
                "Set redirect_phone before sending, or switch delivery_mode.",
            )
        try:
            redirect_phone = format_e164(redirect_phone)
        except ValueError as exc:
            raise HTTPException(
                400,
                f"Redirect delivery mode has an invalid redirect_phone: {exc}",
            ) from exc

    status_callback_url = _status_callback_url_for_tournament(
        tournament_id,
        request_base_url=status_callback_base_url,
    )
    if status_callback_url is None and bool(getattr(twilio, "is_configured", False)):
        logger.warning(
            "SMS status callback URL not configured; outbound statuses may remain queued. "
            "Set SMS_STATUS_CALLBACK_BASE_URL to enable delivery updates."
        )

    # Allowlist-only: inject allowlist phones into manual tournament blasts for smoke tests.
    # Redirect mode must NOT inject — every intended recipient becomes its own redirected send.
    if (
        delivery_mode == SMS_DELIVERY_MODE_ALLOWLIST
        and trigger == "manual"
        and message_type == "tournament_blast"
        and test_allowlist
    ):
        existing_phones = {str(t.get("phone", "")).strip() for t in targets}
        for phone in sorted(test_allowlist):
            if phone not in existing_phones:
                targets.append(
                    {
                        "phone": phone,
                        "team_id": None,
                        "team_name": "Test Allowlist",
                        "player_id": None,
                        "player_name": "Test Allowlist",
                    }
                )

    results: List[SmsSendResult] = []
    sent_count = 0
    failed_count = 0
    skipped_consent_count = 0
    skipped_dedupe_count = 0
    skipped_test_mode_count = 0
    redirected_count = 0
    already_sent_phones = (
        _phones_already_sent_blast(session, tournament_id, normalized_message)
        if message_type == "tournament_blast"
        else set()
    )

    def _persist_sms_log() -> None:
        try:
            session.commit()
        except Exception:
            logger.exception("SMS send commit failed for tournament=%s type=%s", tournament_id, message_type)
            try:
                session.rollback()
            except Exception:
                logger.exception("SMS send rollback failed for tournament=%s", tournament_id)
            _clear_sms_roster_cache(session)
            raise
        # A commit that expires rows can reopen a write transaction as soon as
        # any attribute is read. Drop that transaction before Twilio is called.
        if session.in_transaction():
            session.rollback()

    for target in targets:
        texts_still_on, current_mode = _current_send_gate(session, tournament_id)
        if not texts_still_on or current_mode != delivery_mode:
            logger.warning(
                "Stopping SMS send for tournament=%s type=%s texts_enabled=%s mode=%s->%s",
                tournament_id,
                message_type,
                texts_still_on,
                delivery_mode,
                current_mode,
            )
            break
        phone = target["phone"]
        team_id = target.get("team_id")
        team_name = target.get("team_name")
        player_id = target.get("player_id")
        player_name = target.get("player_name")

        if phone in already_sent_phones:
            skipped_dedupe_count += 1
            results.append(
                SmsSendResult(
                    phone=phone,
                    team_id=team_id,
                    team_name=team_name,
                    player_id=player_id,
                    player_name=player_name,
                    status="deduped",
                    error="Already sent this tournament text",
                    intended_phone=phone,
                    delivery_phone=None,
                )
            )
            continue

        if dedupe_key:
            existing = _existing_dedupe_log(
                session,
                tournament_id=tournament_id,
                intended_phone=phone,
                message_type=message_type,
                dedupe_key=dedupe_key,
            )
            if existing:
                skipped_dedupe_count += 1
                results.append(
                    SmsSendResult(
                        phone=phone,
                        team_id=team_id,
                        team_name=team_name,
                        player_id=player_id,
                        player_name=player_name,
                        status="deduped",
                        error=f"Skipped duplicate send for dedupe_key={dedupe_key}",
                        intended_phone=phone,
                        delivery_phone=None,
                    )
                )
                continue

        if delivery_mode == SMS_DELIVERY_MODE_ALLOWLIST and phone not in test_allowlist:
            skipped_test_mode_count += 1
            blocked_reason = "Allowlist delivery mode: recipient not in test_allowlist"
            session.add(
                SmsLog(
                    tournament_id=tournament_id,
                    team_id=team_id,
                    player_id=player_id,
                    sent_by_user_id=sent_by_user_id,
                    phone_number=phone,
                    intended_phone_number=phone,
                    message_body=normalized_message,
                    message_type=message_type,
                    twilio_sid=None,
                    status="blocked_test_mode",
                    error_message=blocked_reason,
                    trigger=trigger,
                    dedupe_key=dedupe_key,
                    sent_at=datetime.now(timezone.utc),
                )
            )
            _persist_sms_log()
            results.append(
                SmsSendResult(
                    phone=phone,
                    team_id=team_id,
                    team_name=team_name,
                    player_id=player_id,
                    player_name=player_name,
                    status="blocked_test_mode",
                    error=blocked_reason,
                    intended_phone=phone,
                    delivery_phone=None,
                )
            )
            continue

        is_allowed, consent_state = _is_phone_send_allowed(
            session=session,
            tournament_id=tournament_id,
            phone_e164=phone,
        )
        if not is_allowed:
            skipped_consent_count += 1
            blocked_reason = "Recipient has opted out of SMS for this tournament"
            session.add(
                SmsLog(
                    tournament_id=tournament_id,
                    team_id=team_id,
                    player_id=player_id,
                    sent_by_user_id=sent_by_user_id,
                    phone_number=phone,
                    intended_phone_number=phone,
                    message_body=normalized_message,
                    message_type=message_type,
                    twilio_sid=None,
                    status="blocked_consent",
                    error_message=blocked_reason,
                    trigger=trigger,
                    dedupe_key=dedupe_key,
                    sent_at=datetime.now(timezone.utc),
                )
            )
            _persist_sms_log()
            results.append(
                SmsSendResult(
                    phone=phone,
                    team_id=team_id,
                    team_name=team_name,
                    player_id=player_id,
                    player_name=player_name,
                    status="blocked_consent",
                    error=f"{blocked_reason} (state={consent_state})",
                    intended_phone=phone,
                    delivery_phone=None,
                )
            )
            continue

        is_redirect = delivery_mode == SMS_DELIVERY_MODE_REDIRECT
        delivery_phone = redirect_phone if is_redirect else phone
        outbound_body = _redirect_body(phone, normalized_message) if is_redirect else normalized_message

        # The live database is SQLite with BEGIN IMMEDIATE, so any open
        # transaction locks the whole file. Release it before the provider
        # call or check-in, scoring, and court assignment wait on every text.
        _persist_sms_log()

        deliver = send_sms or twilio.send_sms
        send_result = deliver(
            delivery_phone,
            outbound_body,
            status_callback_url=status_callback_url,
        )
        provider_status = send_result.get("status", "failed")
        if provider_status in ("queued", "sent", "dry_run"):
            sent_count += 1
            if is_redirect:
                redirected_count += 1
                status = "sent_redirect"
            else:
                status = provider_status
        else:
            failed_count += 1
            status = provider_status

        session.add(
            SmsLog(
                tournament_id=tournament_id,
                team_id=team_id,
                player_id=player_id,
                sent_by_user_id=sent_by_user_id,
                phone_number=delivery_phone,
                intended_phone_number=phone,
                message_body=outbound_body,
                message_type=message_type,
                twilio_sid=send_result.get("sid"),
                status=status,
                error_message=send_result.get("error"),
                trigger=trigger,
                dedupe_key=dedupe_key,
                sent_at=datetime.now(timezone.utc),
            )
        )
        _persist_sms_log()
        results.append(
            SmsSendResult(
                phone=delivery_phone if is_redirect else phone,
                team_id=team_id,
                team_name=team_name,
                player_id=player_id,
                player_name=player_name,
                status=status,
                error=send_result.get("error"),
                intended_phone=phone,
                delivery_phone=delivery_phone,
            )
        )

    _persist_sms_log()
    return SmsSendResponse(
        total=len(results),
        sent=sent_count,
        failed=failed_count,
        skipped_no_phone=skipped_no_phone,
        skipped_consent=skipped_consent_count,
        skipped_dedupe=skipped_dedupe_count,
        skipped_test_mode=skipped_test_mode_count,
        skipped_unverified=skipped_unverified,
        redirected=redirected_count,
        message_type=message_type,
        results=results,
        needs_review=list(session.info.get("sms_contact_review") or []),
    )


def _send_to_teams(
    session: Session,
    tournament_id: int,
    teams: List[Team],
    message: str,
    message_type: str,
    trigger: str = "manual",
    dedupe_key: Optional[str] = None,
    status_callback_base_url: Optional[str] = None,
) -> SmsSendResponse:
    """Send to all phone numbers found on a team list."""
    player_contacts_only = _player_contacts_only_enabled(session, tournament_id)
    targets: List[dict] = []
    skipped_no_phone = 0
    skipped_unverified = 0
    session.info["sms_contact_review"] = []
    for team in teams:
        team_targets = _team_sms_targets(
            session=session,
            tournament_id=tournament_id,
            team=team,
            player_contacts_only=player_contacts_only,
        )
        if not team_targets:
            if any(item.get("team_id") == team.id for item in session.info.get("sms_contact_review") or []):
                skipped_unverified += 1
            else:
                skipped_no_phone += 1
            continue
        targets.extend(team_targets)

    return _send_to_phone_targets(
        session=session,
        tournament_id=tournament_id,
        targets=targets,
        message=message,
        message_type=message_type,
        trigger=trigger,
        dedupe_key=dedupe_key,
        skipped_no_phone=skipped_no_phone,
        skipped_unverified=skipped_unverified,
        status_callback_base_url=status_callback_base_url,
    )


def _get_teams_for_event(
    session: Session,
    tournament_id: int,
    event_id: int,
) -> List[Team]:
    event = session.get(Event, event_id)
    if not event or event.tournament_id != tournament_id:
        raise HTTPException(404, f"Event {event_id} not found in tournament")

    return [team for team in _get_all_teams_for_tournament(session, tournament_id) if team.event_id == event_id]


def _get_teams_for_division(
    session: Session,
    tournament_id: int,
    division: str,
) -> List[Team]:
    raw = division.strip()
    division_norm = _normalize_match_key(raw)

    events = session.exec(select(Event).where(Event.tournament_id == tournament_id)).all()
    if not events:
        return []

    # Backward-compatible category matching ("mixed" / "womens")
    category_aliases = {
        "mixed": "mixed",
        "womens": "womens",
        "women": "womens",
        "women s": "womens",
        "women's": "womens",
    }
    category_match = category_aliases.get(division_norm)

    matched_event_ids: List[int] = []
    if category_match:
        matched_event_ids = [e.id for e in events if _event_category_text(e) == category_match]
    else:
        matched_event_ids = [e.id for e in events if division_norm in _event_lookup_keys(e)]

    if not matched_event_ids:
        valid_divisions = sorted({_event_category_text(e) for e in events})
        sample_named = sorted(
            {(("Women's" if _event_category_text(e) == "womens" else "Mixed") + f" {e.name}").strip() for e in events}
        )
        raise HTTPException(
            400,
            "Invalid division '{division}'. Must be one of: {valid}. "
            "Or an event-style division label like: {example}".format(
                division=division,
                valid=", ".join(valid_divisions),
                example=", ".join(sample_named[:6]),
            ),
        )

    return [
        team
        for team in _get_all_teams_for_tournament(session, tournament_id)
        if team.event_id in matched_event_ids
    ]


def _preview_for_teams(
    session: Session,
    tournament_id: int,
    teams: List[Team],
    message: str,
) -> SmsPreviewResponse:
    player_contacts_only = _player_contacts_only_enabled(session, tournament_id)
    normalized_message = _normalize_sms_message(message)
    recipients = []
    teams_without = 0
    total_messages = 0
    session.info["sms_contact_review"] = []
    for team in teams:
        team_targets = _team_sms_targets(
            session=session,
            tournament_id=tournament_id,
            team=team,
            player_contacts_only=player_contacts_only,
        )
        phones = [str(t["phone"]) for t in team_targets if t.get("phone")]
        if not phones:
            teams_without += 1
            continue
        total_messages += len(phones)
        recipients.append(
            SmsPreviewRecipient(
                team_id=team.id,
                team_name=team.name,
                phones=phones,
                message=normalized_message,
            )
        )

    return SmsPreviewResponse(
        total_teams=len(teams),
        total_messages=total_messages,
        teams_without_phone=teams_without,
        recipients=recipients,
        needs_review=[SmsReviewItem(**item) for item in session.info.get("sms_contact_review") or []],
    )


def _serialize_phone_list(
    phone_list: SmsPhoneList,
    members: List[SmsPhoneListMember],
) -> SmsPhoneListResponse:
    return SmsPhoneListResponse(
        id=phone_list.id or 0,
        tournament_id=phone_list.tournament_id,
        name=phone_list.name,
        member_count=len(members),
        created_at=phone_list.created_at,
        updated_at=phone_list.updated_at,
        members=[
            SmsPhoneListMemberResponse(
                id=member.id or 0,
                raw_name=member.raw_name,
                phone_number=member.phone_number,
            )
            for member in members
        ],
    )


def _get_phone_list_or_404(
    session: Session,
    tournament_id: int,
    phone_list_id: int,
) -> SmsPhoneList:
    phone_list = session.get(SmsPhoneList, phone_list_id)
    if not phone_list or phone_list.tournament_id != tournament_id:
        raise HTTPException(404, f"Phone list {phone_list_id} not found")
    return phone_list


def _get_phone_list_members(
    session: Session,
    phone_list_id: int,
) -> List[SmsPhoneListMember]:
    members = session.exec(
        select(SmsPhoneListMember)
        .where(SmsPhoneListMember.phone_list_id == phone_list_id)
        .order_by(SmsPhoneListMember.id.asc())
    ).all()
    return list(members)


def _parse_phone_list_import_rows(raw_text: str) -> tuple[List[dict], List[SmsPhoneListRejectedRow]]:
    lines = [line.rstrip("\r") for line in (raw_text or "").splitlines() if line.strip()]
    if not lines:
        raise HTTPException(400, "Paste phone rows or upload a plain text / TSV list")

    parsed: List[dict] = []
    rejected: List[SmsPhoneListRejectedRow] = []
    seen: set[str] = set()

    for line_num, raw_line in enumerate(lines, start=1):
        cells = [cell.strip() for cell in raw_line.split("\t")]
        if not cells:
            continue

        lowered = " ".join(cells).lower()
        if any(token in lowered for token in ("phone", "cell", "mobile")) and not re.search(r"\d", lowered):
            continue

        raw_name: Optional[str] = None
        phone_candidate = ""
        if len(cells) == 1:
            phone_candidate = cells[0]
        else:
            raw_name = cells[0] or None
            phone_candidate = cells[1]

        try:
            phone_number = format_e164(phone_candidate)
        except ValueError as exc:
            rejected.append(
                SmsPhoneListRejectedRow(
                    line=line_num,
                    text=raw_line[:120],
                    reason=str(exc),
                )
            )
            continue

        if phone_number in seen:
            continue
        seen.add(phone_number)
        parsed.append(
            {
                "raw_name": raw_name,
                "phone_number": phone_number,
            }
        )

    if not parsed and not rejected:
        raise HTTPException(400, "No valid phone numbers found in the uploaded list")
    return parsed, rejected


def _preview_phone_targets(
    targets: List[dict],
    message: str,
) -> SmsPreviewResponse:
    normalized_message = _normalize_sms_message(message)
    recipients: List[SmsPreviewRecipient] = []
    for target in targets:
        recipients.append(
            SmsPreviewRecipient(
                team_id=None,
                team_name=None,
                player_id=None,
                player_name=target.get("player_name"),
                phones=[target["phone"]],
                message=normalized_message,
            )
        )
    return SmsPreviewResponse(
        total_teams=len(targets),
        total_messages=len(targets),
        teams_without_phone=0,
        recipients=recipients,
    )


def _render_template(
    template_body: str,
    **kwargs,
) -> str:
    """
    Render a message template with placeholders.

    Supports: {tournament_name}, {team_name}, {date}, {time},
              {court}, {match_code}, {opponent}, {day_number}

    Unknown placeholders are left as-is (not crash).
    """
    try:
        return template_body.format_map({k: v for k, v in kwargs.items() if v is not None})
    except (KeyError, ValueError, IndexError):
        # If template has placeholders we don't have values for,
        # do a safe partial render
        result = template_body
        for key, value in kwargs.items():
            if value is not None:
                result = result.replace(f"{{{key}}}", str(value))
        return result


# ---------------------------------------------------------------------------
# Status endpoint
# ---------------------------------------------------------------------------


@router.get("/status", response_model=SmsStatusResponse)
def get_sms_status(
    tournament_id: int,
    session: Session = Depends(get_session),
):
    """Check SMS configuration status for a tournament."""
    _get_tournament_or_404(session, tournament_id)
    twilio = get_twilio_service()

    teams = _get_all_teams_for_tournament(session, tournament_id)
    player_contacts_only = _player_contacts_only_enabled(session, tournament_id)
    teams_with_phones = sum(
        1
        for t in teams
        if _team_sms_targets(
            session=session,
            tournament_id=tournament_id,
            team=t,
            player_contacts_only=player_contacts_only,
        )
    )
    phone_slots, phones_on_file = _draw_phone_coverage(
        session,
        tournament_id,
        teams,
        player_contacts_only=player_contacts_only,
    )

    settings = session.exec(
        select(TournamentSmsSettings).where(TournamentSmsSettings.tournament_id == tournament_id)
    ).first()

    return SmsStatusResponse(
        twilio_configured=twilio.is_configured,
        from_number=twilio.from_number if twilio.is_configured else None,
        tournament_has_settings=settings is not None,
        total_teams=len(teams),
        teams_with_phones=teams_with_phones,
        phone_slots=phone_slots,
        phones_on_file=phones_on_file,
    )


@router.get("/players", response_model=List[SmsPlayerLookupItem])
def get_sms_players(
    tournament_id: int,
    session: Session = Depends(get_session),
):
    """List existing Player rows for player-target lookup in SMS UI."""
    _get_tournament_or_404(session, tournament_id)
    from app.services.player_roster_sync import active_tournament_player_ids

    active_ids = active_tournament_player_ids(session, tournament_id)
    players = session.exec(select(Player).where(Player.tournament_id == tournament_id)).all()
    players = [p for p in players if p.id is not None and p.id in active_ids]
    players.sort(
        key=lambda p: (
            (p.display_name or p.full_name or "").lower(),
            (p.phone_e164 or ""),
            p.id or 0,
        )
    )
    return [
        SmsPlayerLookupItem(
            player_id=p.id,  # type: ignore[arg-type]
            player_name=p.display_name or p.full_name,
            phone_e164=p.phone_e164,
            consent_status=(p.sms_consent_status or "unknown").lower(),
        )
        for p in players
    ]


@router.get("/phone-lists", response_model=List[SmsPhoneListResponse])
def get_sms_phone_lists(
    tournament_id: int,
    session: Session = Depends(get_session),
):
    _get_tournament_or_404(session, tournament_id)
    phone_lists = session.exec(
        select(SmsPhoneList)
        .where(SmsPhoneList.tournament_id == tournament_id)
        .order_by(SmsPhoneList.name.asc(), SmsPhoneList.id.asc())
    ).all()
    responses: List[SmsPhoneListResponse] = []
    for phone_list in phone_lists:
        members = _get_phone_list_members(session, phone_list.id or 0)
        responses.append(_serialize_phone_list(phone_list, members))
    return responses


@router.post("/phone-lists", response_model=SmsPhoneListResponse)
def create_sms_phone_list(
    tournament_id: int,
    body: SmsPhoneListCreateRequest,
    session: Session = Depends(get_session),
):
    _get_tournament_or_404(session, tournament_id)
    name = (body.name or "").strip()
    if not name:
        raise HTTPException(400, "List name is required")

    existing = session.exec(
        select(SmsPhoneList).where(
            SmsPhoneList.tournament_id == tournament_id,
            SmsPhoneList.name == name,
        )
    ).first()
    if existing:
        raise HTTPException(409, f"Phone list '{name}' already exists")

    phone_list = SmsPhoneList(
        tournament_id=tournament_id,
        name=name,
        updated_at=datetime.now(timezone.utc),
    )
    session.add(phone_list)
    session.commit()
    session.refresh(phone_list)
    return _serialize_phone_list(phone_list, [])


@router.patch("/phone-lists/{phone_list_id}", response_model=SmsPhoneListResponse)
def rename_sms_phone_list(
    tournament_id: int,
    phone_list_id: int,
    body: SmsPhoneListRenameRequest,
    session: Session = Depends(get_session),
):
    _get_tournament_or_404(session, tournament_id)
    phone_list = _get_phone_list_or_404(session, tournament_id, phone_list_id)
    name = (body.name or "").strip()
    if not name:
        raise HTTPException(400, "List name is required")

    existing = session.exec(
        select(SmsPhoneList).where(
            SmsPhoneList.tournament_id == tournament_id,
            SmsPhoneList.name == name,
            SmsPhoneList.id != phone_list_id,
        )
    ).first()
    if existing:
        raise HTTPException(409, f"Phone list '{name}' already exists")

    phone_list.name = name
    phone_list.updated_at = datetime.now(timezone.utc)
    session.add(phone_list)
    session.commit()
    session.refresh(phone_list)
    members = _get_phone_list_members(session, phone_list_id)
    return _serialize_phone_list(phone_list, members)


@router.delete("/phone-lists/{phone_list_id}")
def delete_sms_phone_list(
    tournament_id: int,
    phone_list_id: int,
    session: Session = Depends(get_session),
):
    _get_tournament_or_404(session, tournament_id)
    phone_list = _get_phone_list_or_404(session, tournament_id, phone_list_id)
    members = _get_phone_list_members(session, phone_list_id)
    for member in members:
        session.delete(member)
    session.delete(phone_list)
    session.commit()
    return {"ok": True}


@router.post("/phone-lists/{phone_list_id}/import", response_model=SmsPhoneListImportResponse)
def import_sms_phone_list_members(
    tournament_id: int,
    phone_list_id: int,
    body: SmsPhoneListImportRequest,
    session: Session = Depends(get_session),
):
    _get_tournament_or_404(session, tournament_id)
    phone_list = _get_phone_list_or_404(session, tournament_id, phone_list_id)
    parsed_rows, rejected_rows = _parse_phone_list_import_rows(body.raw_text)

    existing_members = _get_phone_list_members(session, phone_list_id)
    for member in existing_members:
        session.delete(member)
    session.flush()

    created_members: List[SmsPhoneListMember] = []
    for row in parsed_rows:
        member = SmsPhoneListMember(
            phone_list_id=phone_list_id,
            raw_name=row.get("raw_name"),
            phone_number=row["phone_number"],
        )
        session.add(member)
        created_members.append(member)

    phone_list.updated_at = datetime.now(timezone.utc)
    session.add(phone_list)
    session.commit()
    session.refresh(phone_list)
    for member in created_members:
        session.refresh(member)

    return SmsPhoneListImportResponse(
        phone_list=_serialize_phone_list(phone_list, created_members),
        imported_count=len(created_members),
        rejected_rows=rejected_rows,
    )


def _serialize_phone_list_roster_sync(
    session: Session,
    tournament_id: int,
    phone_list_id: int,
    *,
    applied: bool,
) -> SmsPhoneListRosterSyncResponse:
    from app.services.player_roster_sync import preview_text_list_roster_sync

    try:
        preview = preview_text_list_roster_sync(session, tournament_id, phone_list_id)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc
    phone_list = _get_phone_list_or_404(session, tournament_id, phone_list_id)
    members = _get_phone_list_members(session, phone_list_id)
    return SmsPhoneListRosterSyncResponse(
        phone_list_id=preview["phone_list_id"],
        phone_list_name=preview["phone_list_name"],
        add=[SmsPhoneListRosterSyncContact(**row) for row in preview["add"]],
        remove=[SmsPhoneListRosterSyncContact(**row) for row in preview["remove"]],
        unchanged_count=preview["unchanged_count"],
        applied=applied,
        phone_list=_serialize_phone_list(phone_list, members) if applied else None,
    )


@router.get("/phone-lists/{phone_list_id}/roster-sync", response_model=SmsPhoneListRosterSyncResponse)
def preview_sms_phone_list_roster_sync(
    tournament_id: int,
    phone_list_id: int,
    session: Session = Depends(get_session),
):
    """Preview ADD/REMOVE for a Text List without changing members or sending SMS."""
    _get_tournament_or_404(session, tournament_id)
    _get_phone_list_or_404(session, tournament_id, phone_list_id)
    return _serialize_phone_list_roster_sync(session, tournament_id, phone_list_id, applied=False)


@router.post("/phone-lists/{phone_list_id}/roster-sync", response_model=SmsPhoneListRosterSyncResponse)
def apply_sms_phone_list_roster_sync(
    tournament_id: int,
    phone_list_id: int,
    session: Session = Depends(get_session),
):
    """Apply ADD/REMOVE from current Team roster without deleting unrelated manual numbers."""
    _get_tournament_or_404(session, tournament_id)
    _get_phone_list_or_404(session, tournament_id, phone_list_id)
    from app.services.player_roster_sync import apply_text_list_roster_sync

    preview = apply_text_list_roster_sync(session, tournament_id, phone_list_id)
    phone_list = _get_phone_list_or_404(session, tournament_id, phone_list_id)
    members = _get_phone_list_members(session, phone_list_id)
    return SmsPhoneListRosterSyncResponse(
        phone_list_id=preview["phone_list_id"],
        phone_list_name=preview["phone_list_name"],
        add=[SmsPhoneListRosterSyncContact(**row) for row in preview["add"]],
        remove=[SmsPhoneListRosterSyncContact(**row) for row in preview["remove"]],
        unchanged_count=preview["unchanged_count"],
        applied=True,
        phone_list=_serialize_phone_list(phone_list, members),
    )


@router.post("/players/wipe", response_model=SmsPlayerWipeResponse)
def wipe_sms_players(
    tournament_id: int,
    session: Session = Depends(get_session),
):
    """Delete all player and team records for a tournament."""
    _get_tournament_or_404(session, tournament_id)

    events = session.exec(select(Event).where(Event.tournament_id == tournament_id)).all()
    event_ids = [event.id for event in events if event.id is not None]

    teams = (
        session.exec(
            select(Team).where(Team.event_id.in_(event_ids))  # type: ignore[arg-type]
        ).all()
        if event_ids
        else []
    )
    team_ids = [team.id for team in teams if team.id is not None]
    team_ids_set = set(team_ids)
    team_by_id = {team.id: team for team in teams if team.id is not None}

    players = session.exec(select(Player).where(Player.tournament_id == tournament_id)).all()

    team_links = (
        session.exec(
            select(TeamPlayer).where(TeamPlayer.team_id.in_(team_ids))  # type: ignore[arg-type]
        ).all()
        if team_ids
        else []
    )
    team_checkins = session.exec(select(MatchCheckIn).where(MatchCheckIn.tournament_id == tournament_id)).all()
    player_checkins = session.exec(
        select(MatchPlayerCheckIn).where(MatchPlayerCheckIn.tournament_id == tournament_id)
    ).all()
    lookup_rows = session.exec(
        select(TemporaryPlayerLookup).where(TemporaryPlayerLookup.tournament_id == tournament_id)
    ).all()
    consent_events = session.exec(select(SmsConsentEvent).where(SmsConsentEvent.tournament_id == tournament_id)).all()
    avoid_edges = (
        session.exec(
            select(TeamAvoidEdge).where(
                TeamAvoidEdge.event_id.in_(event_ids),  # type: ignore[arg-type]
                or_(
                    TeamAvoidEdge.team_id_a.in_(team_ids),  # type: ignore[arg-type]
                    TeamAvoidEdge.team_id_b.in_(team_ids),  # type: ignore[arg-type]
                ),
            )
        ).all()
        if team_ids and event_ids
        else []
    )
    sms_logs = (
        session.exec(
            select(SmsLog).where(
                SmsLog.tournament_id == tournament_id,
                SmsLog.team_id.in_(team_ids),  # type: ignore[arg-type]
            )
        ).all()
        if team_ids
        else []
    )
    matches = session.exec(select(Match).where(Match.tournament_id == tournament_id)).all()

    matches_cleared = 0
    for match in matches:
        touched = False
        next_placeholder_a = _reset_match_placeholder(match, "A", team_by_id, team_ids_set)
        if match.placeholder_side_a != next_placeholder_a:
            match.placeholder_side_a = next_placeholder_a
            touched = True
        if match.team_a_id in team_ids_set:
            match.team_a_id = None
            touched = True
        next_placeholder_b = _reset_match_placeholder(match, "B", team_by_id, team_ids_set)
        if match.placeholder_side_b != next_placeholder_b:
            match.placeholder_side_b = next_placeholder_b
            touched = True
        if match.team_b_id in team_ids_set:
            match.team_b_id = None
            touched = True
        if match.winner_team_id in team_ids_set:
            match.winner_team_id = None
            touched = True
        if touched:
            matches_cleared += 1

    for row in sms_logs:
        row.team_id = None

    for row in team_checkins:
        session.delete(row)
    for row in player_checkins:
        session.delete(row)
    for row in lookup_rows:
        session.delete(row)
    for row in consent_events:
        session.delete(row)
    for row in avoid_edges:
        session.delete(row)
    for row in team_links:
        session.delete(row)
    for player in players:
        session.delete(player)
    for team in teams:
        session.delete(team)

    session.commit()

    return SmsPlayerWipeResponse(
        tournament_id=tournament_id,
        players_deleted=len(players),
        teams_deleted=len(teams),
        links_deleted=len(team_links),
        team_checkins_deleted=len(team_checkins),
        player_checkins_deleted=len(player_checkins),
        lookup_rows_deleted=len(lookup_rows),
        consent_events_deleted=len(consent_events),
        avoid_edges_deleted=len(avoid_edges),
        sms_logs_unlinked=len(sms_logs),
        matches_cleared=matches_cleared,
    )


@router.post("/sync-player-contacts", response_model=SmsPlayerSyncResponse)
def sync_player_contacts(
    tournament_id: int,
    session: Session = Depends(get_session),
):
    """
    Manual safety rebuild of Player + TeamPlayer links from current Team slots.

    Does not send SMS, delete historical Player rows, or modify Text Lists.
    """
    from app.services.player_roster_sync import (
        build_player_sync_staff_message,
        player_sync_has_changes,
        sync_player_links_for_tournament,
    )

    _get_tournament_or_404(session, tournament_id)
    stats = sync_player_links_for_tournament(session, tournament_id)
    if player_sync_has_changes(stats):
        session.commit()
    return SmsPlayerSyncResponse(
        tournament_id=tournament_id,
        players_created=int(stats["players_created"]),
        players_updated=int(stats["players_updated"]),
        links_created=int(stats["links_created"]),
        links_updated=int(stats["links_updated"]),
        links_removed=int(stats["links_removed"]),
        slots_checked=int(stats.get("slots_checked", 0) or 0),
        already_correct=int(stats.get("already_correct", 0) or 0),
        staff_message=build_player_sync_staff_message(stats),
    )


@router.get("/matches", response_model=List[SmsMatchLookupItem])
def get_sms_matches(
    tournament_id: int,
    phase: str = Query(default="upcoming"),
    session: Session = Depends(get_session),
):
    """
    List tournament matches for SMS targeting lookup.

    phase:
    - upcoming: matches not completed
    - completed: finalized/completed matches
    """
    tournament = _get_tournament_or_404(session, tournament_id)
    phase_norm = (phase or "upcoming").strip().lower()
    if phase_norm not in {"upcoming", "completed"}:
        raise HTTPException(400, "phase must be 'upcoming' or 'completed'")

    version = _resolve_match_lookup_version(session, tournament)
    if not version:
        return []

    matches = session.exec(
        select(Match).where(
            Match.tournament_id == tournament_id,
            Match.schedule_version_id == version.id,
        )
    ).all()
    if not matches:
        return []

    match_ids = [m.id for m in matches if m.id is not None]
    assignments = []
    if match_ids:
        assignments = session.exec(
            select(MatchAssignment).where(MatchAssignment.match_id.in_(match_ids))  # type: ignore
        ).all()
    assignment_by_match_id = {a.match_id: a for a in assignments}

    slot_ids = [a.slot_id for a in assignments if a.slot_id is not None]
    slots = []
    if slot_ids:
        slots = session.exec(
            select(ScheduleSlot).where(ScheduleSlot.id.in_(slot_ids))  # type: ignore
        ).all()
    slot_by_id = {s.id: s for s in slots if s.id is not None}

    team_ids = {team_id for m in matches for team_id in (m.team_a_id, m.team_b_id) if team_id is not None}
    teams = []
    if team_ids:
        teams = session.exec(
            select(Team).where(Team.id.in_(team_ids))  # type: ignore
        ).all()
    team_by_id = {t.id: t for t in teams if t.id is not None}

    event_ids = {m.event_id for m in matches if m.event_id is not None}
    events = []
    if event_ids:
        events = session.exec(
            select(Event).where(Event.id.in_(event_ids))  # type: ignore
        ).all()
    event_name_by_id = {e.id: e.name for e in events if e.id is not None}

    rows: List[tuple[SmsMatchLookupItem, tuple]] = []
    for m in matches:
        # Match scope is intended for messaging all 4 players.
        # Require both teams assigned for lookup results.
        if not (m.team_a_id and m.team_b_id):
            continue

        is_completed = _match_is_completed(m)
        if phase_norm == "completed" and not is_completed:
            continue
        if phase_norm == "upcoming" and is_completed:
            continue

        team_a_name = _team_name_for_lookup(team_by_id.get(m.team_a_id), m.placeholder_side_a)
        team_b_name = _team_name_for_lookup(team_by_id.get(m.team_b_id), m.placeholder_side_b)
        event_name = event_name_by_id.get(m.event_id, "")

        assignment = assignment_by_match_id.get(m.id)
        slot = slot_by_id.get(assignment.slot_id) if assignment else None
        day_date = slot.day_date.isoformat() if slot else None
        start_time = slot.start_time.strftime("%H:%M") if slot else None

        when_bits = []
        if day_date:
            when_bits.append(day_date)
        if start_time:
            when_bits.append(start_time)
        when_text = f"{' '.join(when_bits)} | " if when_bits else ""
        display_label = (f"{when_text}{event_name} | {m.match_code} | {team_a_name} vs {team_b_name}").strip(" |")

        item = SmsMatchLookupItem(
            match_id=m.id,  # type: ignore[arg-type]
            match_code=m.match_code,
            event_name=event_name,
            team_a_name=team_a_name,
            team_b_name=team_b_name,
            runtime_status=(m.runtime_status or "SCHEDULED"),
            phase="completed" if is_completed else "upcoming",
            day_date=day_date,
            start_time=start_time,
            display_label=display_label,
        )

        if phase_norm == "upcoming":
            sort_key = (
                0 if (m.runtime_status or "").upper() == "IN_PROGRESS" else 1,
                day_date or "9999-12-31",
                start_time or "23:59",
                event_name.lower(),
                m.match_code,
                m.id or 0,
            )
            rows.append((item, sort_key))
        else:
            sort_key = (
                m.completed_at.isoformat() if m.completed_at else "",
                m.id or 0,
            )
            rows.append((item, sort_key))

    if phase_norm == "upcoming":
        rows.sort(key=lambda pair: pair[1])
    else:
        rows.sort(key=lambda pair: pair[1], reverse=True)

    return [item for item, _key in rows]


@router.get("/event/{event_id}/divisions", response_model=List[SmsDivisionLookupItem])
def get_sms_event_divisions(
    tournament_id: int,
    event_id: int,
    session: Session = Depends(get_session),
):
    """List available division choices (I-IV) for an event from active version matches."""
    event = session.get(Event, event_id)
    if not event or event.tournament_id != tournament_id:
        raise HTTPException(404, f"Event {event_id} not found in tournament")

    tournament = _get_tournament_or_404(session, tournament_id)
    version = _resolve_match_lookup_version(session, tournament)
    if not version:
        return []

    matches = session.exec(
        select(Match).where(
            Match.tournament_id == tournament_id,
            Match.schedule_version_id == version.id,
            Match.event_id == event_id,
        )
    ).all()

    counts: dict[str, dict[str, int | set[int]]] = {}
    for m in matches:
        label = _match_division_label(m.match_code, m.match_type)
        if not label:
            continue
        row = counts.setdefault(label, {"match_count": 0, "team_ids": set()})
        row["match_count"] = int(row["match_count"]) + 1
        team_ids = row["team_ids"]
        if m.team_a_id:
            team_ids.add(m.team_a_id)
        if m.team_b_id:
            team_ids.add(m.team_b_id)

    order = ["Division I", "Division II", "Division III", "Division IV"]
    result: List[SmsDivisionLookupItem] = []
    for label in order:
        row = counts.get(label)
        if not row:
            continue
        team_ids = row["team_ids"]
        result.append(
            SmsDivisionLookupItem(
                division_label=label,
                match_count=int(row["match_count"]),
                team_count=len(team_ids),
            )
        )
    return result


# ---------------------------------------------------------------------------
# Twilio webhook endpoints (inbound + delivery status)
# ---------------------------------------------------------------------------


@router.post("/webhook/inbound", response_model=SmsWebhookResponse)
async def handle_inbound_webhook(
    tournament_id: int,
    request: Request,
    session: Session = Depends(get_session),
):
    """
    Handle inbound SMS (STOP/START/HELP) and persist consent transitions.
    """
    _get_tournament_or_404(session, tournament_id)
    form_data = await _parse_twilio_form(request)
    _validate_twilio_signature(request, form_data)

    from_raw = form_data.get("From", "").strip()
    if not from_raw:
        raise HTTPException(400, "Missing From phone number")

    try:
        from_phone = format_e164(from_raw)
    except ValueError as exc:
        raise HTTPException(400, f"Invalid From phone number: {exc}")

    body = (form_data.get("Body") or "").strip()
    first_word = body.split()[0].upper() if body else ""
    message_sid = form_data.get("MessageSid")
    dedupe_key = f"inbound:{message_sid}" if message_sid else None

    if dedupe_key:
        existing = session.exec(
            select(SmsConsentEvent).where(
                SmsConsentEvent.tournament_id == tournament_id,
                SmsConsentEvent.dedupe_key == dedupe_key,
            )
        ).first()
        if existing:
            return SmsWebhookResponse(
                ok=True,
                deduped=True,
                event_type=existing.event_type,
                phone_number=from_phone,
                player_id=existing.player_id,
            )

    if first_word in _STOP_KEYWORDS:
        event_type = "opted_out"
        new_status = "opted_out"
    elif first_word in _START_KEYWORDS:
        event_type = "opted_in"
        new_status = "opted_in"
    elif first_word in _HELP_KEYWORDS:
        event_type = "help"
        new_status = None
    else:
        event_type = "other"
        new_status = None

    player = session.exec(
        select(Player).where(
            Player.tournament_id == tournament_id,
            Player.phone_e164 == from_phone,
        )
    ).first()

    if not player and new_status is not None:
        player = Player(
            tournament_id=tournament_id,
            full_name=f"Unknown ({from_phone})",
            phone_e164=from_phone,
            sms_consent_status="unknown",
        )
        session.add(player)
        session.flush()

    if player and new_status is not None:
        now_utc = datetime.now(timezone.utc)
        player.sms_consent_status = new_status
        player.sms_consent_source = "twilio_webhook"
        player.sms_consent_updated_at = now_utc
        player.updated_at = now_utc
        if new_status == "opted_in":
            player.sms_consented_at = now_utc
            player.sms_opted_out_at = None
        elif new_status == "opted_out":
            player.sms_opted_out_at = now_utc
        session.add(player)

    consent_event = SmsConsentEvent(
        tournament_id=tournament_id,
        player_id=player.id if player else None,
        phone_number=from_phone,
        event_type=event_type,
        source="twilio_webhook",
        message_text=body or None,
        provider_message_sid=message_sid,
        dedupe_key=dedupe_key,
        occurred_at=datetime.now(timezone.utc),
    )
    session.add(consent_event)
    session.commit()

    return SmsWebhookResponse(
        ok=True,
        deduped=False,
        event_type=event_type,
        phone_number=from_phone,
        player_id=player.id if player else None,
    )


@router.post(
    "/webhook/status-callback",
    response_model=SmsStatusCallbackResponse,
)
async def handle_status_callback(
    tournament_id: int,
    request: Request,
    session: Session = Depends(get_session),
):
    """Handle Twilio delivery status callbacks and update sms_log status."""
    _get_tournament_or_404(session, tournament_id)
    form_data = await _parse_twilio_form(request)
    _validate_twilio_signature(request, form_data)

    message_sid = (form_data.get("MessageSid") or "").strip()
    message_status = (form_data.get("MessageStatus") or "").strip()
    if not message_sid or not message_status:
        raise HTTPException(400, "Missing MessageSid or MessageStatus")

    log_entry = session.exec(
        select(SmsLog)
        .where(
            SmsLog.tournament_id == tournament_id,
            SmsLog.twilio_sid == message_sid,
        )
        .order_by(SmsLog.id.desc())
    ).first()

    if not log_entry:
        return SmsStatusCallbackResponse(ok=True, updated=False)

    log_entry.status = message_status
    err_code = (form_data.get("ErrorCode") or "").strip()
    err_message = (form_data.get("ErrorMessage") or "").strip()
    if err_code or err_message:
        if err_code and err_message:
            log_entry.error_message = f"Twilio {err_code}: {err_message}"
        elif err_code:
            log_entry.error_message = f"Twilio {err_code}"
        else:
            log_entry.error_message = err_message
    session.add(log_entry)
    session.commit()

    return SmsStatusCallbackResponse(ok=True, updated=True)


# ---------------------------------------------------------------------------
# Send endpoints
# ---------------------------------------------------------------------------


@router.post("/blast", response_model=SmsSendResponse)
def send_tournament_blast(
    tournament_id: int,
    body: SmsSendRequest,
    request: Request,
    session: Session = Depends(get_session),
):
    """Text all teams in the tournament."""
    _get_tournament_or_404(session, tournament_id)
    teams = _get_all_teams_for_tournament(session, tournament_id)
    if not teams:
        raise HTTPException(400, "No teams found in this tournament")

    return _send_to_teams(
        session=session,
        tournament_id=tournament_id,
        teams=teams,
        message=body.message,
        message_type="tournament_blast",
        trigger="manual",
        dedupe_key=body.dedupe_key,
        status_callback_base_url=str(request.base_url),
    )


@router.post("/event/{event_id}", response_model=SmsSendResponse)
def send_event_text(
    tournament_id: int,
    event_id: int,
    body: SmsSendRequest,
    request: Request,
    session: Session = Depends(get_session),
):
    """Text all teams in a specific event."""
    _get_tournament_or_404(session, tournament_id)
    teams = _get_teams_for_event(session, tournament_id, event_id)
    if not teams:
        raise HTTPException(400, "No teams found in this event")

    return _send_to_teams(
        session=session,
        tournament_id=tournament_id,
        teams=teams,
        message=body.message,
        message_type="event_blast",
        trigger="manual",
        dedupe_key=body.dedupe_key,
        status_callback_base_url=str(request.base_url),
    )


@router.post("/event/{event_id}/division/{division}", response_model=SmsSendResponse)
def send_event_division_text(
    tournament_id: int,
    event_id: int,
    division: str,
    body: SmsSendRequest,
    request: Request,
    session: Session = Depends(get_session),
):
    """Text teams in a specific event + division (Division I/II/III/IV)."""
    _get_tournament_or_404(session, tournament_id)
    teams = _get_teams_for_event_division(
        session=session,
        tournament_id=tournament_id,
        event_id=event_id,
        division_label=division,
    )
    if not teams:
        raise HTTPException(
            400,
            f"No teams found in event {event_id} for division '{division}'",
        )

    return _send_to_teams(
        session=session,
        tournament_id=tournament_id,
        teams=teams,
        message=body.message,
        message_type="event_division_blast",
        trigger="manual",
        dedupe_key=body.dedupe_key,
        status_callback_base_url=str(request.base_url),
    )


@router.post("/division/{division}", response_model=SmsSendResponse)
def send_division_text(
    tournament_id: int,
    division: str,
    body: SmsSendRequest,
    request: Request,
    session: Session = Depends(get_session),
):
    """
    Text all teams in a division.

    Division can be either:
    - Category-level: mixed | womens
    - Event-style label: e.g., "Mixed A Div I", "Women's Open"
    """
    _get_tournament_or_404(session, tournament_id)
    teams = _get_teams_for_division(session, tournament_id, division)
    if not teams:
        raise HTTPException(400, f"No teams found in division '{division}'")

    return _send_to_teams(
        session=session,
        tournament_id=tournament_id,
        teams=teams,
        message=body.message,
        message_type="division_blast",
        trigger="manual",
        dedupe_key=body.dedupe_key,
        status_callback_base_url=str(request.base_url),
    )


@router.post("/player/{player_id}", response_model=SmsSendResponse)
def send_player_text(
    tournament_id: int,
    player_id: int,
    body: SmsSendRequest,
    request: Request,
    session: Session = Depends(get_session),
):
    """Text a specific player by Player ID."""
    _get_tournament_or_404(session, tournament_id)
    player = session.get(Player, player_id)
    if not player or player.tournament_id != tournament_id:
        raise HTTPException(404, f"Player {player_id} not found in tournament")
    session.info["sms_contact_review"] = []
    status, phone, reason, team, slot = _review_direct_player(session, tournament_id, player, body.team_id)
    if status not in {"verified", "present"} or not phone:
        if reason:
            session.info["sms_contact_review"].append(
                {
                    "team_id": team.id if team is not None else None,
                    "team_name": team.name if team is not None else None,
                    "player_name": player.full_name,
                    "status": status,
                    "reason": reason,
                    "slot": slot,
                }
            )
        return SmsSendResponse(
            total=0,
            sent=0,
            failed=0,
            skipped_no_phone=0 if reason else 1,
            skipped_consent=0,
            skipped_dedupe=0,
            skipped_test_mode=0,
            skipped_unverified=1 if reason else 0,
            message_type="player_direct",
            results=[
                SmsSendResult(
                    phone="",
                    team_id=team.id if team is not None else None,
                    team_name=team.name if team is not None else None,
                    player_id=player.id,
                    player_name=player.full_name,
                    status="needs_review",
                    error=reason or "Player has no confirmed cellphone",
                )
            ],
            needs_review=list(session.info.get("sms_contact_review") or []),
        )

    targets = [
        {
            "phone": phone,
            "team_id": team.id if team is not None else None,
            "team_name": team.name if team is not None else None,
            "player_id": player.id,
            "player_name": player.display_name or player.full_name,
        }
    ]
    staff = getattr(request.state, "current_user", None)
    return _send_to_phone_targets(
        session=session,
        tournament_id=tournament_id,
        targets=targets,
        message=body.message,
        message_type="player_direct",
        trigger="manual",
        dedupe_key=body.dedupe_key,
        skipped_no_phone=0,
        status_callback_base_url=str(request.base_url),
        sent_by_user_id=staff.id if staff is not None else None,
    )


@router.post("/contacts/confirm", response_model=SmsContactConfirmResponse)
def confirm_sms_contact(
    tournament_id: int,
    body: SmsContactConfirmRequest,
    session: Session = Depends(get_session),
):
    """Save a staff-confirmed phone on the named player and the same team slot."""
    _get_tournament_or_404(session, tournament_id)
    if body.slot not in (1, 2):
        raise HTTPException(400, "Choose player 1 or player 2.")
    team = session.get(Team, body.team_id)
    if team is None:
        raise HTTPException(404, "Team not found")
    event = session.get(Event, team.event_id)
    if event is None or event.tournament_id != tournament_id:
        raise HTTPException(404, "Team not found in this tournament")
    from app.services.player_roster_sync import confirm_slot_contact

    try:
        player = confirm_slot_contact(session, tournament_id, team, body.slot, body.phone)
        session.commit()
        session.refresh(player)
    except ValueError as exc:
        session.rollback()
        raise HTTPException(400, str(exc)) from exc
    return SmsContactConfirmResponse(
        player_id=player.id or 0,
        player_name=player.full_name,
        status="verified",
    )


@router.post("/team/{team_id}", response_model=SmsSendResponse)
def send_team_text(
    tournament_id: int,
    team_id: int,
    body: SmsSendRequest,
    request: Request,
    session: Session = Depends(get_session),
):
    """Text a specific team."""
    _get_tournament_or_404(session, tournament_id)
    team = session.get(Team, team_id)
    if not team:
        raise HTTPException(404, f"Team {team_id} not found")

    player_contacts_only = _player_contacts_only_enabled(session, tournament_id)
    team_targets = _team_sms_targets(
        session=session,
        tournament_id=tournament_id,
        team=team,
        player_contacts_only=player_contacts_only,
    )
    review = list(session.info.get("sms_contact_review") or [])
    if not team_targets and (player_contacts_only or not review):
        detail = (
            f"Team '{team.name}' has no player-linked contacts on file"
            if player_contacts_only
            else f"Team '{team.name}' has no phone numbers on file"
        )
        raise HTTPException(
            400,
            detail,
        )

    return _send_to_teams(
        session=session,
        tournament_id=tournament_id,
        teams=[team],
        message=body.message,
        message_type="team_direct",
        trigger="manual",
        dedupe_key=body.dedupe_key,
        status_callback_base_url=str(request.base_url),
    )


@router.post("/match/{match_id}", response_model=SmsSendResponse)
def send_match_text(
    tournament_id: int,
    match_id: int,
    body: SmsSendRequest,
    request: Request,
    session: Session = Depends(get_session),
):
    """Text both teams in a specific match."""
    _get_tournament_or_404(session, tournament_id)
    _match, teams = _get_match_teams_for_tournament(
        session=session,
        tournament_id=tournament_id,
        match_id=match_id,
    )

    return _send_to_teams(
        session=session,
        tournament_id=tournament_id,
        teams=teams,
        message=body.message,
        message_type="match_specific",
        trigger="manual",
        dedupe_key=body.dedupe_key,
        status_callback_base_url=str(request.base_url),
    )


@router.post("/timeslot", response_model=SmsSendResponse)
def send_timeslot_text(
    tournament_id: int,
    body: SmsTimeslotRequest,
    request: Request,
    session: Session = Depends(get_session),
):
    """Text all teams playing in a specific time slot."""
    _get_tournament_or_404(session, tournament_id)

    # Find slots matching day + time
    slots = session.exec(
        select(ScheduleSlot).where(
            ScheduleSlot.schedule_version_id == body.schedule_version_id,
            ScheduleSlot.day_date == body.day_date,
        )
    ).all()

    # Filter by start_time (handle both "10:00" and "10:00:00")
    target_time = body.start_time
    matching_slots = [s for s in slots if str(s.start_time).startswith(target_time)]

    if not matching_slots:
        raise HTTPException(
            404,
            f"No slots found for {body.day_date} at {body.start_time}",
        )

    slot_ids = [s.id for s in matching_slots]

    # Find assignments for those slots
    assignments = session.exec(
        select(MatchAssignment).where(
            MatchAssignment.slot_id.in_(slot_ids)  # type: ignore
        )
    ).all()

    if not assignments:
        raise HTTPException(
            400,
            f"No matches assigned to slots at {body.day_date} {body.start_time}",
        )

    # Collect unique teams from those matches
    match_ids = [a.match_id for a in assignments]
    matches = session.exec(
        select(Match).where(Match.id.in_(match_ids))  # type: ignore
    ).all()

    team_ids = set()
    for m in matches:
        if m.team_a_id:
            team_ids.add(m.team_a_id)
        if m.team_b_id:
            team_ids.add(m.team_b_id)

    if not team_ids:
        raise HTTPException(400, "No teams assigned to matches in this time slot")

    teams = session.exec(
        select(Team).where(Team.id.in_(team_ids))  # type: ignore
    ).all()

    return _send_to_teams(
        session=session,
        tournament_id=tournament_id,
        teams=list(teams),
        message=body.message,
        message_type="time_slot_blast",
        trigger="manual",
        dedupe_key=body.dedupe_key,
        status_callback_base_url=str(request.base_url),
    )


@router.post("/phone-lists/{phone_list_id}", response_model=SmsSendResponse)
def send_phone_list_text(
    tournament_id: int,
    phone_list_id: int,
    body: SmsSendRequest,
    request: Request,
    session: Session = Depends(get_session),
):
    _get_tournament_or_404(session, tournament_id)
    phone_list = _get_phone_list_or_404(session, tournament_id, phone_list_id)
    members = _get_phone_list_members(session, phone_list_id)
    if not members:
        raise HTTPException(400, f"Phone list '{phone_list.name}' has no recipients")

    targets = [
        {
            "phone": member.phone_number,
            "team_id": None,
            "team_name": None,
            "player_id": None,
            "player_name": member.raw_name or phone_list.name,
        }
        for member in members
    ]
    return _send_to_phone_targets(
        session=session,
        tournament_id=tournament_id,
        targets=targets,
        message=body.message,
        message_type="phone_list_blast",
        trigger="manual",
        dedupe_key=body.dedupe_key,
        skipped_no_phone=0,
        status_callback_base_url=str(request.base_url),
    )


# ---------------------------------------------------------------------------
# Preview endpoint (dry-run)
# ---------------------------------------------------------------------------


@router.post("/preview/blast", response_model=SmsPreviewResponse)
def preview_blast(
    tournament_id: int,
    body: SmsSendRequest,
    session: Session = Depends(get_session),
):
    """Preview who would receive a tournament blast (no texts sent)."""
    _get_tournament_or_404(session, tournament_id)
    teams = _get_all_teams_for_tournament(session, tournament_id)
    return _preview_for_teams(
        session=session,
        tournament_id=tournament_id,
        teams=teams,
        message=body.message,
    )


@router.post("/preview/event/{event_id}", response_model=SmsPreviewResponse)
def preview_event(
    tournament_id: int,
    event_id: int,
    body: SmsSendRequest,
    session: Session = Depends(get_session),
):
    """Preview recipients for an event-wide send."""
    _get_tournament_or_404(session, tournament_id)
    teams = _get_teams_for_event(session, tournament_id, event_id)
    return _preview_for_teams(
        session=session,
        tournament_id=tournament_id,
        teams=teams,
        message=body.message,
    )


@router.post("/preview/phone-lists/{phone_list_id}", response_model=SmsPreviewResponse)
def preview_phone_list(
    tournament_id: int,
    phone_list_id: int,
    body: SmsSendRequest,
    session: Session = Depends(get_session),
):
    _get_tournament_or_404(session, tournament_id)
    phone_list = _get_phone_list_or_404(session, tournament_id, phone_list_id)
    members = _get_phone_list_members(session, phone_list_id)
    if not members:
        raise HTTPException(400, f"Phone list '{phone_list.name}' has no recipients")

    targets = [
        {
            "phone": member.phone_number,
            "player_name": member.raw_name or phone_list.name,
        }
        for member in members
    ]
    return _preview_phone_targets(targets, body.message)


@router.post("/preview/division/{division}", response_model=SmsPreviewResponse)
def preview_division(
    tournament_id: int,
    division: str,
    body: SmsSendRequest,
    session: Session = Depends(get_session),
):
    """Preview recipients for category- or event-labeled division send."""
    _get_tournament_or_404(session, tournament_id)
    teams = _get_teams_for_division(session, tournament_id, division)
    return _preview_for_teams(
        session=session,
        tournament_id=tournament_id,
        teams=teams,
        message=body.message,
    )


@router.post(
    "/preview/event/{event_id}/division/{division}",
    response_model=SmsPreviewResponse,
)
def preview_event_division(
    tournament_id: int,
    event_id: int,
    division: str,
    body: SmsSendRequest,
    session: Session = Depends(get_session),
):
    """Preview recipients for event + division (Division I/II/III/IV)."""
    _get_tournament_or_404(session, tournament_id)
    teams = _get_teams_for_event_division(
        session=session,
        tournament_id=tournament_id,
        event_id=event_id,
        division_label=division,
    )
    return _preview_for_teams(
        session=session,
        tournament_id=tournament_id,
        teams=teams,
        message=body.message,
    )


def _review_direct_player(
    session: Session,
    tournament_id: int,
    player: Player,
    team_id: Optional[int],
) -> tuple[str, Optional[str], str, Optional[Team], Optional[int]]:
    """Classify one player the same way a team text does. Returns status, phone, reason, team, slot."""
    from app.services.player_roster_sync import classify_text_recipient, identity_slot_name, slot_for_player_on_team

    events = session.exec(select(Event).where(Event.tournament_id == tournament_id)).all()
    event_ids = [event.id for event in events if event.id is not None]
    teams = (
        session.exec(select(Team).where(Team.event_id.in_(event_ids))).all()  # type: ignore[attr-defined]
        if event_ids
        else []
    )
    team_map = {team.id: team for team in teams if team.id is not None}
    links = session.exec(select(TeamPlayer).where(TeamPlayer.player_id == player.id)).all() if player.id else []
    ordered = sorted(
        links,
        key=lambda link: (0 if team_id is not None and link.team_id == team_id else 1, link.lineup_slot or 9, link.id or 0),
    )
    rwos_all = _rwos_slot_contacts(session, tournament_id)
    from app.services.person_names import roster_names_match
    from app.services.player_roster_sync import normalize_player_phone

    own_phone = normalize_player_phone(player.phone_e164)
    if not ordered and own_phone and roster_names_match(player.full_name or "", player.full_name or ""):
        return ("verified", own_phone, "", None, None)
    last: tuple[str, Optional[str], str, Optional[Team], Optional[int]] = (
        "unverified",
        None,
        "This player is not linked to a confirmed team slot.",
        None,
        None,
    )
    for link in ordered:
        team = team_map.get(link.team_id)
        if team is None:
            continue
        if team_id is not None and link.team_id != team_id:
            continue
        slot = int(link.lineup_slot or 0)
        if slot not in (1, 2):
            slot = slot_for_player_on_team(team, player, None)
        if slot not in (1, 2):
            continue
        identity_name = identity_slot_name(team, slot)
        rwos = rwos_all.get(getattr(team, "source_team_key", None) or "")
        rwos_name = rwos[0] if rwos and slot == 1 else rwos[3] if rwos else None
        rwos_phone = rwos[1] if rwos and slot == 1 else rwos[4] if rwos else None
        rwos_rw_id = rwos[2] if rwos and slot == 1 else rwos[5] if rwos else None
        slot_rw_id = team.player1_rw_id if slot == 1 else team.player2_rw_id
        status, phone, reason = classify_text_recipient(
            identity_name=identity_name,
            slot_phone=_team_slot_phone(team, slot),
            player=player,
            rwos_name=rwos_name,
            rwos_phone=rwos_phone,
            slot_rw_id=slot_rw_id,
            rwos_rw_id=rwos_rw_id,
        )
        last = (status, phone, reason, team, slot)
        if status in {"verified", "present"} and phone:
            return last
    return last


@router.post("/preview/player/{player_id}", response_model=SmsPreviewResponse)
def preview_player(
    tournament_id: int,
    player_id: int,
    body: SmsSendRequest,
    session: Session = Depends(get_session),
):
    """Preview recipient for a player-specific send."""
    _get_tournament_or_404(session, tournament_id)
    player = session.get(Player, player_id)
    if not player or player.tournament_id != tournament_id:
        raise HTTPException(404, f"Player {player_id} not found in tournament")

    session.info["sms_contact_review"] = []
    status, phone, reason, team, slot = _review_direct_player(session, tournament_id, player, body.team_id)
    recipients = []
    if status in {"verified", "present"} and phone:
        recipients.append(
            SmsPreviewRecipient(
                team_id=team.id if team is not None else None,
                team_name=team.name if team is not None else None,
                player_id=player.id,
                player_name=player.display_name or player.full_name,
                phones=[phone],
                message=body.message,
            )
        )
    elif reason:
        session.info["sms_contact_review"].append(
            {
                "team_id": team.id if team is not None else None,
                "team_name": team.name if team is not None else None,
                "player_name": player.full_name,
                "status": status,
                "reason": reason,
                "slot": slot,
            }
        )

    return SmsPreviewResponse(
        total_teams=1,
        total_messages=len(recipients),
        teams_without_phone=0 if recipients else 1,
        recipients=recipients,
        needs_review=[SmsReviewItem(**item) for item in session.info.get("sms_contact_review") or []],
    )


@router.post("/preview/match/{match_id}", response_model=SmsPreviewResponse)
def preview_match(
    tournament_id: int,
    match_id: int,
    body: SmsSendRequest,
    session: Session = Depends(get_session),
):
    """Preview recipients for a specific match (both assigned teams)."""
    _get_tournament_or_404(session, tournament_id)
    _match, teams = _get_match_teams_for_tournament(
        session=session,
        tournament_id=tournament_id,
        match_id=match_id,
    )
    return _preview_for_teams(
        session=session,
        tournament_id=tournament_id,
        teams=teams,
        message=body.message,
    )


# ---------------------------------------------------------------------------
# Log endpoint
# ---------------------------------------------------------------------------


@router.get("/log", response_model=List[SmsLogResponse])
def get_sms_log(
    tournament_id: int,
    limit: int = Query(default=100, le=500),
    message_type: Optional[str] = Query(default=None),
    session: Session = Depends(get_session),
):
    """View SMS send history for a tournament."""
    _get_tournament_or_404(session, tournament_id)

    query = select(SmsLog).where(SmsLog.tournament_id == tournament_id)
    if message_type:
        query = query.where(SmsLog.message_type == message_type)
    query = query.order_by(SmsLog.sent_at.desc()).limit(limit)  # type: ignore

    logs = session.exec(query).all()
    return logs


@router.get("/rollout-metrics", response_model=SmsRolloutMetricsResponse)
def get_sms_rollout_metrics(
    tournament_id: int,
    lookback_hours: int = Query(default=168, ge=1, le=24 * 30),
    session: Session = Depends(get_session),
):
    """
    Rollout metrics summary for pilot monitoring and guardrails.

    Includes aggregate send outcomes, grouped message_type metrics, and recent failures.
    """
    _get_tournament_or_404(session, tournament_id)
    window_end = datetime.now(timezone.utc)
    window_start = window_end - timedelta(hours=lookback_hours)

    logs = session.exec(
        select(SmsLog)
        .where(
            SmsLog.tournament_id == tournament_id,
            SmsLog.sent_at >= window_start,
        )
        .order_by(SmsLog.sent_at.desc())
    ).all()

    sent_statuses = {"queued", "sent", "delivered", "dry_run", "sent_redirect"}
    failed_statuses = {"failed", "undelivered"}
    blocked_test_status = "blocked_test_mode"
    blocked_consent_status = "blocked_consent"

    total_logs = len(logs)
    sent = 0
    failed = 0
    blocked_test_mode = 0
    blocked_consent = 0
    distinct_phones: set[str] = set()
    grouped: dict[tuple[str, str], dict[str, int | str]] = {}
    recent_failures: List[SmsRolloutFailureItem] = []

    for row in logs:
        status = (row.status or "").lower()
        key = (row.message_type, row.trigger or "manual")
        bucket = grouped.setdefault(
            key,
            {
                "message_type": row.message_type,
                "trigger": row.trigger or "manual",
                "total": 0,
                "sent": 0,
                "failed": 0,
                "blocked_test_mode": 0,
                "blocked_consent": 0,
            },
        )
        bucket["total"] = int(bucket["total"]) + 1
        if row.phone_number:
            distinct_phones.add(row.phone_number)

        if status in sent_statuses:
            sent += 1
            bucket["sent"] = int(bucket["sent"]) + 1
        elif status in failed_statuses:
            failed += 1
            bucket["failed"] = int(bucket["failed"]) + 1
        elif status == blocked_test_status:
            blocked_test_mode += 1
            bucket["blocked_test_mode"] = int(bucket["blocked_test_mode"]) + 1
        elif status == blocked_consent_status:
            blocked_consent += 1
            bucket["blocked_consent"] = int(bucket["blocked_consent"]) + 1

        if status in failed_statuses and len(recent_failures) < 20:
            recent_failures.append(
                SmsRolloutFailureItem(
                    id=row.id,  # type: ignore[arg-type]
                    sent_at=row.sent_at,
                    phone_number=row.phone_number or "",
                    message_type=row.message_type or "unknown",
                    trigger=row.trigger or "manual",
                    status=row.status or "failed",
                    error_message=row.error_message,
                )
            )

    by_message_type = []
    for bucket in sorted(
        grouped.values(),
        key=lambda b: (str(b["message_type"]), str(b["trigger"])),
    ):
        total = int(bucket["total"])
        b_sent = int(bucket["sent"])
        b_failed = int(bucket["failed"])
        b_test = int(bucket["blocked_test_mode"])
        b_consent = int(bucket["blocked_consent"])
        by_message_type.append(
            SmsRolloutMetricBucket(
                message_type=str(bucket["message_type"]),
                trigger=str(bucket["trigger"]),
                total=total,
                sent=b_sent,
                failed=b_failed,
                blocked_test_mode=b_test,
                blocked_consent=b_consent,
                queued_or_other=max(0, total - b_sent - b_failed - b_test - b_consent),
            )
        )

    opt_out_events = session.exec(
        select(SmsConsentEvent.id).where(
            SmsConsentEvent.tournament_id == tournament_id,
            SmsConsentEvent.occurred_at >= window_start,
            SmsConsentEvent.event_type == "opted_out",
        )
    ).all()
    opt_in_events = session.exec(
        select(SmsConsentEvent.id).where(
            SmsConsentEvent.tournament_id == tournament_id,
            SmsConsentEvent.occurred_at >= window_start,
            SmsConsentEvent.event_type == "opted_in",
        )
    ).all()

    return SmsRolloutMetricsResponse(
        tournament_id=tournament_id,
        lookback_hours=lookback_hours,
        window_start=window_start,
        window_end=window_end,
        total_logs=total_logs,
        sent=sent,
        failed=failed,
        blocked_test_mode=blocked_test_mode,
        blocked_consent=blocked_consent,
        queued_or_other=max(0, total_logs - sent - failed - blocked_test_mode - blocked_consent),
        distinct_phones=len(distinct_phones),
        opt_out_events=len(opt_out_events),
        opt_in_events=len(opt_in_events),
        by_message_type=by_message_type,
        recent_failures=recent_failures,
    )


# ---------------------------------------------------------------------------
# Settings endpoints
# ---------------------------------------------------------------------------


@router.get("/settings", response_model=SmsSettingsResponse)
def get_sms_settings(
    tournament_id: int,
    session: Session = Depends(get_session),
):
    """Get SMS auto-text settings for a tournament."""
    _get_tournament_or_404(session, tournament_id)

    settings = session.exec(
        select(TournamentSmsSettings).where(TournamentSmsSettings.tournament_id == tournament_id)
    ).first()

    return _settings_to_response(tournament_id, settings)


@router.patch("/settings", response_model=SmsSettingsResponse)
def update_sms_settings(
    tournament_id: int,
    body: SmsSettingsUpdate,
    session: Session = Depends(get_session),
):
    """Update SMS auto-text settings for a tournament."""
    _get_tournament_or_404(session, tournament_id)

    settings = session.exec(
        select(TournamentSmsSettings).where(TournamentSmsSettings.tournament_id == tournament_id)
    ).first()
    was_player_contacts_only = bool(settings and getattr(settings, "player_contacts_only", False))

    if not settings:
        # Create with defaults, then apply updates
        settings = TournamentSmsSettings(tournament_id=tournament_id)

    # Apply only provided fields
    update_data = body.model_dump(exclude_unset=True)
    if "test_allowlist" in update_data:
        update_data["test_allowlist"] = _normalize_allowlist_text(update_data["test_allowlist"]) or None
    if "redirect_phone" in update_data:
        update_data["redirect_phone"] = _normalize_single_phone(
            update_data["redirect_phone"],
            field_name="redirect_phone",
        )
    if "delivery_mode" in update_data and update_data["delivery_mode"] is not None:
        mode = str(update_data["delivery_mode"]).strip().lower()
        if mode not in SMS_DELIVERY_MODES:
            raise HTTPException(
                400,
                f"Invalid delivery_mode '{update_data['delivery_mode']}'. "
                f"Expected one of: {', '.join(sorted(SMS_DELIVERY_MODES))}",
            )
        update_data["delivery_mode"] = mode

    for key, value in update_data.items():
        setattr(settings, key, value)

    # Mutually exclusive delivery modes:
    # - delivery_mode wins when provided
    # - legacy test_mode alone still maps to allowlist/live when delivery_mode omitted
    if "delivery_mode" in update_data:
        _sync_delivery_mode_flags(settings)
    elif "test_mode" in update_data:
        settings.delivery_mode = (
            SMS_DELIVERY_MODE_ALLOWLIST if bool(update_data["test_mode"]) else SMS_DELIVERY_MODE_LIVE
        )
        _sync_delivery_mode_flags(settings)
    else:
        _sync_delivery_mode_flags(settings)

    if _resolve_delivery_mode(settings) == SMS_DELIVERY_MODE_REDIRECT:
        redirect_phone = str(getattr(settings, "redirect_phone", None) or "").strip()
        if not redirect_phone:
            raise HTTPException(
                400,
                "delivery_mode=redirect requires a valid redirect_phone",
            )
        try:
            settings.redirect_phone = format_e164(redirect_phone)
        except ValueError as exc:
            raise HTTPException(400, f"Invalid redirect_phone: {exc}") from exc

    now_player_contacts_only = bool(getattr(settings, "player_contacts_only", False))
    if not was_player_contacts_only and now_player_contacts_only:
        _sync_players_and_team_links_from_team_slots(
            session=session,
            tournament_id=tournament_id,
        )

    settings.updated_at = datetime.now(timezone.utc)

    session.add(settings)
    session.commit()
    session.refresh(settings)
    return _settings_to_response(tournament_id, settings)


# ---------------------------------------------------------------------------
# Template endpoints
# ---------------------------------------------------------------------------


@router.get("/templates", response_model=List[SmsTemplateResponse])
def get_sms_templates(
    tournament_id: int,
    session: Session = Depends(get_session),
):
    """
    Get all SMS templates for a tournament.

    Returns custom templates if they exist, otherwise returns defaults.
    """
    _get_tournament_or_404(session, tournament_id)

    templates = session.exec(select(SmsTemplate).where(SmsTemplate.tournament_id == tournament_id)).all()
    custom_by_type = {t.message_type: t for t in templates}

    # Always return the full template set in a stable order:
    # defaults with custom overrides when present.
    result: List[SmsTemplateResponse] = []
    for msg_type, default_body in DEFAULT_SMS_TEMPLATES.items():
        if msg_type == "court_change":
            continue
        custom = custom_by_type.get(msg_type)
        if custom is not None:
            result.append(SmsTemplateResponse.model_validate(custom))
            continue
        result.append(
            SmsTemplateResponse(
                id=0,  # Indicates default (not persisted)
                tournament_id=tournament_id,
                message_type=msg_type,
                template_body=default_body,
                is_active=True,
            )
        )

    # Include unexpected persisted rows (defensive), after known defaults.
    extras = sorted(
        (t for t in templates if t.message_type not in DEFAULT_SMS_TEMPLATES and t.message_type != "court_change"),
        key=lambda t: (t.message_type, t.id or 0),
    )
    for extra in extras:
        result.append(SmsTemplateResponse.model_validate(extra))

    return result


@router.put("/templates/{message_type}", response_model=SmsTemplateResponse)
def update_sms_template(
    tournament_id: int,
    message_type: str,
    body: SmsTemplateUpdate,
    session: Session = Depends(get_session),
):
    """Create or update an SMS template for a specific message type."""
    _get_tournament_or_404(session, tournament_id)

    if message_type == "court_change":
        retired = session.exec(
            select(SmsTemplate).where(
                SmsTemplate.tournament_id == tournament_id,
                SmsTemplate.message_type == message_type,
            )
        ).all()
        for row in retired:
            session.delete(row)
        session.commit()
        return SmsTemplateResponse(
            id=0,
            tournament_id=tournament_id,
            message_type=message_type,
            template_body="",
            is_active=False,
        )

    # Validate message_type
    valid_types = list(DEFAULT_SMS_TEMPLATES.keys())
    if message_type not in valid_types:
        raise HTTPException(
            400,
            f"Invalid message_type '{message_type}'. Must be one of: {', '.join(valid_types)}",
        )

    template = session.exec(
        select(SmsTemplate).where(
            SmsTemplate.tournament_id == tournament_id,
            SmsTemplate.message_type == message_type,
        )
    ).first()

    if template:
        template.template_body = body.template_body
        if body.is_active is not None:
            template.is_active = body.is_active
        template.updated_at = datetime.now(timezone.utc)
    else:
        template = SmsTemplate(
            tournament_id=tournament_id,
            message_type=message_type,
            template_body=body.template_body,
            is_active=body.is_active if body.is_active is not None else True,
        )

    session.add(template)
    session.commit()
    session.refresh(template)
    return template


@router.post("/templates/reset")
def reset_sms_templates(
    tournament_id: int,
    session: Session = Depends(get_session),
):
    """Reset all templates to defaults (deletes custom templates)."""
    _get_tournament_or_404(session, tournament_id)

    templates = session.exec(select(SmsTemplate).where(SmsTemplate.tournament_id == tournament_id)).all()
    for t in templates:
        session.delete(t)
    session.commit()

    return {"deleted": len(templates), "message": "Templates reset to defaults"}


@router.post("/automation/run-first-match-reminders", response_model=SmsAutomationRunResponse)
def run_first_match_reminders(
    tournament_id: int,
    now_utc: Optional[str] = Query(default=None),
    window_minutes: Optional[int] = Query(default=None),
    dry_run: bool = Query(default=False),
    force_resend: bool = Query(default=False),
    resend_run_key: Optional[str] = Query(default=None),
    template_mode: str = Query(default="court_management"),
    session: Session = Depends(get_session),
):
    """
    Run the 24-hour first-match reminder scan for this tournament.

    - `now_utc`: optional ISO datetime override (useful for testing).
    - `window_minutes`: deprecated (ignored; no time-window constraints).
    - `dry_run`: if true, computes recipients but does not send.
    - `force_resend`: if true, bypasses prior dedupe keys for this run.
    - `resend_run_key`: optional manual resend key; auto-generated when force_resend=true.
    """
    _get_tournament_or_404(session, tournament_id)

    now_dt: Optional[datetime] = None
    if now_utc:
        raw = now_utc.strip()
        if raw:
            normalized = raw.replace("Z", "+00:00")
            try:
                parsed = datetime.fromisoformat(normalized)
            except ValueError:
                raise HTTPException(400, "Invalid now_utc ISO datetime")
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            now_dt = parsed.astimezone(timezone.utc)

    result = run_first_match_24h_for_tournament(
        session=session,
        tournament_id=tournament_id,
        now_utc=now_dt,
        window_minutes=window_minutes or 0,
        dry_run=dry_run,
        force_resend=force_resend,
        resend_run_key=resend_run_key,
        template_mode=template_mode,
    )
    return SmsAutomationRunResponse(**result)


@router.post(
    "/automation/run-rr-first-match-reminders",
    response_model=SmsRrAutomationRunResponse,
)
def run_rr_first_match_reminders(
    tournament_id: int,
    event_id: int = Query(..., gt=0),
    dry_run: bool = Query(default=False),
    force_resend: bool = Query(default=False),
    template_mode: str = Query(default="court_management"),
    session: Session = Depends(get_session),
):
    """
    Run Round Robin first-match reminders for one event.

    - `event_id`: target event inside this tournament.
    - `dry_run`: if true, computes recipients but does not send.
    - `force_resend`: if true, bypasses prior dedupe keys for this run.
    """
    _get_tournament_or_404(session, tournament_id)
    event = session.get(Event, event_id)
    if not event or event.tournament_id != tournament_id:
        raise HTTPException(404, f"Event {event_id} not found in tournament {tournament_id}")

    try:
        result = run_rr_first_match_for_event(
            session=session,
            tournament_id=tournament_id,
            event_id=event_id,
            dry_run=dry_run,
            force_resend=force_resend,
            template_mode=template_mode,
        )
        return SmsRrAutomationRunResponse(**result)
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception(
            "RR first-match reminder failed tournament=%s event=%s",
            tournament_id,
            event_id,
        )
        raise HTTPException(500, f"RR first-match reminder failed: {exc}") from exc
