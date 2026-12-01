"""Keep the towel roster aligned with the active team roster.

Teams are the source of truth. A towel row is matched by RW player id when
that id is known, and a player in more than one division keeps one row.
Existing colors, report links, and other assignment fields are left in place.
Players who leave the active roster stay in the table and drop off the list.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from app.models.event import Event
from app.models.team import Team
from app.models.temporary_player_lookup import TemporaryPlayerLookup
from app.models.tournament_import import TournamentImport
from app.services.active_roster import team_is_active
from app.services.canonical_teams import SnapshotTeam
from app.services.rw_os_import import import_snapshot_teams, parse_teams

UNASSIGNED_TOWEL = "Unassigned"
ROSTER_LOOKUP_SOURCE = "roster"
_PLACEHOLDER_RW_IDS = {"", "tbd", "tbd partner"}
_PLACEHOLDER_NAME = re.compile(r"\b(?:tbd|bye|winner|loser|seed|awaiting)\b", re.IGNORECASE)
_NAME_SPLIT = re.compile(r"\s*(?:/|&)\s*")


@dataclass
class EligiblePlayer:
    identity: str
    rw_id: Optional[str]
    name: str
    phone: Optional[str]
    email: Optional[str]
    team_key: Optional[str]
    lineup_slot: int
    team_id: Optional[int] = None
    team_ids: list[int] = field(default_factory=list)
    slots: list[tuple[int, int]] = field(default_factory=list)


@dataclass
class TowelReconcileResult:
    created: int = 0
    updated: int = 0
    active_rows: list[TemporaryPlayerLookup] = field(default_factory=list)


def real_rw_id(value: Optional[str]) -> Optional[str]:
    text = (value or "").strip()
    if not text or text.lower() in _PLACEHOLDER_RW_IDS:
        return None
    return text


def is_placeholder_name(value: Optional[str]) -> bool:
    text = " ".join((value or "").split())
    if not text:
        return True
    return _PLACEHOLDER_NAME.search(text) is not None


def normalize_person_name(value: Optional[str]) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (value or "").lower()).strip()


def exact_person_name(value: Optional[str]) -> str:
    """Case-folded full name. Apostrophes and hyphens stay, so compound surnames do not collapse.

    A trailing ", City, ST" is removed only when the part before the comma is already a full name.
    """
    text = (value or "").casefold().replace("’", "'").replace("`", "'")
    if "," in text:
        segments = [part.strip() for part in text.split(",") if part.strip()]
        if len(segments) >= 2 and len(segments[0].split()) == 1:
            text = f"{segments[1]} {segments[0]}"
        elif segments and len(segments[0].split()) >= 2:
            text = segments[0]
    text = re.sub(r"[^a-z0-9'\- ]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def names_are_exact_person_match(left: Optional[str], right: Optional[str]) -> bool:
    """True only when both full names normalize to the same text. A first name is not a full name."""
    candidate = exact_person_name(left)
    existing = exact_person_name(right)
    return bool(candidate and candidate == existing)


def displayed_towel_color(value: Optional[str]) -> str:
    text = (value or "").strip()
    if not text or text.lower() == UNASSIGNED_TOWEL.lower():
        return UNASSIGNED_TOWEL
    return text


def towel_color_assigned(value: Optional[str]) -> bool:
    return displayed_towel_color(value) != UNASSIGNED_TOWEL


def _split_pair(value: Optional[str]) -> tuple[str, str]:
    parts = [part.strip() for part in _NAME_SPLIT.split(value or "") if part.strip()]
    if len(parts) >= 2:
        return parts[0], parts[1]
    if len(parts) == 1:
        return parts[0], ""
    return "", ""


def _pair_score(pair: tuple[str, str]) -> tuple[int, int]:
    real = sum(1 for name in pair if name and not is_placeholder_name(name))
    words = sum(len(name.split()) for name in pair)
    return real, words


def _slot_names(team: Team) -> tuple[str, str]:
    candidates = [_split_pair(team.name), _split_pair(team.display_name)]
    candidates = [pair for pair in candidates if pair != ("", "")]
    if not candidates:
        fallback = f"Team {team.id}"
        return f"{fallback} Player 1", f"{fallback} Player 2"
    return max(candidates, key=_pair_score)


def _rw_pair_from_key(source_team_key: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    left, separator, right = (source_team_key or "").partition("/")
    if not separator:
        return None, None
    return real_rw_id(left), real_rw_id(right)


def team_slot_rw_ids(team: Team) -> tuple[Optional[str], Optional[str]]:
    """Player ids stored on the team, filled from the team key when those columns are still empty."""
    stored = (real_rw_id(team.player1_rw_id), real_rw_id(team.player2_rw_id))
    parsed = _rw_pair_from_key(team.source_team_key)
    if stored == (None, None):
        return parsed
    return (stored[0] or parsed[0], stored[1] or parsed[1])


def _names_compatible(candidate: str, existing: str) -> bool:
    """Exact full-name match. Shared first names are different players."""
    return names_are_exact_person_match(candidate, existing)


def _snapshot_by_key(import_row: Optional[TournamentImport]) -> dict[str, SnapshotTeam]:
    if import_row is None:
        return {}
    keyed: dict[str, SnapshotTeam] = {}
    for team in parse_teams(import_snapshot_teams(import_row)):
        keyed[team.team_key] = team
        left, separator, right = team.team_key.partition("/")
        if separator:
            keyed.setdefault(f"{right}/{left}", team)
    return keyed


def _latest_snapshot_by_key(session: Session, tournament_id: int) -> dict[str, SnapshotTeam]:
    from app.services.rw_os_import import get_latest_import_for_tournament

    return _snapshot_by_key(get_latest_import_for_tournament(session, tournament_id))


def eligible_players(session: Session, tournament_id: int) -> list[EligiblePlayer]:
    teams = session.exec(
        select(Team).join(Event, Event.id == Team.event_id).where(Event.tournament_id == tournament_id)
    ).all()
    snapshot_by_key = _latest_snapshot_by_key(session, tournament_id)
    players: list[EligiblePlayer] = []
    seen: dict[str, EligiblePlayer] = {}
    for team in teams:
        if not team_is_active(team):
            continue
        names = _slot_names(team)
        rw_ids = team_slot_rw_ids(team)
        phones = (
            (team.player1_cellphone or team.p1_cell, team.player1_email or team.p1_email),
            (team.player2_cellphone or team.p2_cell, team.player2_email or team.p2_email),
        )
        snapshot = snapshot_by_key.get(team.source_team_key or "")
        snapshot_slots = (snapshot.player1, snapshot.player2) if snapshot is not None else (None, None)
        for slot, name, rw_id, contact, snapshot_player in (
            (1, names[0], rw_ids[0], phones[0], snapshot_slots[0]),
            (2, names[1], rw_ids[1], phones[1], snapshot_slots[1]),
        ):
            if snapshot_player is not None:
                rw_id = real_rw_id(snapshot_player.rw_id) or rw_id
                if (snapshot_player.name or "").strip() and not is_placeholder_name(snapshot_player.name):
                    name = snapshot_player.name.strip()
            if rw_id is None and is_placeholder_name(name):
                continue
            if is_placeholder_name(name):
                continue
            identity = f"rw:{rw_id}" if rw_id else f"name:{exact_person_name(name)}"
            if not identity or identity == "name:":
                continue
            existing = seen.get(identity)
            if existing is not None:
                if team.id is not None and team.id not in existing.team_ids:
                    existing.team_ids.append(team.id)
                if team.id is not None and (team.id, slot) not in existing.slots:
                    existing.slots.append((team.id, slot))
                continue
            player = EligiblePlayer(
                identity=identity,
                rw_id=rw_id,
                name=name,
                phone=(contact[0] or "").strip() or None,
                email=(contact[1] or "").strip() or None,
                team_key=team.source_team_key,
                lineup_slot=slot,
                team_id=team.id,
                team_ids=[team.id] if team.id is not None else [],
                slots=[(team.id, slot)] if team.id is not None else [],
            )
            seen[identity] = player
            players.append(player)
    return players


def placeholder_team_labels(session: Session, tournament_id: int) -> list[str]:
    """Teams that still show a TBD partner and do not have a real id for that slot."""
    teams = session.exec(
        select(Team).join(Event, Event.id == Team.event_id).where(Event.tournament_id == tournament_id)
    ).all()
    labels: list[str] = []
    for team in teams:
        if not team_is_active(team):
            continue
        names = _slot_names(team)
        rw_ids = team_slot_rw_ids(team)
        if any(is_placeholder_name(name) and name.strip() and rw_id is None for name, rw_id in zip(names, rw_ids)):
            label = team.display_name or team.name or "TBD"
            if label not in labels:
                labels.append(label)
    return labels


def _color_hint(hints: dict[str, str], rw_id: Optional[str]) -> str:
    if not rw_id:
        return ""
    return (hints.get(rw_id) or "").strip()


def color_hints_from_snapshot(teams: list[SnapshotTeam]) -> dict[str, str]:
    hints: dict[str, str] = {}
    for team in teams:
        for player in (team.player1, team.player2):
            rw_id = real_rw_id(player.rw_id)
            color = (player.towel_color or "").strip()
            if rw_id and color and rw_id not in hints:
                hints[rw_id] = color
    return hints


def _utc(value: Optional[datetime]) -> Optional[datetime]:
    """Make stored timestamps comparable. SQLite returns naive values; new edits are UTC-aware."""
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def lookup_recency(row: TemporaryPlayerLookup) -> tuple[bool, datetime, int]:
    stamp = _utc(row.updated_at or row.created_at)
    return (stamp is not None, stamp or datetime.min.replace(tzinfo=timezone.utc), row.id or 0)


def _prefer_existing(candidate: TemporaryPlayerLookup, current: Optional[TemporaryPlayerLookup]) -> TemporaryPlayerLookup:
    if current is None:
        return candidate
    if towel_color_assigned(candidate.towel_color) and not towel_color_assigned(current.towel_color):
        return candidate
    if towel_color_assigned(current.towel_color) and not towel_color_assigned(candidate.towel_color):
        return current
    candidate_stamp = _utc(candidate.updated_at or candidate.created_at)
    current_stamp = _utc(current.updated_at or current.created_at)
    if candidate_stamp and current_stamp and candidate_stamp > current_stamp:
        return candidate
    return current


def _claim_row(
    player: EligiblePlayer,
    rows: list[TemporaryPlayerLookup],
    claimed: set[int],
) -> Optional[TemporaryPlayerLookup]:
    by_rw: list[TemporaryPlayerLookup] = []
    by_slot: list[TemporaryPlayerLookup] = []
    by_name: list[TemporaryPlayerLookup] = []
    for row in rows:
        if row.id in claimed:
            continue
        if player.rw_id and real_rw_id(row.source_rw_id) == player.rw_id:
            by_rw.append(row)
            continue
        if (
            player.team_key
            and row.source_team_key == player.team_key
            and row.lineup_slot == player.lineup_slot
            and _names_compatible(player.name, row.source_name or "")
        ):
            by_slot.append(row)
            continue
        if row.source_rw_id:
            continue
        if _names_compatible(player.name, row.source_name or ""):
            by_name.append(row)
    # A row that already has this RW id owns the player. Copying the id onto a
    # second row violates the unique towel index and crashes the Towels page.
    if by_rw:
        chosen = None
        for row in by_rw:
            chosen = _prefer_existing(row, chosen)
        return chosen
    chosen = None
    for bucket in (by_slot, by_name):
        for row in bucket:
            chosen = _prefer_existing(row, chosen)
    return chosen


def _retarget_row(row: TemporaryPlayerLookup, player: EligiblePlayer, rows: list[TemporaryPlayerLookup]) -> bool:
    """Keep an eligible player's towel on a key the active roster still recognizes."""
    if not player.team_key:
        return False
    if row.source_team_key == player.team_key and row.lineup_slot == player.lineup_slot:
        return False
    conflict = any(
        other.id != row.id
        and (other.source or None) == (row.source or None)
        and other.source_team_key == player.team_key
        and other.lineup_slot == player.lineup_slot
        for other in rows
    )
    if conflict:
        return False
    row.source_team_key = player.team_key
    row.lineup_slot = player.lineup_slot
    row.updated_at = datetime.now(timezone.utc)
    return True


