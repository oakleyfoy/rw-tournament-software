"""Shared player identity resolution.

Pages and sync jobs call this instead of keeping a private name or phone
index. A phone or email can belong to more than one player. The index keeps
every owner. A match is returned only when one player is confirmed.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Optional, Protocol

from app.services.person_names import roster_names_match


class NamedPlayer(Protocol):
    id: Optional[int]
    full_name: str
    display_name: Optional[str]
    phone_e164: Optional[str]
    email: Optional[str]


@dataclass(frozen=True)
class IdentityResolution:
    player_id: Optional[int]
    status: str

    @property
    def needs_review(self) -> bool:
        return self.status in {"ambiguous", "conflict"}


def _same_person(wanted: str, player: NamedPlayer) -> bool:
    return roster_names_match(wanted, player.full_name) or roster_names_match(wanted, player.display_name)


def _contact_key(field: str, raw: object) -> str:
    value = str(raw or "").strip()
    if field == "email":
        return value.lower()
    return value


def index_by_contact(players: Iterable[NamedPlayer], field: str) -> dict[str, list[NamedPlayer]]:
    """Every player who has this phone or email. Nothing is overwritten."""
    grouped: dict[str, list[NamedPlayer]] = {}
    for player in players:
        if player.id is None:
            continue
        key = _contact_key(field, getattr(player, field, None))
        if not key:
            continue
        grouped.setdefault(key, [])
        if all(existing.id != player.id for existing in grouped[key]):
            grouped[key].append(player)
    return grouped


def resolve_player_identity(
    players: Iterable[NamedPlayer],
    *,
    full_name: Optional[str] = None,
    phone: Optional[str] = None,
    email: Optional[str] = None,
    player_id: Optional[int] = None,
) -> IdentityResolution:
    """Pick a player only when the identity is confirmed.

    Order: a verified player id, then one contact owner whose full name
    agrees, then one unambiguous full name. A shared contact that does not
    identify one person is ambiguous. A contact whose owners have a different
    name is a conflict, not a match.
    """
    roster = [player for player in players if player.id is not None]
    if player_id is not None:
        found = [player for player in roster if player.id == player_id]
        if len(found) == 1:
            return IdentityResolution(found[0].id, "matched")
        return IdentityResolution(None, "unmatched")

    wanted = " ".join((full_name or "").split())
    if wanted:
        same_name = [player for player in roster if _same_person(wanted, player)]
        if len(same_name) > 1:
            return IdentityResolution(None, "ambiguous")

    def confirmed(owners: list[NamedPlayer]) -> IdentityResolution | None:
        if not owners:
            return None
        if wanted:
            named = [player for player in owners if _same_person(wanted, player)]
            if len(named) == 1:
                return IdentityResolution(named[0].id, "matched")
            if len(named) > 1:
                return IdentityResolution(None, "ambiguous")
            return IdentityResolution(None, "conflict")
        # A phone or email by itself is not a player id.
        return IdentityResolution(None, "ambiguous")

    if phone:
        decision = confirmed(index_by_contact(roster, "phone_e164").get(phone, []))
        if decision is not None:
            return decision
    if email:
        decision = confirmed(index_by_contact(roster, "email").get(_contact_key("email", email), []))
        if decision is not None:
            return decision
    if wanted:
        named = [player for player in roster if _same_person(wanted, player)]
        if len(named) == 1:
            return IdentityResolution(named[0].id, "matched")
        if len(named) > 1:
            return IdentityResolution(None, "ambiguous")
    return IdentityResolution(None, "unmatched")
