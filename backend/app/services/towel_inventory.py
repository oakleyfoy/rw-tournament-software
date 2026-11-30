"""One towel dataset for the Towels page and Check-In.

Teams decide who is playing. RW-OS decides the towel color and report link.
A player is matched by RW id, or by one exact full name. A shared first name
is never enough. Every total on the page is counted from this same list.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, time, timezone
from typing import Optional

from sqlmodel import Session, select

from app.models.event import Event
from app.models.match import Match
from app.models.match_assignment import MatchAssignment
from app.models.schedule_slot import ScheduleSlot
from app.models.schedule_version import ScheduleVersion
from app.models.team import Team
from app.models.temporary_player_lookup import TemporaryPlayerLookup
from app.models.tournament import Tournament
from app.services.canonical_teams import SnapshotPlayer
from app.services.towel_roster import (
    EligiblePlayer,
    _slot_names,
    exact_person_name,
    is_placeholder_name,
    names_are_exact_person_match,
    real_rw_id,
    eligible_players,
    towel_color_assigned,
)
from app.services.rw_os_import import get_latest_import_for_tournament, import_snapshot_teams, parse_teams


def _format_slot_label(day: date, start: time) -> str:
    hour = start.hour
    suffix = "AM" if hour < 12 else "PM"
    hour12 = hour % 12 or 12
    return f"{day.isoformat()} {hour12}:{start.minute:02d} {suffix}"


def _schedule_version_id(session: Session, tournament_id: int, version_id: Optional[int]) -> Optional[int]:
    if version_id is not None:
        version = session.get(ScheduleVersion, version_id)
        if version is not None and version.tournament_id == tournament_id:
            return version.id
    tournament = session.get(Tournament, tournament_id)
    if tournament is not None and tournament.public_schedule_version_id:
        return tournament.public_schedule_version_id
    final = session.exec(
        select(ScheduleVersion)
        .where(ScheduleVersion.tournament_id == tournament_id, ScheduleVersion.status == "final")
        .order_by(ScheduleVersion.version_number.desc())
    ).first()
    return final.id if final is not None else None


def _first_match_by_team(
    session: Session, tournament_id: int, version_id: Optional[int]
) -> dict[int, tuple[str, str, tuple]]:
    """Earliest scheduled slot for each team. Check-in state is ignored."""
    resolved = _schedule_version_id(session, tournament_id, version_id)
    if resolved is None:
        return {}
    assignments = session.exec(
        select(MatchAssignment).where(MatchAssignment.schedule_version_id == resolved)
    ).all()
    if not assignments:
        return {}
    match_ids = {row.match_id for row in assignments}
    slot_ids = {row.slot_id for row in assignments}
    matches = {
        row.id: row
        for row in session.exec(select(Match).where(Match.id.in_(list(match_ids)))).all()  # type: ignore[arg-type]
        if row.id is not None
    }
    slots = {
        row.id: row
        for row in session.exec(select(ScheduleSlot).where(ScheduleSlot.id.in_(list(slot_ids)))).all()  # type: ignore[arg-type]
        if row.id is not None
    }
    earliest: dict[int, tuple[str, str, tuple]] = {}
    for assignment in assignments:
        match = matches.get(assignment.match_id)
        slot = slots.get(assignment.slot_id)
        if match is None or slot is None:
            continue
        key = f"{slot.day_date.isoformat()}|{slot.start_time.strftime('%H:%M')}"
        label = _format_slot_label(slot.day_date, slot.start_time)
        order = (slot.day_date.isoformat(), slot.start_time.strftime("%H:%M"), key)
        for team_id in (match.team_a_id, match.team_b_id):
            if team_id is None:
                continue
            current = earliest.get(team_id)
            if current is None or order < current[2]:
                earliest[team_id] = (key, label, order)
    return earliest


class _SnapshotChoice:
    def __init__(self, player: Optional[SnapshotPlayer], status: str):
        self.player = player
        self.status = status


def _snapshot_index(session: Session, tournament_id: int) -> tuple[bool, dict[str, SnapshotPlayer], dict[str, list[SnapshotPlayer]]]:
    imported = get_latest_import_for_tournament(session, tournament_id)
    teams = parse_teams(import_snapshot_teams(imported)) if imported is not None else []
    by_rw: dict[str, SnapshotPlayer] = {}
    by_name: dict[str, list[SnapshotPlayer]] = defaultdict(list)
    available = False
    for team in teams:
        for player in (team.player1, team.player2):
            if is_placeholder_name(player.name):
                continue
            rw_id = real_rw_id(player.rw_id)
            if rw_id:
                available = True
                by_rw[rw_id] = player
            name = exact_person_name(player.name)
            if name:
                available = True
                by_name[name].append(player)
    return available, by_rw, by_name


def _choose_snapshot_player(
    player: EligiblePlayer,
    by_rw: dict[str, SnapshotPlayer],
    by_name: dict[str, list[SnapshotPlayer]],
) -> _SnapshotChoice:
    if player.rw_id and player.rw_id in by_rw:
        return _SnapshotChoice(by_rw[player.rw_id], "matched")
    name = exact_person_name(player.name)
    matches = []
    seen: set[str] = set()
    for candidate in by_name.get(name, []):
        rw_id = real_rw_id(candidate.rw_id) or exact_person_name(candidate.name)
        if rw_id in seen:
            continue
        seen.add(rw_id)
        if names_are_exact_person_match(player.name, candidate.name):
            matches.append(candidate)
    if len(matches) == 1:
        return _SnapshotChoice(matches[0], "matched")
    if len(matches) > 1:
        return _SnapshotChoice(None, "ambiguous")
    return _SnapshotChoice(None, "missing")


def _lookup_indexes(
    session: Session, tournament_id: int
) -> tuple[dict[str, TemporaryPlayerLookup], dict[str, list[TemporaryPlayerLookup]]]:
    rows = session.exec(
        select(TemporaryPlayerLookup).where(TemporaryPlayerLookup.tournament_id == tournament_id)
    ).all()
    by_rw: dict[str, TemporaryPlayerLookup] = {}
    by_name: dict[str, list[TemporaryPlayerLookup]] = defaultdict(list)
    for row in rows:
        rw_id = real_rw_id(row.source_rw_id)
        if rw_id and rw_id not in by_rw:
            by_rw[rw_id] = row
        name = exact_person_name(row.source_name)
        if name:
            by_name[name].append(row)
    return by_rw, by_name


def _same_color(left: Optional[str], right: Optional[str]) -> bool:
    return (left or "").strip().casefold() == (right or "").strip().casefold() and towel_color_assigned(left)


def _stored_lookup_row(
    player: EligiblePlayer,
    by_rw: dict[str, TemporaryPlayerLookup],
    by_name: dict[str, list[TemporaryPlayerLookup]],
) -> Optional[TemporaryPlayerLookup]:
    row = by_rw.get(player.rw_id or "")
    if row is not None:
        return row
    named = [
        candidate
        for candidate in by_name.get(exact_person_name(player.name), [])
        if names_are_exact_person_match(player.name, candidate.source_name)
    ]
    if not named:
        return None
    return max(named, key=lambda candidate: ((candidate.updated_at or candidate.created_at), candidate.id or 0))


def _team_context(session: Session, tournament_id: int) -> dict[int, dict[str, object]]:
    teams = session.exec(
        select(Team).join(Event, Event.id == Team.event_id).where(Event.tournament_id == tournament_id)
    ).all()
    events = {
        row.id: row
        for row in session.exec(select(Event).where(Event.tournament_id == tournament_id)).all()
        if row.id is not None
    }
    context: dict[int, dict[str, object]] = {}
    for team in teams:
        if team.id is None:
            continue
        event = events.get(team.event_id)
        context[team.id] = {
            "division": event.name if event is not None else "",
            "slotNames": _slot_names(team),
        }
    return context


def _partner_and_division(
    player: EligiblePlayer,
    first_team_id: Optional[int],
    context: dict[int, dict[str, object]],
) -> tuple[str, str]:
    team_ids: list[int] = []
    if first_team_id is not None:
        team_ids.append(first_team_id)
    for team_id in player.team_ids:
        if team_id not in team_ids:
            team_ids.append(team_id)
    slot_by_team = {team_id: lineup_slot for team_id, lineup_slot in player.slots}
    partners: list[str] = []
    divisions: list[str] = []
    for team_id in team_ids:
        team_context = context.get(team_id)
        if team_context is None:
            continue
        division = str(team_context.get("division") or "")
        if division and division not in divisions:
            divisions.append(division)
        names = team_context.get("slotNames")
        if not isinstance(names, tuple):
            continue
        lineup_slot = slot_by_team.get(team_id, 1)
        partner = names[1] if lineup_slot == 1 else names[0]
        if partner and not is_placeholder_name(partner) and partner not in partners:
            partners.append(partner)
    return " · ".join(partners), " · ".join(divisions)


def _resolve_assignment(
    player: EligiblePlayer,
    *,
    snapshot_available: bool,
    by_rw: dict[str, SnapshotPlayer],
    by_name: dict[str, list[SnapshotPlayer]],
    stored: Optional[TemporaryPlayerLookup],
) -> dict[str, object]:
    """Pick the towel that should be used, and say why it is missing when it is not."""
    manual_color = (getattr(stored, "manual_towel_color", None) or "").strip() if stored is not None else ""
    if not towel_color_assigned(manual_color):
        manual_color = ""
    if not manual_color and stored is not None and (stored.source or "") != "rwos-import":
        if towel_color_assigned(stored.towel_color):
            manual_color = stored.towel_color.strip()
    if not manual_color and not snapshot_available and stored is not None and towel_color_assigned(stored.towel_color):
        manual_color = stored.towel_color.strip()
    manual_rw = real_rw_id(getattr(stored, "manual_match_rw_id", None) if stored is not None else None)
    report_url = _preserved_report_url_from_row(stored)
    verified: Optional[SnapshotPlayer] = None
    reason = "No RW-OS record matches this player id or exact full name."
    ambiguous = False
    if not snapshot_available:
        reason = "RW-OS towel assignments are not available."
    elif manual_rw:
        linked = by_rw.get(manual_rw)
        if linked is None:
            reason = "The selected RW-OS record is not in the current download."
        elif towel_color_assigned(linked.towel_color):
            verified = linked
        else:
            reason = "The selected RW-OS record has no towel color."
    if verified is None and snapshot_available and not manual_rw:
        choice = _choose_snapshot_player(player, by_rw, by_name)
        if choice.status == "ambiguous":
            ambiguous = True
            reason = "More than one RW-OS player has this exact name."
        elif choice.status == "matched" and choice.player is not None:
            if towel_color_assigned(choice.player.towel_color):
                verified = choice.player
            else:
                reason = "The matching RW-OS record has no towel color."
    conflict = None
    if verified is not None and towel_color_assigned(verified.towel_color):
        color = (verified.towel_color or "").strip()
        incoming_report = (verified.report_url or "").strip()
        if incoming_report:
            report_url = incoming_report
        if manual_color and not _same_color(manual_color, color):
            conflict = f"Manual color {manual_color} differs from RW-OS color {color}. The RW-OS color is in use."
        return {
            "towelColor": color,
            "reportUrl": report_url,
            "status": "assigned",
            "reason": None,
            "conflict": conflict,
            "colorSource": "rwos",
        }
    if manual_color:
        if ambiguous:
            conflict = "More than one RW-OS player has this exact name. The manual towel color is still in use."
        return {
            "towelColor": manual_color,
            "reportUrl": report_url,
            "status": "assigned",
            "reason": None,
            "conflict": conflict,
            "colorSource": "manual",
        }
    return {
        "towelColor": None,
        "reportUrl": report_url,
        "status": "ambiguous" if ambiguous else "missing",
        "reason": reason,
        "conflict": None,
        "colorSource": None,
    }


def _preserved_report_url_from_row(row: Optional[TemporaryPlayerLookup]) -> Optional[str]:
    if row is None:
        return None
    return (row.report_url or "").strip() or None


def _rwos_candidates(by_rw: dict[str, SnapshotPlayer]) -> list[dict[str, object]]:
    candidates: list[dict[str, object]] = []
    for rw_id, player in by_rw.items():
        color = (player.towel_color or "").strip()
        candidates.append(
            {
                "rwId": rw_id,
                "name": player.name,
                "towelColor": color if towel_color_assigned(color) else None,
            }
        )
    candidates.sort(key=lambda row: str(row["name"]).casefold())
    return candidates


def load_towel_inventory(
    session: Session,
    tournament_id: int,
    *,
    version_id: Optional[int] = None,
) -> dict[str, object]:
    """Unique Teams players, their RW-OS towels, and first-match inventory counts."""
    players = eligible_players(session, tournament_id)
    snapshot_available, by_rw, by_name = _snapshot_index(session, tournament_id)
    lookup_by_rw, lookup_by_name = _lookup_indexes(session, tournament_id)
    first_matches = _first_match_by_team(session, tournament_id, version_id)
    team_context = _team_context(session, tournament_id)
    records: list[dict[str, object]] = []
    discrepancies: list[dict[str, str]] = []
    for player in players:
        stored = _stored_lookup_row(player, lookup_by_rw, lookup_by_name)
        assignment = _resolve_assignment(
            player,
            snapshot_available=snapshot_available,
            by_rw=by_rw,
            by_name=by_name,
            stored=stored,
        )
        status = str(assignment["status"])
        conflict = assignment.get("conflict")
        if conflict:
            discrepancies.append({"name": player.name, "reason": str(conflict)})
        slot_key = "unscheduled"
        slot_label = "Unscheduled"
        order = ("9999-99-99", "99:99")
        first_team_id: Optional[int] = None
        for team_id in player.team_ids:
            found = first_matches.get(team_id)
            if found is None:
                continue
            if (found[2][0], found[2][1]) < order:
                order = (found[2][0], found[2][1])
                slot_key = found[0]
                slot_label = found[1]
                first_team_id = team_id
        partner, division = _partner_and_division(player, first_team_id, team_context)
        records.append(
            {
                "identity": player.identity,
                "rwId": player.rw_id,
                "name": player.name,
                "partner": partner,
                "division": division,
                "towelColor": assignment["towelColor"],
                "reportUrl": assignment["reportUrl"],
                "status": status,
                "reason": assignment["reason"],
                "conflict": conflict,
                "colorSource": assignment["colorSource"],
                "firstMatchKey": slot_key,
                "firstMatchLabel": slot_label,
                "teamIds": list(player.team_ids),
                "slots": [{"teamId": team_id, "lineupSlot": lineup_slot} for team_id, lineup_slot in player.slots],
                "lineupSlot": player.lineup_slot,
            }
        )
    records.sort(key=lambda row: str(row["name"]).casefold())
    assigned_rows = [row for row in records if row["status"] == "assigned"]
    missing_count = len(records) - len(assigned_rows)
    color_counts: dict[str, int] = defaultdict(int)
    for row in assigned_rows:
        color_counts[str(row["towelColor"])] += 1
    colors = [
        {"color": name, "count": count}
        for name, count in sorted(color_counts.items(), key=lambda item: (-item[1], item[0].casefold()))
    ]
    slot_order: dict[str, tuple[str, str]] = {}
    slot_labels: dict[str, str] = {}
    slot_totals: dict[str, int] = defaultdict(int)
    matrix_counts: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for row in records:
        key = str(row["firstMatchKey"])
        slot_labels[key] = str(row["firstMatchLabel"])
        slot_order[key] = ("9999-99-99", "99:99") if key == "unscheduled" else tuple(key.split("|", 1))  # type: ignore[assignment]
    for row in assigned_rows:
        key = str(row["firstMatchKey"])
        slot_totals[key] += 1
        matrix_counts[str(row["towelColor"])][key] += 1
    slot_keys = sorted(slot_order, key=lambda key: slot_order[key])
    matrix = []
    for color in colors:
        counts = {key: matrix_counts[color["color"]].get(key, 0) for key in slot_keys}
        matrix.append({"color": color["color"], "counts": counts, "total": color["count"]})
    color_total = sum(item["count"] for item in colors)
    slot_total = sum(slot_totals.values())
    reconciled = (
        len(records) == len(assigned_rows) + missing_count
        and color_total == len(assigned_rows)
        and slot_total == len(assigned_rows)
    )
    if not reconciled:
        discrepancies.append({"name": "", "reason": "Towel totals were not calculated from the same player list."})
    return {
        "players": records,
        "summary": {
            "uniquePlayers": len(records),
            "assigned": len(assigned_rows),
            "missing": missing_count,
            "colorsUsed": len(colors),
        },
        "colors": colors,
        "slots": [{"key": key, "label": slot_labels[key], "total": slot_totals[key]} for key in slot_keys],
        "matrix": matrix,
        "reconciled": reconciled,
        "discrepancies": discrepancies,
        "rwosPlayers": _rwos_candidates(by_rw),
        "sync": {
            "ok": snapshot_available,
            "message": None
            if snapshot_available
            else "RW-OS towel assignments are not available. Saved towel colors were kept.",
        },
    }


def roster_player_for_exact_name(session: Session, tournament_id: int, name: str) -> Optional[EligiblePlayer]:
    """The one Teams player with this exact full name, or None when the name is missing or ambiguous."""
    target = exact_person_name(name)
    if not target:
        return None
    matches = [player for player in eligible_players(session, tournament_id) if names_are_exact_person_match(player.name, name)]
    distinct = {player.identity: player for player in matches}
    if len(distinct) != 1:
        return None
    return next(iter(distinct.values()))


def slot_towel_index(inventory: dict[str, object]) -> dict[tuple[int, int], dict[str, object]]:
    """Map a team lineup slot to the unique player's towel. Check-In uses this, not first names."""
    indexed: dict[tuple[int, int], dict[str, object]] = {}
    players = inventory.get("players") or []
    if not isinstance(players, list):
        return indexed
    for row in players:
        if not isinstance(row, dict):
            continue
        slots = row.get("slots") or []
        if not isinstance(slots, list):
            continue
        for slot in slots:
            if not isinstance(slot, dict):
                continue
            team_id = slot.get("teamId")
            lineup_slot = slot.get("lineupSlot")
            if isinstance(team_id, int) and isinstance(lineup_slot, int):
                indexed[(team_id, lineup_slot)] = row
    return indexed