def _preferred_name(current: str, incoming: str) -> str:
    if current and _names_compatible(incoming, current) and len(current.split()) > len(incoming.split()):
        return current
    return incoming or current


def _rw_id_taken(row: TemporaryPlayerLookup, player: EligiblePlayer, rows: list[TemporaryPlayerLookup]) -> bool:
    if not player.rw_id:
        return False
    return any(other.id != row.id and real_rw_id(other.source_rw_id) == player.rw_id for other in rows)


def _adopt_saved_color(
    chosen: TemporaryPlayerLookup,
    player: EligiblePlayer,
    rows: list[TemporaryPlayerLookup],
) -> bool:
    """Keep a saved color when the RW-id row itself has none."""
    if towel_color_assigned(chosen.towel_color):
        return False
    donor: Optional[TemporaryPlayerLookup] = None
    for row in rows:
        if row.id == chosen.id:
            continue
        if player.rw_id and real_rw_id(row.source_rw_id) == player.rw_id:
            continue
        same_slot = (
            player.team_key
            and row.source_team_key == player.team_key
            and row.lineup_slot == player.lineup_slot
            and _names_compatible(player.name, row.source_name or "")
        )
        same_name = not row.source_rw_id and _names_compatible(player.name, row.source_name or "")
        if not same_slot and not same_name:
            continue
        if not towel_color_assigned(row.towel_color):
            continue
        donor = _prefer_existing(row, donor)
    if donor is None:
        return False
    chosen.towel_color = donor.towel_color
    if not (chosen.report_url or "").strip() and (donor.report_url or "").strip():
        chosen.report_url = donor.report_url
    return True


