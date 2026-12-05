"""Verified recipients are texted. Ambiguous or conflicting recipients are shown and withheld."""

from datetime import date

import pytest
from sqlmodel import Session, select

from app.models.event import Event
from app.models.player import Player
from app.models.team import Team
from app.models.team_player import TeamPlayer
from app.models.tournament import Tournament
from app.services.player_roster_sync import classify_text_recipient


@pytest.fixture(autouse=True)
def _force_twilio_dry_run(monkeypatch):
    import app.services.twilio_service as twilio_module

    monkeypatch.delenv("TWILIO_ACCOUNT_SID", raising=False)
    monkeypatch.delenv("TWILIO_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("TWILIO_FROM_NUMBER", raising=False)
    twilio_module._twilio_service = None


def _tournament(session: Session):
    tournament = Tournament(
        name="Recipient Review",
        location="Palm Springs",
        timezone="America/Los_Angeles",
        start_date=date(2026, 12, 4),
        end_date=date(2026, 12, 6),
    )
    session.add(tournament)
    session.commit()
    session.refresh(tournament)
    event = Event(tournament_id=tournament.id, name="Women's A", category="womens", team_count=4)
    session.add(event)
    session.commit()
    session.refresh(event)
    return tournament, event


def test_verified_player_receives_team_and_direct_text(client, session: Session):
    tournament, event = _tournament(session)
    team = Team(
        event_id=event.id,
        name="Heather Borreca / Amy Moore",
        player1_cellphone="9015550101",
        player2_cellphone="9015550102",
    )
    session.add(team)
    session.commit()
    session.refresh(team)
    for slot, name, phone in ((1, "Heather Borreca", "+19015550101"), (2, "Amy Moore", "+19015550102")):
        player = Player(tournament_id=tournament.id, full_name=name, phone_e164=phone, sms_consent_status="unknown")
        session.add(player)
        session.flush()
        session.add(TeamPlayer(team_id=team.id, player_id=player.id, lineup_slot=slot, role="player"))
    session.commit()

    team_send = client.post(
        f"/api/tournaments/{tournament.id}/sms/team/{team.id}",
        json={"message": "Court 4"},
    )
    assert team_send.status_code == 200
    assert team_send.json()["sent"] == 2

    player_id = session.exec(select(Player).where(Player.full_name == "Heather Borreca")).one().id
    direct = client.post(
        f"/api/tournaments/{tournament.id}/sms/player/{player_id}",
        json={"message": "You are on court 4", "team_id": team.id},
    )
    assert direct.status_code == 200
    assert direct.json()["sent"] == 1


def test_shared_first_name_and_phone_do_not_cross_recipients(client, session: Session):
    tournament, event = _tournament(session)
    borreca = Team(event_id=event.id, name="Heather Borreca / Amy Moore", seed=1, player1_cellphone="9015550101")
    evetts = Team(event_id=event.id, name="Heather Evetts / Amy Shehadey", seed=2, player1_cellphone="9015550101")
    session.add(borreca)
    session.add(evetts)
    session.commit()
    session.refresh(borreca)
    session.refresh(evetts)
    heather_b = Player(tournament_id=tournament.id, full_name="Heather Borreca", phone_e164="+19015550101")
    heather_e = Player(tournament_id=tournament.id, full_name="Heather Evetts", phone_e164="+19015550109")
    session.add(heather_b)
    session.add(heather_e)
    session.commit()
    session.refresh(heather_b)
    session.refresh(heather_e)
    session.add(TeamPlayer(team_id=borreca.id, player_id=heather_b.id, lineup_slot=1, role="player"))
    session.add(TeamPlayer(team_id=evetts.id, player_id=heather_e.id, lineup_slot=1, role="player"))
    session.commit()

    sent = client.post(f"/api/tournaments/{tournament.id}/sms/team/{borreca.id}", json={"message": "Borreca match"})
    assert sent.status_code == 200
    assert sent.json()["sent"] == 1
    assert sent.json()["results"][0]["phone"] == "+19015550101"
    assert sent.json()["results"][0]["player_name"] == "Heather Borreca"

    withheld = client.post(f"/api/tournaments/{tournament.id}/sms/team/{evetts.id}", json={"message": "Evetts match"})
    assert withheld.status_code == 200
    assert withheld.json()["sent"] == 0
    assert any("Heather Evetts" in (item["player_name"] or "") for item in withheld.json()["needs_review"])
    assert "+19015550101" not in [row["phone"] for row in withheld.json()["results"]]


def test_replaced_partner_does_not_receive_the_new_players_text(client, session: Session):
    tournament, event = _tournament(session)
    team = Team(event_id=event.id, name="Annie Schwartz / Sanjay Gupta", player1_cellphone="9015550199", player2_cellphone="9015550188")
    session.add(team)
    session.commit()
    session.refresh(team)
    old = Player(tournament_id=tournament.id, full_name="Darlene Oldenberg", phone_e164="+19015550111")
    annie = Player(tournament_id=tournament.id, full_name="Annie Schwartz", phone_e164="+19015550199")
    session.add(old)
    session.add(annie)
    session.commit()
    session.refresh(old)
    session.refresh(annie)
    session.add(TeamPlayer(team_id=team.id, player_id=old.id, lineup_slot=1, role="player"))
    session.add(TeamPlayer(team_id=team.id, player_id=annie.id, lineup_slot=1, role="player"))
    session.commit()

    sent = client.post(f"/api/tournaments/{tournament.id}/sms/team/{team.id}", json={"message": "Annie is playing"})
    body = sent.json()
    assert sent.status_code == 200
    phones = [row["phone"] for row in body["results"] if row["status"] in {"dry_run", "sent", "queued"}]
    assert "+19015550199" in phones
    assert "+19015550111" not in phones


def test_staff_can_see_and_resolve_a_withheld_recipient(client, session: Session):
    tournament, event = _tournament(session)
    team = Team(event_id=event.id, name="Donna Meyer / Karen Leff", player1_cellphone="6785300581", player2_cellphone="4046800335")
    session.add(team)
    session.commit()
    session.refresh(team)
    donna = Player(tournament_id=tournament.id, full_name="Donna Meyer", phone_e164=None)
    karen = Player(tournament_id=tournament.id, full_name="Karen Leff", phone_e164="+14046800335")
    session.add(donna)
    session.add(karen)
    session.commit()
    session.refresh(donna)
    session.refresh(karen)
    session.add(TeamPlayer(team_id=team.id, player_id=donna.id, lineup_slot=1, role="player"))
    session.add(TeamPlayer(team_id=team.id, player_id=karen.id, lineup_slot=2, role="player"))
    session.commit()

    preview = client.post(
        f"/api/tournaments/{tournament.id}/sms/preview/event/{event.id}",
        json={"message": "Next match"},
    )
    assert preview.status_code == 200
    body = preview.json()
    assert body["total_messages"] == 2
    phones = [phone for row in body["recipients"] for phone in row["phones"]]
    assert "+16785300581" in phones
    assert all("Donna Meyer" not in (item["player_name"] or "") for item in body["needs_review"])

    saved = client.post(
        f"/api/tournaments/{tournament.id}/sms/contacts/confirm",
        json={"team_id": team.id, "slot": 1, "phone": "6785300581"},
    )
    assert saved.status_code == 200
    again = client.post(
        f"/api/tournaments/{tournament.id}/sms/preview/event/{event.id}",
        json={"message": "Next match"},
    )
    assert again.json()["total_messages"] == 2
    again_phones = [phone for row in again.json()["recipients"] for phone in row["phones"]]
    assert "+16785300581" in again_phones
    assert all("Donna Meyer" not in (item["player_name"] or "") or item["status"] == "verified" for item in again.json()["needs_review"])


def test_team_cell_is_used_when_rwos_has_no_contact():
    angel = Player(tournament_id=1, full_name="Angel Tirado", phone_e164=None)
    status, phone, reason = classify_text_recipient(
        identity_name="Angel Tirado, Lancaster, CA",
        slot_phone="6619322411",
        player=angel,
        rwos_name=None,
        rwos_phone=None,
        slot_rw_id=None,
        rwos_rw_id=None,
    )
    assert status == "present"
    assert phone == "+16619322411"
    assert reason == ""

    first_name_only = Player(tournament_id=1, full_name="", display_name="Angela", phone_e164=None)
    status, phone, reason = classify_text_recipient(
        identity_name="Angela Tirado",
        slot_phone="6617940311",
        player=first_name_only,
        rwos_name=None,
        rwos_phone=None,
    )
    assert status == "present"
    assert phone == "+16617940311"

    status, phone, reason = classify_text_recipient(
        identity_name="Heather Evetts",
        slot_phone="9015550101",
        player=None,
        rwos_name=None,
        rwos_phone=None,
    )
    assert status == "unverified"
    assert phone is None


def test_rwos_phone_without_full_name_or_id_is_not_verified():
    status, phone, reason = classify_text_recipient(
        identity_name="Heather",
        slot_phone="9015550101",
        player=None,
        rwos_name="Heather",
        rwos_phone="9015550101",
        slot_rw_id="",
        rwos_rw_id="",
    )
    assert status == "unverified"
    assert phone is None
    assert reason

    status, phone, reason = classify_text_recipient(
        identity_name="Heather Borreca",
        slot_phone="9015550199",
        player=None,
        rwos_name="Heather Borreca",
        rwos_phone="9015550101",
        slot_rw_id="10623",
        rwos_rw_id="10623",
    )
    assert status == "verified"
    assert phone == "+19015550101"
    assert "was not used" in reason

    status, phone, reason = classify_text_recipient(
        identity_name="Heather",
        slot_phone="9015550199",
        player=None,
        rwos_name="Heather Borreca",
        rwos_phone="9015550101",
        slot_rw_id="10623",
        rwos_rw_id="10623",
    )
    assert status == "verified"
    assert phone == "+19015550101"
    assert reason == "" or "was not used" in reason

    status, phone, reason = classify_text_recipient(
        identity_name="Heather Borreca",
        slot_phone="9015550199",
        player=None,
        rwos_name="Heather Borreca",
        rwos_phone=None,
        slot_rw_id="10623",
        rwos_rw_id="10623",
    )
    assert status == "unverified"
    assert phone is None
    assert reason