def _player_by_identity(session: Session, tournament_id: int, identity: str) -> EligiblePlayer:
    for player in eligible_players(session, tournament_id):
        if player.identity == identity:
            return player
    raise ValueError("That player is not on the Teams list.")


def _ensure_lookup_row(session: Session, tournament_id: int, player: EligiblePlayer) -> TemporaryPlayerLookup:
    by_rw, by_name = _lookup_indexes(session, tournament_id)
    row = _stored_lookup_row(player, by_rw, by_name)
    if row is not None:
        return row
    row = TemporaryPlayerLookup(
        tournament_id=tournament_id,
        source_name=player.name,
        normalized_name=exact_person_name(player.name),
        towel_color="",
        source="manual",
        source_rw_id=player.rw_id,
        source_team_key=player.team_key,
        lineup_slot=player.lineup_slot,
    )
    session.add(row)
    return row


def assign_manual_towel_color(
    session: Session,
    tournament_id: int,
    identity: str,
    towel_color: str,
    *,
    version_id: Optional[int] = None,
) -> dict[str, object]:
    color = (towel_color or "").strip()
    if not towel_color_assigned(color):
        raise ValueError("Enter a towel color.")
    player = _player_by_identity(session, tournament_id, identity)
    row = _ensure_lookup_row(session, tournament_id, player)
    row.manual_towel_color = color
    row.source_name = player.name or row.source_name
    row.normalized_name = exact_person_name(player.name) or row.normalized_name
    if player.rw_id and not row.source_rw_id:
        row.source_rw_id = player.rw_id
    snapshot_available, by_rw, by_name = _snapshot_index(session, tournament_id)
    assignment = _resolve_assignment(
        player,
        snapshot_available=snapshot_available,
        by_rw=by_rw,
        by_name=by_name,
        stored=row,
    )
    row.towel_color = str(assignment["towelColor"] or color)
    row.updated_at = datetime.now(timezone.utc)
    session.add(row)
    session.commit()
    return load_towel_inventory(session, tournament_id, version_id=version_id)