def _apply_identity(row: TemporaryPlayerLookup, player: EligiblePlayer, rows: list[TemporaryPlayerLookup]) -> bool:
    changed = False
    name = _preferred_name(row.source_name or "", player.name)
    if row.source_name != name:
        row.source_name = name
        row.normalized_name = normalize_person_name(name)
        changed = True
    if player.rw_id and row.source_rw_id != player.rw_id and not _rw_id_taken(row, player, rows):
        row.source_rw_id = player.rw_id
        changed = True
    if player.phone and row.source_phone != player.phone:
        row.source_phone = player.phone
        row.normalized_phone = player.phone
        changed = True
    if player.email and (row.source_email or "").lower() != player.email.lower():
        row.source_email = player.email
        row.normalized_email = player.email.lower()
        changed = True
    if changed:
        row.updated_at = datetime.now(timezone.utc)
    return changed


def reconcile_towel_roster(
    session: Session,
    tournament_id: int,
    *,
    color_hints: Optional[dict[str, str]] = None,
) -> TowelReconcileResult:
    hints = color_hints or {}
    players = eligible_players(session, tournament_id)
    rows = session.exec(
        select(TemporaryPlayerLookup).where(TemporaryPlayerLookup.tournament_id == tournament_id)
    ).all()
    result = TowelReconcileResult()
    claimed: set[int] = set()
    for player in sorted(players, key=lambda item: (item.rw_id is None, item.identity)):
        existing = _claim_row(player, rows, claimed)
        if existing is not None and existing.id is not None:
            changed = _retarget_row(existing, player, rows) or _apply_identity(existing, player, rows)
            if _adopt_saved_color(existing, player, rows):
                existing.updated_at = datetime.now(timezone.utc)
                changed = True
            if changed:
                session.add(existing)
                result.updated += 1
            claimed.add(existing.id)
            result.active_rows.append(existing)
            continue
        color = _color_hint(hints, player.rw_id)
        created = TemporaryPlayerLookup(
            tournament_id=tournament_id,
            source_name=player.name,
            normalized_name=normalize_person_name(player.name),
            source_phone=player.phone,
            source_email=player.email,
            normalized_email=(player.email or "").lower() or None,
            towel_color=color,
            source=ROSTER_LOOKUP_SOURCE,
            source_team_key=player.team_key,
            lineup_slot=player.lineup_slot,
            source_rw_id=player.rw_id,
        )
        try:
            with session.begin_nested():
                session.add(created)
                session.flush()
        except IntegrityError:
            existing_rw = None
            if player.rw_id:
                existing_rw = session.exec(
                    select(TemporaryPlayerLookup).where(
                        TemporaryPlayerLookup.tournament_id == tournament_id,
                        TemporaryPlayerLookup.source_rw_id == player.rw_id,
                    )
                ).first()
            if existing_rw is not None and existing_rw.id is not None:
                session.expunge(created)
                changed = _retarget_row(existing_rw, player, rows) or _apply_identity(existing_rw, player, rows)
                if _adopt_saved_color(existing_rw, player, rows):
                    existing_rw.updated_at = datetime.now(timezone.utc)
                    changed = True
                if changed:
                    session.add(existing_rw)
                    result.updated += 1
                claimed.add(existing_rw.id)
                result.active_rows.append(existing_rw)
                continue
            created.source_team_key = None
            created.lineup_slot = None
            session.add(created)
            session.flush()
        result.created += 1
        if created.id is not None:
            claimed.add(created.id)
        rows.append(created)
        result.active_rows.append(created)
    return result


