"""Confirm a team-slot phone the same way staff do in the text window."""

from sqlmodel import Session

from app.models.team import Team
from app.services.person_names import roster_names_match
from app.services.player_roster_sync import confirm_slot_contact, identity_slot_name, normalize_player_phone


def confirm_filled_slots(session: Session, tournament_id: int, teams: list[Team]) -> None:
    for team in teams:
        for slot in (1, 2):
            raw = team.player1_cellphone or team.p1_cell if slot == 1 else team.player2_cellphone or team.p2_cell
            legal = identity_slot_name(team, slot)
            if not normalize_player_phone(raw) or not roster_names_match(legal, legal):
                continue
            confirm_slot_contact(session, tournament_id, team, slot, raw)
    session.commit()