def match_player_to_rwos(
    session: Session,
    tournament_id: int,
    identity: str,
    rw_id: str,
    *,
    version_id: Optional[int] = None,
) -> dict[str, object]:
    player = _player_by_identity(session, tournament_id, identity)
    _snapshot_available, by_rw, _by_name = _snapshot_index(session, tournament_id)
    linked_id = real_rw_id(rw_id)
    linked = by_rw.get(linked_id or "")
    if linked is None:
        raise ValueError("That RW-OS record is not in the current download.")
    row = _ensure_lookup_row(session, tournament_id, player)
    row.manual_match_rw_id = linked_id
    if towel_color_assigned(linked.towel_color):
        row.towel_color = (linked.towel_color or "").strip()
    report_url = (linked.report_url or "").strip()
    if report_url:
        row.report_url = report_url
    row.updated_at = datetime.now(timezone.utc)
    session.add(row)
    session.commit()
    return load_towel_inventory(session, tournament_id, version_id=version_id)


def _merge_verified_towel_colors(imported, fresh_teams: list[dict]) -> None:
    """Write non-blank RW-OS colors onto the stored snapshot. Blank colors are not verified assignments."""
    from app.services.rw_os_import import parse_teams
    from app.services.rw_os_wkw import dump_snapshot_document, load_snapshot_document

    colors: dict[str, str] = {}
    reports: dict[str, str] = {}
    for team in parse_teams(fresh_teams):
        for snapshot_player in (team.player1, team.player2):
            rw_id = real_rw_id(snapshot_player.rw_id)
            color = (snapshot_player.towel_color or "").strip()
            if rw_id and towel_color_assigned(color):
                colors[rw_id] = color
            report_url = (snapshot_player.report_url or "").strip()
            if rw_id and report_url:
                reports[rw_id] = report_url
    document = load_snapshot_document(imported.snapshot_json)
    teams = list(document.get("teams") or [])
    for team in teams:
        if not isinstance(team, dict):
            continue
        for key in ("player1", "player2"):
            snapshot_player = team.get(key)
            if not isinstance(snapshot_player, dict):
                continue
            rw_id = real_rw_id(str(snapshot_player.get("rwId") or snapshot_player.get("rw_id") or ""))
            if rw_id is None or rw_id not in colors:
                continue
            snapshot_player["towelColor"] = colors[rw_id]
            snapshot_player["towel_color"] = colors[rw_id]
            if rw_id in reports:
                snapshot_player["reportUrl"] = reports[rw_id]
                snapshot_player["report_url"] = reports[rw_id]
    connections = document.get("whoKnowsWhoConnections")
    if connections:
        imported.snapshot_json = dump_snapshot_document(teams, who_knows_who_connections=connections)
    else:
        imported.snapshot_json = dump_snapshot_document(teams)