def _snapshot_players(import_row: Optional[TournamentImport]) -> list[tuple[str, str]]:
    if import_row is None:
        return []
    players: list[tuple[str, str]] = []
    seen: set[str] = set()
    for team in parse_teams(import_snapshot_teams(import_row)):
        for player in (team.player1, team.player2):
            rw_id = real_rw_id(player.rw_id)
            name = (player.name or "").strip()
            if rw_id is None or is_placeholder_name(name):
                continue
            if rw_id in seen:
                continue
            seen.add(rw_id)
            players.append((rw_id, name))
    return players


def roster_verification_summary(
    session: Session, tournament_id: int, *, repair: bool = True
) -> dict[str, object]:
    """Counts for Check for RW-OS Changes. Never claims the roster matches while a player is missing.

    Repair runs only when staff apply. A preview counts the gap and leaves the roster alone.
    """
    from app.services.rw_os_import import get_latest_import_for_tournament

    import_row = get_latest_import_for_tournament(session, tournament_id)
    snapshot_players = _snapshot_players(import_row)
    snapshot_teams = parse_teams(import_snapshot_teams(import_row)) if import_row is not None else []
    if repair:
        from app.services.rw_os_roster_projection import repair_placeholder_partner_teams

        repair_placeholder_partner_teams(session, tournament_id, snapshot_teams)
    teams = session.exec(
        select(Team).join(Event, Event.id == Team.event_id).where(Event.tournament_id == tournament_id)
    ).all()
    active_teams = [team for team in teams if team_is_active(team)]
    eligible = eligible_players(session, tournament_id)
    eligible_rw_ids = {player.rw_id for player in eligible if player.rw_id}
    eligible_names = {normalize_person_name(player.name) for player in eligible}
    missing = []
    for rw_id, name in snapshot_players:
        if rw_id in eligible_rw_ids:
            continue
        if normalize_person_name(name) in eligible_names:
            continue
        missing.append(name)
    for label in placeholder_team_labels(session, tournament_id):
        if label not in missing:
            missing.append(label)
    active_rows = reconcile_towel_roster(session, tournament_id).active_rows
    assigned = sum(1 for row in active_rows if towel_color_assigned(row.towel_color))
    unassigned = len(active_rows) - assigned
    synchronized = (
        not missing
        and len(snapshot_teams) == len(active_teams)
        and len(active_rows) == len(eligible)
        and (not snapshot_players or len(snapshot_players) == len(eligible))
    )
    return {
        "synchronized": synchronized,
        "rwOsTeamCount": len(snapshot_teams),
        "tournamentTeamCount": len(active_teams),
        "expectedEligiblePlayers": len(snapshot_players) or len(eligible),
        "actualTournamentPlayers": len(eligible),
        "towelRosterCount": len(active_rows),
        "assignedTowelColors": assigned,
        "unassignedTowelColors": unassigned,
        "missingPlayers": missing,
    }
