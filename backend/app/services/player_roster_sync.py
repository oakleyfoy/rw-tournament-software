"""
Shared Team-player mutation helpers for tournament texting.

Substitutions are detected from Team name/phone slots. Player/TeamPlayer
links are always synchronized after those writes. Text List members are
never mutated here — that requires an explicit staff roster sync.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable, Optional

from sqlmodel import Session, select

from app.models.event import Event
from app.models.player import Player
from app.models.sms_phone_list import SmsPhoneList, SmsPhoneListMember
from app.models.team import Team
from app.models.team_player import TeamPlayer
from app.services.twilio_service import format_e164


def normalize_player_name(value: Optional[str]) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (value or "").lower()).strip()


def normalize_player_phone(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    raw = str(value).strip()
    if not raw or raw in {"—", "-", "N/A", "n/a", "none", "None"}:
        return None
    try:
        return format_e164(raw)
    except ValueError:
        digits = re.sub(r"\D", "", raw)
        return digits or None


def _names_from_source(source: Optional[str]) -> tuple[str, str]:
    text = (source or "").strip()
    if not text:
        return ("", "")
    if "/" in text:
        parts = [part.strip() for part in text.split("/") if part.strip()]
    elif "&" in text:
        parts = [part.strip() for part in text.split("&") if part.strip()]
    else:
        parts = [text]
    if len(parts) == 1:
        return (parts[0], "")
    return (parts[0], parts[1])


def identity_slot_name(team: Team, slot: int) -> str:
    """Full name used to confirm a slot. A surname beats a first-name display label."""
    from app.services.recipient_decision import slot_identity_name

    return slot_identity_name(getattr(team, "name", None), getattr(team, "display_name", None), slot)


def classify_text_recipient(
    *,
    identity_name: str,
    slot_phone: Optional[str],
    player: Optional[Player],
    rwos_name: Optional[str],
    rwos_phone: Optional[str],
    slot_rw_id: Optional[str] = None,
    rwos_rw_id: Optional[str] = None,
) -> tuple[str, Optional[str], str]:
    """Use the shared recipient decision. An RW id is checked before the label."""
    from app.services.recipient_decision import decide_recipient

    player_name = ""
    player_phone = None
    if player is not None:
        player_name = player.full_name or player.display_name or ""
        player_phone = player.phone_e164
    return decide_recipient(
        identity_name=identity_name,
        slot_phone=slot_phone,
        player_name=player_name,
        player_phone=player_phone,
        staff_confirmed=False,
        rwos_name=rwos_name,
        rwos_phone=rwos_phone,
        slot_rw_id=slot_rw_id,
        rwos_rw_id=rwos_rw_id,
    )


def _team_slot_names(team: Team) -> tuple[str, str]:
    source = (getattr(team, "display_name", None) or "").strip() or (getattr(team, "name", None) or "").strip()
    if not source:
        fallback = f"Team {getattr(team, 'id', 'Unknown')}"
        return (f"{fallback} Player 1", f"{fallback} Player 2")
    if "/" in source:
        parts = [part.strip() for part in source.split("/") if part.strip()]
    elif "&" in source:
        parts = [part.strip() for part in source.split("&") if part.strip()]
    else:
        parts = [source]
    if len(parts) == 1:
        return (parts[0], f"{parts[0]} (P2)")
    return (parts[0], parts[1])


def _team_slot_phone(team: Team, slot: int) -> Optional[str]:
    if slot == 1:
        return normalize_player_phone(getattr(team, "player1_cellphone", None)) or normalize_player_phone(
            getattr(team, "p1_cell", None)
        )
    return normalize_player_phone(getattr(team, "player2_cellphone", None)) or normalize_player_phone(
        getattr(team, "p2_cell", None)
    )


@dataclass(frozen=True)
class TeamSlotSnapshot:
    slot: int
    name: str
    phone: Optional[str]


@dataclass(frozen=True)
class PlayerSubstitution:
    slot: int
    event_name: str
    old_name: str
    new_name: str
    old_phone: Optional[str]
    new_phone: Optional[str]


def normalize_email(value: Optional[str]) -> Optional[str]:
    raw = str(value or "").strip().lower()
    return raw or None


def _team_slot_email(team: Team, slot: int) -> Optional[str]:
    if slot == 1:
        return normalize_email(getattr(team, "player1_email", None)) or normalize_email(getattr(team, "p1_email", None))
    return normalize_email(getattr(team, "player2_email", None)) or normalize_email(getattr(team, "p2_email", None))


def _player_name_key(player: Player) -> str:
    return normalize_player_name(player.display_name) or normalize_player_name(player.full_name)


def player_names_match(slot_name: str, player_name: str) -> bool:
    """Same person. The whole given name has to match, not just the first word."""
    from app.services.person_names import roster_names_match

    return roster_names_match(slot_name, player_name)


def resolve_roster_player_for_slot(
    *,
    players: Iterable[Player],
    links: Iterable[TeamPlayer],
    team_id: int,
    slot_name: str,
    slot_phone: Optional[str],
    slot_email: Optional[str] = None,
) -> Optional[Player]:
    """
    Pick the current person for a team slot.

    Email is the identity key. First-name-only matching is rejected because it
    copied one Heather/Lisa/John phone onto every team with that first name.
    """
    del links, team_id
    from app.services.recipient_decision import select_slot_player

    return select_slot_player(players, slot_name, slot_phone, slot_email)


def restore_team_phones_from_slot_emails(session: Session, tournament_id: int) -> int:
    """Rewrite team phones from Player rows matched by the (uncorrupted) slot email."""
    from app.models.event import Event

    events = session.exec(select(Event).where(Event.tournament_id == tournament_id)).all()
    event_ids = [event.id for event in events if event.id is not None]
    if not event_ids:
        return 0
    teams = session.exec(select(Team).where(Team.event_id.in_(event_ids))).all()  # type: ignore
    players = session.exec(select(Player).where(Player.tournament_id == tournament_id)).all()
    from app.services.player_identity import index_by_contact

    players_by_email = index_by_contact(players, "email")

    restored = 0
    for team in teams:
        names = _team_slot_names(team)
        for slot in (1, 2):
            email = _team_slot_email(team, slot)
            owners = [player for player in players_by_email.get(email or "", []) if player.phone_e164]
            named = [
                player
                for player in owners
                if player_names_match(names[slot - 1], player.full_name or "")
                or player_names_match(names[slot - 1], player.display_name or "")
            ]
            if len(named) != 1:
                continue
            player = named[0]
            current = _team_slot_phone(team, slot)
            if current == player.phone_e164:
                continue
            if slot == 1:
                team.player1_cellphone = player.phone_e164
                team.p1_cell = player.phone_e164
            else:
                team.player2_cellphone = player.phone_e164
                team.p2_cell = player.phone_e164
            session.add(team)
            restored += 1
    return restored


def raw_team_slot_phone(team: Optional[Team], slot: Optional[int]) -> Optional[str]:
    """The cellphone shown on the Teams page for this partner position."""
    if team is None or slot not in (1, 2):
        return None
    raw = team.player1_cellphone or team.p1_cell if slot == 1 else team.player2_cellphone or team.p2_cell
    value = str(raw or "").strip()
    if not value or value in {"—", "-", "N/A", "n/a", "none", "None"}:
        return None
    return value


def slot_for_player_on_team(team: Team, player: Optional[Player], lineup_slot: Optional[int]) -> Optional[int]:
    """Partner position on the registered team. A lineup slot wins. Otherwise email, then the full registered name."""
    if lineup_slot in (1, 2):
        return int(lineup_slot)
    if player is None:
        return None
    names = _team_slot_names(team)
    name_matches: list[int] = []
    for slot in (1, 2):
        email = _team_slot_email(team, slot)
        name_agrees = player_names_match(names[slot - 1], player.full_name or "") or player_names_match(
            names[slot - 1], player.display_name or ""
        )
        if email and normalize_email(player.email) == email and name_agrees:
            return slot
        if name_agrees:
            name_matches.append(slot)
    if len(name_matches) == 1:
        return name_matches[0]
    return None


def authoritative_display_phone(
    team: Optional[Team],
    player: Optional[Player],
    lineup_slot: Optional[int] = None,
) -> Optional[str]:
    """Teams P1/P2 Cell is the tournament contact. The player profile is only a fallback."""
    slot = slot_for_player_on_team(team, player, lineup_slot) if team is not None else None
    team_phone = raw_team_slot_phone(team, slot)
    if team_phone:
        return team_phone
    if player is None:
        return None
    return normalize_player_phone(player.phone_e164)


def authoritative_phone_for_player(
    session: Session,
    tournament_id: int,
    player: Player,
    team_id: Optional[int] = None,
) -> Optional[str]:
    """Phone to text, read from the registered team slot at send time."""
    from app.models.event import Event

    if player.id is None:
        return normalize_player_phone(player.phone_e164)
    events = session.exec(select(Event).where(Event.tournament_id == tournament_id)).all()
    event_ids = [event.id for event in events if event.id is not None]
    teams = (
        session.exec(select(Team).where(Team.event_id.in_(event_ids))).all()  # type: ignore[attr-defined]
        if event_ids
        else []
    )
    team_map = {team.id: team for team in teams if team.id is not None}
    links = session.exec(select(TeamPlayer).where(TeamPlayer.player_id == player.id)).all()
    ordered = sorted(links, key=lambda link: (0 if team_id is not None and link.team_id == team_id else 1, link.lineup_slot or 9, link.id or 0))
    for link in ordered:
        team = team_map.get(link.team_id)
        if team is None:
            continue
        if team_id is not None and link.team_id != team_id:
            continue
        slot = slot_for_player_on_team(team, player, link.lineup_slot)
        phone = _team_slot_phone(team, slot) if slot in (1, 2) else None
        if phone:
            return phone
    if team_id is not None and team_id in team_map:
        slot = slot_for_player_on_team(team_map[team_id], player, None)
        phone = _team_slot_phone(team_map[team_id], slot) if slot in (1, 2) else None
        if phone:
            return phone
    return normalize_player_phone(player.phone_e164)


def confirm_slot_contact(
    session: Session,
    tournament_id: int,
    team: Team,
    slot: int,
    phone: str,
) -> Player:
    """Staff correction. The slot must already have a full name.

    The saved number is written on that player and on the same team slot.
    A different player who only shares a first name is left alone.
    """
    from datetime import datetime, timezone

    from app.services.person_names import roster_names_match

    legal = identity_slot_name(team, slot)
    if not roster_names_match(legal, legal):
        raise ValueError("This slot needs a full name before a phone can be confirmed.")
    normalized = normalize_player_phone(phone)
    if not normalized:
        raise ValueError("Enter a valid phone number.")
    players = list(session.exec(select(Player).where(Player.tournament_id == tournament_id)).all())
    matches = [
        person
        for person in players
        if roster_names_match(legal, person.full_name or "")
        or roster_names_match(legal, person.display_name or "")
    ]
    if len(matches) > 1:
        raise ValueError("More than one player has this full name. Review the roster before confirming a phone.")
    if matches:
        player = matches[0]
    else:
        player = Player(
            tournament_id=tournament_id,
            full_name=legal,
            display_name=legal,
            sms_consent_status="unknown",
        )
        session.add(player)
        session.flush()
    player.phone_e164 = normalized
    if not player.full_name:
        player.full_name = legal
    player.updated_at = datetime.now(timezone.utc)
    session.add(player)
    if slot == 1:
        team.player1_cellphone = normalized
        team.p1_cell = normalized
    else:
        team.player2_cellphone = normalized
        team.p2_cell = normalized
    session.add(team)
    if team.id is not None and player.id is not None:
        existing = session.exec(
            select(TeamPlayer).where(TeamPlayer.team_id == team.id, TeamPlayer.player_id == player.id)
        ).first()
        if existing is None:
            session.add(TeamPlayer(team_id=team.id, player_id=player.id, lineup_slot=slot, role="player"))
        elif existing.lineup_slot != slot:
            existing.lineup_slot = slot
            session.add(existing)
    session.info.pop("sms_roster_bundle", None)
    session.info.pop("sms_rwos_contacts", None)
    return player


def snapshot_team_slots(team: Team) -> list[TeamSlotSnapshot]:
    p1_name, p2_name = _team_slot_names(team)
    return [
        TeamSlotSnapshot(slot=1, name=p1_name, phone=_team_slot_phone(team, 1)),
        TeamSlotSnapshot(slot=2, name=p2_name, phone=_team_slot_phone(team, 2)),
    ]


def detect_slot_substitutions(
    before: Iterable[TeamSlotSnapshot],
    after: Iterable[TeamSlotSnapshot],
    *,
    event_name: str,
) -> list[PlayerSubstitution]:
    before_by_slot = {item.slot: item for item in before}
    substitutions: list[PlayerSubstitution] = []
    for item in after:
        previous = before_by_slot.get(item.slot)
        if previous is None:
            continue
        name_changed = normalize_player_name(previous.name) != normalize_player_name(item.name)
        phone_changed = (previous.phone or "") != (item.phone or "")
        if not name_changed and not phone_changed:
            continue
        substitutions.append(
            PlayerSubstitution(
                slot=item.slot,
                event_name=event_name,
                old_name=previous.name,
                new_name=item.name,
                old_phone=previous.phone,
                new_phone=item.phone,
            )
        )
    return substitutions


PLAYER_SYNC_MUTATION_KEYS = (
    "players_created",
    "players_updated",
    "links_created",
    "links_updated",
    "links_removed",
)


def player_sync_has_changes(stats: dict[str, int]) -> bool:
    return any(int(stats.get(key, 0) or 0) for key in PLAYER_SYNC_MUTATION_KEYS)


def build_player_sync_staff_message(stats: dict[str, int]) -> str:
    slots_checked = int(stats.get("slots_checked", 0) or 0)
    players_created = int(stats.get("players_created", 0) or 0)
    already_correct = int(stats.get("already_correct", 0) or 0)
    links_changed = (
        int(stats.get("links_created", 0) or 0)
        + int(stats.get("links_updated", 0) or 0)
        + int(stats.get("links_removed", 0) or 0)
    )
    player_word = "player" if players_created == 1 else "players"
    link_word = "link" if links_changed == 1 else "links"
    return (
        "Player contacts synchronized\n\n"
        f"{slots_checked} team player slots checked\n"
        f"{links_changed} player {link_word} updated\n"
        f"{players_created} new {player_word} created\n"
        f"{already_correct} already correct\n\n"
        "No text messages were sent."
    )


def sync_player_links_for_tournament(
    session: Session,
    tournament_id: int,
    teams: Optional[list[Team]] = None,
) -> dict[str, int]:
    """Always refresh TeamPlayer → Player from current Team slots."""
    from app.routes.sms import _sync_players_and_team_links_from_team_slots

    restore_team_phones_from_slot_emails(session, tournament_id)
    return _sync_players_and_team_links_from_team_slots(
        session=session,
        tournament_id=tournament_id,
        teams=teams,
    )


def active_tournament_player_ids(session: Session, tournament_id: int) -> set[int]:
    event_ids = [event.id for event in session.exec(select(Event).where(Event.tournament_id == tournament_id)).all()]
    if not event_ids:
        return set()
    team_ids = [
        team.id
        for team in session.exec(select(Team).where(Team.event_id.in_(event_ids))).all()  # type: ignore[arg-type]
        if team.id is not None
    ]
    if not team_ids:
        return set()
    links = session.exec(select(TeamPlayer).where(TeamPlayer.team_id.in_(team_ids))).all()  # type: ignore[arg-type]
    return {link.player_id for link in links if link.player_id is not None}


def current_roster_contacts(session: Session, tournament_id: int) -> list[dict[str, Optional[str]]]:
    events = session.exec(select(Event).where(Event.tournament_id == tournament_id)).all()
    event_map = {event.id: event for event in events if event.id is not None}
    if not event_map:
        return []
    teams = session.exec(select(Team).where(Team.event_id.in_(list(event_map.keys())))).all()  # type: ignore[arg-type]
    contacts: list[dict[str, Optional[str]]] = []
    for team in teams:
        for slot_snap in snapshot_team_slots(team):
            if not slot_snap.phone:
                continue
            event = event_map.get(team.event_id)
            contacts.append(
                {
                    "name": slot_snap.name,
                    "phone": slot_snap.phone,
                    "event_name": event.name if event else None,
                }
            )
    return contacts


def build_substitution_staff_message(
    substitutions: list[PlayerSubstitution],
    *,
    text_list_sync_required: bool = True,
) -> Optional[str]:
    if not substitutions:
        return None
    replacements = [f"{item.new_name} replaced {item.old_name} on {item.event_name}" for item in substitutions]
    if len(replacements) == 1:
        body = f"Player updated\n\n{replacements[0]}.\nTournament SMS contact updated."
    else:
        body = (
            "Player updated\n\n" + " ".join(f"{part}." for part in replacements) + "\nTournament SMS contact updated."
        )
    if text_list_sync_required:
        body += "\n\nText List has not been changed.\nSync the Text List with the current tournament roster if needed."
    return body


def preview_text_list_roster_sync(
    session: Session,
    tournament_id: int,
    phone_list_id: int,
) -> dict:
    phone_list = session.get(SmsPhoneList, phone_list_id)
    if not phone_list or phone_list.tournament_id != tournament_id:
        raise ValueError("Phone list not found")

    members = session.exec(
        select(SmsPhoneListMember)
        .where(SmsPhoneListMember.phone_list_id == phone_list_id)
        .order_by(SmsPhoneListMember.id.asc())
    ).all()
    roster = current_roster_contacts(session, tournament_id)
    roster_by_phone: dict[str, dict] = {}
    shared_contacts: list[dict] = []
    for row in roster:
        phone = row.get("phone")
        if not phone:
            continue
        existing = roster_by_phone.get(phone)
        if existing is None:
            roster_by_phone[phone] = row
            continue
        if existing.get("name") != row.get("name"):
            shared_contacts.append(
                {"phone": phone, "names": [existing.get("name"), row.get("name")], "needs_review": True}
            )
    member_by_phone: dict[str, SmsPhoneListMember] = {}
    for member in members:
        phone = normalize_player_phone(member.phone_number)
        if phone and phone not in member_by_phone:
            member_by_phone[phone] = member

    active_ids = active_tournament_player_ids(session, tournament_id)
    former_phones: set[str] = set()
    players = session.exec(select(Player).where(Player.tournament_id == tournament_id)).all()
    for player in players:
        phone = normalize_player_phone(player.phone_e164)
        if not phone or player.id in active_ids:
            continue
        former_phones.add(phone)

    add_rows = []
    for phone, row in roster_by_phone.items():
        if phone not in member_by_phone:
            add_rows.append({"name": row["name"], "phone": phone, "event_name": row.get("event_name")})

    remove_rows = []
    for phone, member in member_by_phone.items():
        if phone in roster_by_phone:
            continue
        if phone not in former_phones:
            continue
        remove_rows.append(
            {
                "name": member.raw_name or phone,
                "phone": phone,
                "member_id": member.id,
            }
        )

    unchanged_count = len(members) - len(remove_rows)
    return {
        "phone_list_id": phone_list.id,
        "phone_list_name": phone_list.name,
        "add": add_rows,
        "remove": remove_rows,
        "unchanged_count": max(unchanged_count, 0),
        "shared_contacts": shared_contacts,
    }


def apply_text_list_roster_sync(
    session: Session,
    tournament_id: int,
    phone_list_id: int,
) -> dict:
    preview = preview_text_list_roster_sync(session, tournament_id, phone_list_id)
    for row in preview["remove"]:
        member = session.get(SmsPhoneListMember, row["member_id"])
        if member and member.phone_list_id == phone_list_id:
            session.delete(member)
    for row in preview["add"]:
        session.add(
            SmsPhoneListMember(
                phone_list_id=phone_list_id,
                raw_name=row["name"],
                phone_number=row["phone"],
            )
        )
    phone_list = session.get(SmsPhoneList, phone_list_id)
    if phone_list:
        from datetime import datetime, timezone

        phone_list.updated_at = datetime.now(timezone.utc)
        session.add(phone_list)
    session.commit()
    return preview