def retry_rwos_towel_matches(
    session: Session,
    tournament_id: int,
    *,
    version_id: Optional[int] = None,
    fetcher=None,
) -> dict[str, object]:
    """Download current RW-OS towel colors and rematch. A failed request leaves stored colors in place."""
    imported = get_latest_import_for_tournament(session, tournament_id)
    sync_ok = True
    sync_message = None
    if imported is None:
        sync_ok = False
        sync_message = "No RW-OS download is stored. Existing towel assignments were kept."
    else:
        try:
            if fetcher is None:
                from app.services.rw_os_client import RwOsClient
                from app.services.rw_os_import import _normalize_rwos_event_payload, import_payload_from_row

                client = RwOsClient()
                payload = _normalize_rwos_event_payload(
                    client.refresh_event(imported.source_tournament_id, import_payload_from_row(imported))
                )
            else:
                payload = fetcher(imported)
            fresh_teams = payload.get("teams") if isinstance(payload, dict) else None
            if not isinstance(fresh_teams, list):
                raise ValueError("RW-OS did not return a team list.")
            _merge_verified_towel_colors(imported, fresh_teams)
            session.add(imported)
            session.commit()
        except Exception:
            session.rollback()
            sync_ok = False
            sync_message = "RW-OS request failed. Existing towel assignments were kept."
    inventory = load_towel_inventory(session, tournament_id, version_id=version_id)
    if not sync_ok:
        inventory["sync"] = {"ok": False, "message": sync_message}
    return inventory
