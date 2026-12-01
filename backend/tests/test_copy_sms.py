"""Tournament copies use the same SMS switches as a live event.

The provider is a mock. These tests never call Twilio.
"""

from datetime import date, datetime, time, timezone

from sqlmodel import Session, select

from app.models.event import Event
from app.models.match import Match
from app.models.match_assignment import MatchAssignment
from app.models.player import Player
from app.models.team_player import TeamPlayer
from app.models.schedule_slot import ScheduleSlot
from app.models.schedule_version import ScheduleVersion
from app.models.sms_log import SmsLog
from app.models.sms_template import SmsTemplate
from app.models.team import Team
from app.models.tournament import Tournament
from app.models.tournament_sms_settings import TournamentSmsSettings
from app.services.dashboard_progression import send_resolved_next_texts
from tests.sms_contacts import confirm_filled_slots

PLAYER_A = "9013593035"
PLAYER_B = "5553334444"
REDIRECT = "+19703092022"


def _mock_provider(monkeypatch):
    captured: list[tuple[str, str]] = []

    class _CaptureTwilio:
        is_configured = True
        from_number = "+15550001111"

        def send_sms(self, to: str, body: str, *, status_callback_url=None):
            captured.append((to, body))
            return {"sid": f"SM{len(captured)}", "status": "sent", "error": None}

    monkeypatch.delenv("TWILIO_ACCOUNT_SID", raising=False)
    monkeypatch.delenv("TWILIO_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("TWILIO_FROM_NUMBER", raising=False)
    monkeypatch.setattr("app.routes.sms.get_twilio_service", lambda: _CaptureTwilio())
    return captured


def _tournament(session: Session, name: str, *, source_id: int | None = None) -> tuple[Tournament, ScheduleVersion, Event]:
    tournament = Tournament(
        name=name,
        location="Palm Springs",
        timezone="America/Chicago",
        start_date=date(2026, 12, 4),
        end_date=date(2026, 12, 6),
        duplicated_from_tournament_id=source_id,
        desk_management_mode="checkin_management",
    )
    session.add(tournament)
    session.flush()
    version = ScheduleVersion(tournament_id=tournament.id, version_number=1, status="draft")
    session.add(version)
    session.flush()
    event = Event(tournament_id=tournament.id, category="mixed", name="Mixed A", team_count=2)
    session.add(event)
    session.flush()
    return tournament, version, event


def _team(session: Session, event: Event, name: str, cell: str, seed: int) -> Team:
    team = Team(event_id=event.id, name=name, display_name=name, seed=seed, p1_cell=cell)
    session.add(team)
    session.flush()
    return team


def _assign(session: Session, tournament: Tournament, version: ScheduleVersion, event: Event, teams: tuple[Team, Team], start: time, code: str, status: str = "SCHEDULED") -> Match:
    slot = ScheduleSlot(
        tournament_id=tournament.id,
        schedule_version_id=version.id,
        day_date=date(2026, 12, 4),
        start_time=start,
        end_time=time(start.hour + 1, 0),
        court_number=4,
        court_label="4",
        block_minutes=60,
        is_active=True,
    )
    session.add(slot)
    session.flush()
    match = Match(
        tournament_id=tournament.id,
        event_id=event.id,
        schedule_version_id=version.id,
        match_code=code,
        match_type="WF",
        round_number=1,
        round_index=1,
        sequence_in_round=1,
        duration_minutes=60,
        team_a_id=teams[0].id,
        team_b_id=teams[1].id,
        placeholder_side_a="A",
        placeholder_side_b="B",
        runtime_status=status,
    )
    session.add(match)
    session.flush()
    session.add(MatchAssignment(schedule_version_id=version.id, match_id=match.id, slot_id=slot.id, assigned_by="MANUAL"))
    session.flush()
    return match


def test_new_copy_starts_texting_off_and_redirect_on_without_changing_the_source(client, session: Session):
    source, _, _ = _tournament(session, "Palm Springs 2026")
    session.add(
        TournamentSmsSettings(
            tournament_id=source.id,
            texts_enabled=True,
            delivery_mode="live",
            test_mode=False,
            redirect_phone=REDIRECT,
            auto_first_match=True,
            auto_post_match_next=True,
            player_contacts_only=True,
        )
    )
    session.add(
        SmsTemplate(
            tournament_id=source.id,
            message_type="checkin_post_match_next",
            template_body="Palm custom next at {time}",
            is_active=True,
        )
    )
    session.commit()
    source_updated = session.get(TournamentSmsSettings, session.exec(
        select(TournamentSmsSettings).where(TournamentSmsSettings.tournament_id == source.id)
    ).one().id).updated_at

    resp = client.post(f"/api/tournaments/{source.id}/duplicate")
    assert resp.status_code == 201
    copy_id = resp.json()["id"]

    session.expire_all()
    source_settings = session.exec(
        select(TournamentSmsSettings).where(TournamentSmsSettings.tournament_id == source.id)
    ).one()
    assert source_settings.texts_enabled is True
    assert source_settings.delivery_mode == "live"
    assert source_settings.redirect_phone == REDIRECT
    assert source_settings.auto_first_match is True
    assert source_settings.updated_at == source_updated
    source_template = session.exec(
        select(SmsTemplate).where(SmsTemplate.tournament_id == source.id)
    ).one()
    assert source_template.template_body == "Palm custom next at {time}"

    copy_settings = session.exec(
        select(TournamentSmsSettings).where(TournamentSmsSettings.tournament_id == copy_id)
    ).one()
    assert copy_settings.id != source_settings.id
    assert copy_settings.texts_enabled is False
    assert copy_settings.delivery_mode == "redirect"
    assert copy_settings.test_mode is False
    assert copy_settings.redirect_phone == REDIRECT
    copy_template = session.exec(
        select(SmsTemplate).where(SmsTemplate.tournament_id == copy_id, SmsTemplate.message_type == "checkin_post_match_next")
    ).one()
    assert copy_template.template_body == "Palm custom next at {time}"
    assert copy_template.id != source_template.id


def test_existing_copy_redirects_scheduled_time_and_never_dials_players(session: Session, monkeypatch):
    """An already-duplicated copy sends through its own settings. No second duplicate."""
    source, _, _ = _tournament(session, "Palm Springs 2026")
    session.add(
        TournamentSmsSettings(
            tournament_id=source.id,
            texts_enabled=True,
            delivery_mode="live",
            redirect_phone=REDIRECT,
            auto_post_match_next=True,
        )
    )
    copy, version, event = _tournament(session, "Palm Springs 2026 (Copy)", source_id=source.id)
    session.add(
        TournamentSmsSettings(
            tournament_id=copy.id,
            texts_enabled=False,
            delivery_mode="redirect",
            test_mode=False,
            redirect_phone=REDIRECT,
            auto_checkin_post_match_next=True,
        )
    )
    session.add(
        SmsTemplate(
            tournament_id=copy.id,
            message_type="checkin_post_match_next",
            template_body="{team_name}: next is {time} on court {court}.",
            is_active=True,
            updated_at=datetime(2026, 11, 1, tzinfo=timezone.utc),
        )
    )
    home = _team(session, event, "Amy Holly / Pat Lee", PLAYER_A, 1)
    away = _team(session, event, "Dee Dee Worley / Mike Smith", PLAYER_B, 2)
    noon = _assign(session, copy, version, event, (home, away), time(12, 0), "NOON")
    session.commit()
    confirm_filled_slots(session, copy.id, [home, away])

    captured = _mock_provider(monkeypatch)
    send_resolved_next_texts(session, copy, version.id, [noon.id])
    session.commit()
    assert captured == []
    assert session.exec(select(SmsLog).where(SmsLog.tournament_id == copy.id)).all() == []

    settings = session.exec(
        select(TournamentSmsSettings).where(TournamentSmsSettings.tournament_id == copy.id)
    ).one()
    settings.texts_enabled = True
    session.add(settings)
    session.commit()

    send_resolved_next_texts(session, copy, version.id, [noon.id])
    session.commit()

    player_numbers = {"+19013593035", "+15553334444"}
    assert captured
    assert {phone for phone, _body in captured} == {REDIRECT}
    assert player_numbers.isdisjoint({phone for phone, _body in captured})
    assert all("12:00 PM" in body for _phone, body in captured)
    logs = session.exec(select(SmsLog).where(SmsLog.tournament_id == copy.id)).all()
    assert logs
    assert {log.phone_number for log in logs} == {REDIRECT}
    assert {log.intended_phone_number for log in logs} == player_numbers
    assert all(log.status == "sent_redirect" for log in logs)
    assert session.exec(select(SmsLog).where(SmsLog.tournament_id == source.id)).all() == []

    source_settings = session.exec(
        select(TournamentSmsSettings).where(TournamentSmsSettings.tournament_id == source.id)
    ).one()
    assert source_settings.texts_enabled is True
    assert source_settings.delivery_mode == "live"


def test_copy_manual_text_follows_redirect_and_settings_stay_independent(client, session: Session, monkeypatch):
    source, _, source_event = _tournament(session, "Palm Springs 2026")
    session.add(
        TournamentSmsSettings(
            tournament_id=source.id,
            texts_enabled=True,
            delivery_mode="live",
            redirect_phone="+15555550100",
        )
    )
    source_team = _team(session, source_event, "Amy Holly / Pat Lee", PLAYER_A, 1)
    copy, _, event = _tournament(session, "Palm Springs 2026 (Copy)", source_id=source.id)
    session.add(
        TournamentSmsSettings(
            tournament_id=copy.id,
            texts_enabled=True,
            delivery_mode="redirect",
            test_mode=False,
            redirect_phone=REDIRECT,
        )
    )
    copy_team = _team(session, event, "Amy Holly / Pat Lee", PLAYER_A, 1)
    session.commit()
    confirm_filled_slots(session, source.id, [source_team])
    confirm_filled_slots(session, copy.id, [copy_team])
    link = session.exec(select(TeamPlayer).where(TeamPlayer.team_id == copy_team.id)).one()
    player = session.get(Player, link.player_id)
    assert player is not None

    captured = _mock_provider(monkeypatch)
    sent = client.post(
        f"/api/tournaments/{copy.id}/sms/player/{player.id}",
        json={"message": "Manual copy text", "team_id": copy_team.id},
    )
    assert sent.status_code == 200
    body = sent.json()
    assert body["sent"] == 1
    assert body["redirected"] == 1
    assert captured == [(REDIRECT, captured[0][1])]
    assert "+19013593035" not in captured[0][0]
    assert "intended +19013593035" in captured[0][1]

    changed = client.patch(
        f"/api/tournaments/{copy.id}/sms/settings",
        json={"texts_enabled": False, "redirect_phone": "9703092022", "auto_post_match_next": True},
    )
    assert changed.status_code == 200
    session.expire_all()
    source_settings = session.exec(
        select(TournamentSmsSettings).where(TournamentSmsSettings.tournament_id == source.id)
    ).one()
    assert source_settings.texts_enabled is True
    assert source_settings.delivery_mode == "live"
    assert source_settings.redirect_phone == "+15555550100"
    assert source_settings.auto_post_match_next is False
    copy_settings = session.exec(
        select(TournamentSmsSettings).where(TournamentSmsSettings.tournament_id == copy.id)
    ).one()
    assert copy_settings.texts_enabled is False
    assert copy_settings.delivery_mode == "redirect"

    captured.clear()
    blocked = client.post(
        f"/api/tournaments/{copy.id}/sms/player/{player.id}",
        json={"message": "Should not leave the building", "team_id": copy_team.id},
    )
    assert blocked.status_code == 200
    assert blocked.json()["sent"] == 0
    assert captured == []


def test_opening_sms_settings_does_not_rewrite_templates_or_settings(client, session: Session):
    copy, _, _ = _tournament(session, "Palm Springs 2026 (Copy)", source_id=18)
    stamped = datetime(2026, 10, 2, 15, 0)
    session.add(
        TournamentSmsSettings(
            tournament_id=copy.id,
            texts_enabled=False,
            delivery_mode="redirect",
            test_mode=False,
            redirect_phone=REDIRECT,
            auto_checkin_post_match_next=True,
            updated_at=stamped,
        )
    )
    session.add(
        SmsTemplate(
            tournament_id=copy.id,
            message_type="checkin_post_match_next",
            template_body="Leave this template alone {time}",
            is_active=False,
            updated_at=stamped,
        )
    )
    session.commit()
    before_templates = session.exec(select(SmsTemplate).where(SmsTemplate.tournament_id == copy.id)).all()
    before_count = len(before_templates)

    settings_resp = client.get(f"/api/tournaments/{copy.id}/sms/settings")
    templates_resp = client.get(f"/api/tournaments/{copy.id}/sms/templates")
    assert settings_resp.status_code == 200
    assert templates_resp.status_code == 200
    assert settings_resp.json()["texts_enabled"] is False
    assert settings_resp.json()["delivery_mode"] == "redirect"
    assert settings_resp.json()["redirect_phone"] == REDIRECT

    session.expire_all()
    settings = session.exec(
        select(TournamentSmsSettings).where(TournamentSmsSettings.tournament_id == copy.id)
    ).one()
    templates = session.exec(select(SmsTemplate).where(SmsTemplate.tournament_id == copy.id)).all()
    assert settings.texts_enabled is False
    assert settings.delivery_mode == "redirect"
    assert settings.redirect_phone == REDIRECT
    assert settings.auto_checkin_post_match_next is True
    assert settings.updated_at == stamped
    assert len(templates) == before_count
    stored = next(row for row in templates if row.message_type == "checkin_post_match_next")
    assert stored.template_body == "Leave this template alone {time}"
    assert stored.is_active is False
    assert stored.updated_at == stamped


def test_copy_finalize_sms_uses_the_scheduled_match_time(client, session: Session, monkeypatch):
    copy, version, event = _tournament(session, "Palm Springs 2026 (Copy)", source_id=18)
    session.add(
        TournamentSmsSettings(
            tournament_id=copy.id,
            texts_enabled=True,
            delivery_mode="redirect",
            test_mode=False,
            redirect_phone=REDIRECT,
            auto_checkin_post_match_next=False,
        )
    )
    home = _team(session, event, "Amy Holly / Pat Lee", PLAYER_A, 1)
    away = _team(session, event, "Dee Dee Worley / Mike Smith", PLAYER_B, 2)
    early = _assign(session, copy, version, event, (home, away), time(9, 0), "EARLY", status="FINAL")
    _assign(session, copy, version, event, (home, away), time(12, 0), "NOON")
    session.commit()
    confirm_filled_slots(session, copy.id, [home, away])

    captured = _mock_provider(monkeypatch)
    resp = client.post(
        f"/api/desk/tournaments/{copy.id}/matches/{early.id}/finalize-sms",
        json={"version_id": version.id},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["sent"] >= 1
    assert data["redirected"] == data["sent"]
    assert {phone for phone, _body in captured} == {REDIRECT}
    assert all("12:00 PM" in body for _phone, body in captured)
    assert all("+19013593035" != phone and "+15553334444" != phone for phone, _body in captured)
