"""Who may receive a tournament text.

Registration already gives permission for tournament messages. This decision
checks that the number belongs to the player. A verified RW id is enough
even when the team label shows a first name. When RW-OS has no contact to
compare, the cellphone already stored on the team is the number to text.
"""

from __future__ import annotations

import re
from typing import Optional

from app.services.person_names import name_identity, roster_names_match

ELIGIBLE_TEXT_STATUSES = frozenset({"verified", "present"})


def normalize_recipient_phone(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    raw = str(value).strip()
    if not raw or raw in {"—", "-", "N/A", "n/a", "none", "None"}:
        return None
    digits = re.sub(r"[^\d]", "", raw)
    if len(digits) == 10:
        return f"+1{digits}"
    if len(digits) == 11 and digits.startswith("1"):
        return f"+{digits}"
    if len(digits) >= 10 and raw.startswith("+"):
        return f"+{digits}"
    return digits or None


def _identifier(value: Optional[str]) -> str:
    return str(value or "").strip()


def _has_surname(value: Optional[str]) -> bool:
    given, surname = name_identity(value)
    return bool(given and surname)


def _slot_player_accepts_stored_phone(identity_name: str, player_name: Optional[str]) -> bool:
    """The linked player is this slot, so the team cell can be texted."""
    if roster_names_match(identity_name, player_name):
        return True
    slot_given, _slot_last = name_identity(identity_name)
    player_given, player_last = name_identity(player_name)
    return bool(slot_given and player_given and slot_given == player_given and not player_last)


def _surnames_conflict(left: Optional[str], right: Optional[str]) -> bool:
    left_given, left_surname = name_identity(left)
    right_given, right_surname = name_identity(right)
    return bool(
        left_given
        and left_surname
        and right_given
        and right_surname
        and (left_given != right_given or left_surname != right_surname)
    )


def decide_recipient(
    *,
    identity_name: str,
    slot_phone: Optional[str],
    player_name: Optional[str],
    player_phone: Optional[str],
    staff_confirmed: bool,
    rwos_name: Optional[str],
    rwos_phone: Optional[str],
    slot_rw_id: Optional[str],
    rwos_rw_id: Optional[str],
) -> tuple[str, Optional[str], str]:
    """Return status, phone, and reason.

    ``verified`` was confirmed by an RW id or by an unambiguous full name.
    ``present`` is a full-name player phone that RW-OS could not confirm.
    ``conflict`` and ``unverified`` are not texted.
    """
    stored = normalize_recipient_phone(slot_phone)
    confirmed = normalize_recipient_phone(player_phone)
    authoritative = normalize_recipient_phone(rwos_phone)
    slot_id = _identifier(slot_rw_id)
    rwos_id = _identifier(rwos_rw_id)
    id_match = bool(slot_id and rwos_id and slot_id == rwos_id)
    authority = bool(rwos_id or (rwos_name or "").strip() or authoritative)

    if staff_confirmed and confirmed:
        return ("verified", confirmed, "")

    if id_match:
        if _has_surname(player_name) and _surnames_conflict(player_name, rwos_name):
            confirmed = None
        if authoritative:
            if confirmed and confirmed != authoritative:
                return ("conflict", None, "Confirmed player phone does not match the RW-OS number.")
            note = ""
            if stored and stored != authoritative:
                note = "Stored team-slot phone differs from RW-OS and was not used."
            return ("verified", authoritative, note)
        if confirmed and (not stored or stored == confirmed):
            return ("verified", confirmed, "")
        if confirmed and stored and stored != confirmed:
            return ("conflict", None, "Team-slot phone does not match the confirmed player.")
        # The RW id identifies the person. It does not prove that an old slot
        # number still belongs to that person. A previous partner's number
        # stays on the team until a player record or RW-OS confirms it.
        if stored:
            return ("unverified", None, "Stored team-slot phone is not confirmed for this player.")
        return ("unverified", None, "")

    name_linked = bool(authority and rwos_name and roster_names_match(identity_name, rwos_name))
    player_matches = bool(player_name and roster_names_match(identity_name, player_name))
    if authoritative:
        if name_linked:
            if confirmed and confirmed != authoritative:
                return ("conflict", None, "Confirmed player phone does not match the RW-OS number.")
            note = ""
            if stored and stored != authoritative:
                note = "Stored team-slot phone differs from RW-OS and was not used."
            return ("verified", authoritative, note)
        if _surnames_conflict(identity_name, rwos_name) or (
            player_matches and _surnames_conflict(player_name, rwos_name)
        ):
            return ("conflict", None, "RW-OS full name does not match this player.")
        if not (player_matches and confirmed):
            return ("unverified", None, "RW-OS slot phone is not tied to this player by id or full name.")

    if player_matches and confirmed and (not stored or stored == confirmed):
        if authority:
            return ("present", confirmed, "")
        return ("present", confirmed, "")
    if player_matches and confirmed and stored and stored != confirmed:
        return ("conflict", None, "Team-slot phone does not match the confirmed player.")
    if stored and not authority and _slot_player_accepts_stored_phone(identity_name, player_name):
        return ("present", stored, "")
    if stored and not authority:
        return ("unverified", None, "Team-slot phone cannot be verified. RW-OS data is unavailable.")
    if stored:
        return ("unverified", None, "Team-slot phone has no confirmed full name or RW-OS contact.")
    return ("unverified", None, "")


def _split_slot_names(source: Optional[str]) -> tuple[str, str]:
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


def slot_identity_name(team_name: Optional[str], display_name: Optional[str], slot: int) -> str:
    """Full name used for a slot. A surname beats a first-name display label."""
    index = 0 if slot == 1 else 1
    candidates = []
    for source in (team_name, display_name):
        names = _split_slot_names(source)
        if names[index]:
            candidates.append(names[index])
    for name in candidates:
        if roster_names_match(name, name):
            return name
    return candidates[0] if candidates else ""


def _email_key(value: Optional[str]) -> str:
    return (value or "").strip().lower()


def _field(player, name: str):
    keys = getattr(player, "keys", None)
    if callable(keys):
        try:
            if name in keys():
                return player[name]
        except (KeyError, TypeError, IndexError):
            pass
    return getattr(player, name, None)


def _name_matches_player(identity_name: str, player) -> bool:
    if not (identity_name or "").strip():
        return False
    return roster_names_match(identity_name, _field(player, "full_name") or "") or roster_names_match(
        identity_name, _field(player, "display_name") or ""
    )


def select_slot_player(players, identity_name: str, slot_phone: Optional[str], slot_email: Optional[str] = None):
    """The player for this slot, using the same rules as the send path.

    Two players with the same full name are not resolved by that name, a
    phone, or an email. A verified player id has to be supplied by the caller.
    """
    roster = [player for player in players if _field(player, "id") is not None]
    same_name = [player for player in roster if _name_matches_player(identity_name, player)]
    if len(same_name) > 1:
        return None
    wanted_phone = normalize_recipient_phone(slot_phone)
    wanted_email = _email_key(slot_email)

    def confirmed(candidates):
        return [player for player in candidates if _name_matches_player(identity_name, player)]

    if wanted_email:
        email_matches = [player for player in roster if _email_key(_field(player, "email")) == wanted_email]
        named = confirmed(email_matches)
        if len(named) == 1:
            return named[0]
        if email_matches:
            return None
    if wanted_phone:
        phone_matches = [
            player for player in roster if normalize_recipient_phone(_field(player, "phone_e164")) == wanted_phone
        ]
        named = confirmed(phone_matches)
        if len(named) == 1:
            return named[0]
        if phone_matches:
            return None
    if len(same_name) == 1:
        return same_name[0]
    return None
