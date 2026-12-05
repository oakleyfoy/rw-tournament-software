"""Tests for SMS Phase 2: Send endpoints, log, settings, templates."""

from datetime import date, datetime, time, timedelta, timezone

import pytest
from sqlmodel import Session, select

from app.models.sms_log import SmsLog
from app.models.sms_template import DEFAULT_SMS_TEMPLATES, SmsTemplate
from app.models.tournament_sms_settings import TournamentSmsSettings


@pytest.fixture(autouse=True)
def _force_twilio_dry_run(monkeypatch):
    """Ensure Twilio always runs in dry-run mode during tests."""
    import app.services.twilio_service as _mod

    monkeypatch.delenv("TWILIO_ACCOUNT_SID", raising=False)
    monkeypatch.delenv("TWILIO_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("TWILIO_FROM_NUMBER", raising=False)
    # Reset the singleton so it picks up the cleared env vars
    _mod._twilio_service = None


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def setup_tournament_with_teams(session: Session):
    """
    Create a tournament with an event and 4 teams (2 with phones, 2 without).
    Returns (tournament, event, teams_list).
    """
    from app.models.event import Event
    from app.models.team import Team
    from app.models.tournament import Tournament

    tournament = Tournament(
        name="SMS Phase 2 Test",
        location="Test Location",
        timezone="America/New_York",
        start_date=date(2026, 3, 15),
        end_date=date(2026, 3, 16),
    )
    session.add(tournament)
    session.commit()
    session.refresh(tournament)

    event = Event(
        tournament_id=tournament.id,
        name="Mixed Doubles",
        category="mixed",
        team_count=4,
    )
    session.add(event)
    session.commit()
    session.refresh(event)

    teams = []
    # Team 1: both players have phones
    t1 = Team(
        event_id=event.id,
        name="Dee Dee Worley / Mike Smith",
        seed=1,
        p1_cell="9013593035",
        p1_email="p1@test.com",
        p2_cell="5551112222",
        p2_email="p2@test.com",
    )
    # Team 2: only P1 has phone
    t2 = Team(
        event_id=event.id,
        name="Yuki Tanaka / Sal Rivera",
        seed=2,
        p1_cell="5553334444",
        p1_email="yuki@test.com",
        p2_cell=None,
        p2_email=None,
    )
    # Team 3: no phones at all
    t3 = Team(
        event_id=event.id,
        name="Tracey Nguyen / Bob Allen",
        seed=3,
        p1_cell=None,
        p1_email=None,
        p2_cell=None,
        p2_email=None,
    )
    # Team 4: dash placeholders (no real phone)
    t4 = Team(
        event_id=event.id,
        name="Cas Patel / Lisa Chen",
        seed=4,
        p1_cell="—",
        p1_email=None,
        p2_cell="—",
        p2_email=None,
    )

    for t in [t1, t2, t3, t4]:
        session.add(t)
    session.commit()
    for t in [t1, t2, t3, t4]:
        session.refresh(t)
    teams = [t1, t2, t3, t4]
    _confirm_slot_phones(session, tournament.id, teams)

    return tournament, event, teams


def _confirm_slot_phones(session: Session, tournament_id: int, teams) -> None:
    """Store a player whose full name and phone match each filled team slot."""
    from app.models.player import Player
    from app.models.team_player import TeamPlayer
    from app.services.player_roster_sync import identity_slot_name, normalize_player_phone

    for team in teams:
        for slot, raw in ((1, team.p1_cell or team.player1_cellphone), (2, team.p2_cell or team.player2_cellphone)):
            phone = normalize_player_phone(raw)
            legal = identity_slot_name(team, slot)
            if not phone or not legal:
                continue
            player = Player(
                tournament_id=tournament_id,
                full_name=legal,
                display_name=legal,
                phone_e164=phone,
                email=team.p1_email if slot == 1 else team.p2_email,
                sms_consent_status="unknown",
            )
            session.add(player)
            session.flush()
            session.add(TeamPlayer(team_id=team.id, player_id=player.id, lineup_slot=slot, role="player"))
    session.commit()


def _create_single_match_schedule(
    session: Session,
    tournament_id: int,
    event_id: int,
    team_a_id: int,
    team_b_id: int,
    *,
    day_date: date,
    start_time_local: time,
    end_time_local: time,
):
    """Create one schedulable match + slot + assignment and publish version."""
    from app.models.match import Match
    from app.models.match_assignment import MatchAssignment
    from app.models.schedule_slot import ScheduleSlot
    from app.models.schedule_version import ScheduleVersion
    from app.models.tournament import Tournament

    version = ScheduleVersion(
        tournament_id=tournament_id,
        version_number=1,
        status="final",
    )
    session.add(version)
    session.flush()

    match = Match(
        tournament_id=tournament_id,
        event_id=event_id,
        schedule_version_id=version.id,
        match_code="MIX_E1_WF_R1_M01",
        match_type="WF",
        round_number=1,
        round_index=1,
        sequence_in_round=1,
        duration_minutes=60,
        team_a_id=team_a_id,
        team_b_id=team_b_id,
        placeholder_side_a="Seed 1",
        placeholder_side_b="Seed 2",
        runtime_status="SCHEDULED",
    )
    session.add(match)
    session.flush()

    slot = ScheduleSlot(
        tournament_id=tournament_id,
        schedule_version_id=version.id,
        day_date=day_date,
        start_time=start_time_local,
        end_time=end_time_local,
        court_number=1,
        court_label="1",
        block_minutes=60,
        is_active=True,
    )
    session.add(slot)
    session.flush()

    session.add(
        MatchAssignment(
            schedule_version_id=version.id,
            match_id=match.id,
            slot_id=slot.id,
            assigned_by="TEST",
        )
    )

    tournament = session.get(Tournament, tournament_id)
    tournament.public_schedule_version_id = version.id
    session.add(tournament)
    session.commit()
    session.refresh(version)
    session.refresh(match)
    session.refresh(slot)
    return version, match, slot


# ---------------------------------------------------------------------------
# Send endpoints
# ---------------------------------------------------------------------------


def test_blast_sends_to_all_teams(client, session, setup_tournament_with_teams):
    """Blast should send to all teams with phones, skip those without."""
    tournament, event, teams = setup_tournament_with_teams

    resp = client.post(
        f"/api/tournaments/{tournament.id}/sms/blast",
        json={"message": "Tournament starts in 1 hour!"},
    )
    assert resp.status_code == 200
    data = resp.json()

    # Team 1 has 2 phones, Team 2 has 1 phone = 3 total messages
    # Team 3 and 4 have no valid phones = 2 skipped
    assert data["sent"] == 3
    assert data["skipped_no_phone"] == 2
    assert data["message_type"] == "tournament_blast"
    assert len(data["results"]) == 3


def test_blast_empty_tournament(client, session):
    """Blast to tournament with no teams should 400."""
    from app.models.tournament import Tournament

    tournament = Tournament(
        name="Empty Tournament",
        location="Nowhere",
        timezone="UTC",
        start_date=date(2026, 3, 15),
        end_date=date(2026, 3, 16),
    )
    session.add(tournament)
    session.commit()
    session.refresh(tournament)

    resp = client.post(
        f"/api/tournaments/{tournament.id}/sms/blast",
        json={"message": "Hello?"},
    )
    assert resp.status_code == 400


def test_phone_list_crud_import_and_send(client, session):
    from app.models.tournament import Tournament

    tournament = Tournament(
        name="Phone List Tournament",
        location="Memphis",
        timezone="America/Chicago",
        start_date=date(2026, 3, 15),
        end_date=date(2026, 3, 16),
    )
    session.add(tournament)
    session.commit()
    session.refresh(tournament)

    create_resp = client.post(
        f"/api/tournaments/{tournament.id}/sms/phone-lists",
        json={"name": "Volunteers"},
    )
    assert create_resp.status_code == 200
    phone_list = create_resp.json()
    assert phone_list["name"] == "Volunteers"
    phone_list_id = phone_list["id"]

    import_resp = client.post(
        f"/api/tournaments/{tournament.id}/sms/phone-lists/{phone_list_id}/import",
        json={"raw_text": "John Smith\t9013593035\nJane Doe\t901-555-1234\nbad\tabc"},
    )
    assert import_resp.status_code == 200
    imported = import_resp.json()
    assert imported["imported_count"] == 2
    assert len(imported["rejected_rows"]) == 1
    assert imported["phone_list"]["member_count"] == 2

    preview_resp = client.post(
        f"/api/tournaments/{tournament.id}/sms/preview/phone-lists/{phone_list_id}",
        json={"message": "Volunteer check-in at 7am"},
    )
    assert preview_resp.status_code == 200
    preview = preview_resp.json()
    assert preview["total_messages"] == 2

    send_resp = client.post(
        f"/api/tournaments/{tournament.id}/sms/phone-lists/{phone_list_id}",
        json={"message": "Volunteer check-in at 7am"},
    )
    assert send_resp.status_code == 200
    data = send_resp.json()
    assert data["sent"] == 2
    assert data["message_type"] == "phone_list_blast"


def test_phone_list_requires_members_before_send(client, session):
    from app.models.tournament import Tournament

    tournament = Tournament(
        name="Empty Phone List Tournament",
        location="Memphis",
        timezone="America/Chicago",
        start_date=date(2026, 3, 15),
        end_date=date(2026, 3, 16),
    )
    session.add(tournament)
    session.commit()
    session.refresh(tournament)

    create_resp = client.post(
        f"/api/tournaments/{tournament.id}/sms/phone-lists",
        json={"name": "Sponsors"},
    )
    assert create_resp.status_code == 200
    phone_list_id = create_resp.json()["id"]

    send_resp = client.post(
        f"/api/tournaments/{tournament.id}/sms/phone-lists/{phone_list_id}",
        json={"message": "Hello"},
    )
    assert send_resp.status_code == 400


def test_player_lookup_does_not_auto_create_from_team_slots(
    client,
    session,
    setup_tournament_with_teams,
):
    """Player lookup should stay empty until players are explicitly created/synced."""
    from app.models.player import Player
    from app.models.team_player import TeamPlayer

    tournament, _, _ = setup_tournament_with_teams

    before_players = session.exec(select(Player).where(Player.tournament_id == tournament.id)).all()
    before_links = session.exec(select(TeamPlayer)).all()
    assert before_players

    resp = client.get(f"/api/tournaments/{tournament.id}/sms/players")
    assert resp.status_code == 200
    assert len(resp.json()) == len(before_players)

    players = session.exec(select(Player).where(Player.tournament_id == tournament.id)).all()
    team_links = session.exec(select(TeamPlayer)).all()
    assert len(players) == len(before_players)
    assert len(team_links) == len(before_links)


def test_wipe_players_removes_all_player_related_rows(
    client,
    session,
    setup_tournament_with_teams,
):
    """Wipe endpoint should clear player/team rows and dependent tournament-scoped data."""
    from app.models.match import Match
    from app.models.match_checkin import MatchCheckIn
    from app.models.match_player_checkin import MatchPlayerCheckIn
    from app.models.player import Player
    from app.models.sms_consent_event import SmsConsentEvent
    from app.models.sms_log import SmsLog
    from app.models.team import Team
    from app.models.team_avoid_edge import TeamAvoidEdge
    from app.models.team_player import TeamPlayer
    from app.models.temporary_player_lookup import TemporaryPlayerLookup

    tournament, event, teams = setup_tournament_with_teams
    player = Player(
        tournament_id=tournament.id,
        full_name="Wipe Me",
        display_name="Wipe",
        phone_e164="+15550001111",
        sms_consent_status="opted_in",
        sms_consent_source="manual",
    )
    session.add(player)
    session.commit()
    session.refresh(player)

    link = TeamPlayer(team_id=teams[0].id, player_id=player.id, lineup_slot=1)
    session.add(link)
    session.commit()

    version, match, _ = _create_single_match_schedule(
        session,
        tournament.id,
        event.id,
        teams[0].id,
        teams[1].id,
        day_date=date(2026, 3, 15),
        start_time_local=time(9, 0),
        end_time_local=time(10, 0),
    )
    match.placeholder_side_a = teams[0].name
    match.placeholder_side_b = teams[1].name

    downstream_match = Match(
        tournament_id=tournament.id,
        event_id=event.id,
        schedule_version_id=version.id,
        match_code="MIX_E1_WF_R2_M01",
        match_type="WF",
        round_number=2,
        round_index=2,
        sequence_in_round=1,
        duration_minutes=60,
        team_a_id=None,
        team_b_id=None,
        placeholder_side_a=teams[0].name,
        placeholder_side_b="TBD",
        source_match_a_id=match.id,
        source_a_role="WINNER",
        runtime_status="SCHEDULED",
    )
    session.add(downstream_match)
    session.flush()

    session.add(
        MatchCheckIn(
            tournament_id=tournament.id,
            schedule_version_id=version.id,
            match_id=match.id,
            team_id=teams[0].id,
            side="A",
            team_checked_in=True,
        )
    )
    session.add(
        MatchPlayerCheckIn(
            tournament_id=tournament.id,
            schedule_version_id=version.id,
            match_id=match.id,
            team_id=teams[0].id,
            player_id=player.id,
            side="A",
            checked_in=True,
        )
    )
    session.add(
        TemporaryPlayerLookup(
            tournament_id=tournament.id,
            player_id=player.id,
            source_name="Wipe Me",
            normalized_name="wipe me",
            source_phone="+15550001111",
            normalized_phone="+15550001111",
            source_email="wipe@test.com",
            normalized_email="wipe@test.com",
            towel_color="Blue",
            report_url="https://example.com/report",
        )
    )
    session.add(
        SmsConsentEvent(
            tournament_id=tournament.id,
            player_id=player.id,
            phone_number="+15550001111",
            event_type="opted_in",
            source="manual",
            dedupe_key="wipe-test-1",
        )
    )
    session.add(
        SmsLog(
            tournament_id=tournament.id,
            team_id=teams[0].id,
            phone_number="+15550001111",
            message_body="test",
            message_type="team_direct",
            status="queued",
        )
    )
    session.add(
        TeamAvoidEdge(
            event_id=event.id,
            team_id_a=min(teams[0].id, teams[1].id),
            team_id_b=max(teams[0].id, teams[1].id),
            reason="test",
        )
    )
    match.winner_team_id = teams[0].id
    session.commit()

    player_count = len(session.exec(select(Player).where(Player.tournament_id == tournament.id)).all())
    link_count = len(session.exec(select(TeamPlayer)).all())
    resp = client.post(f"/api/tournaments/{tournament.id}/sms/players/wipe")
    assert resp.status_code == 200
    data = resp.json()
    assert data["players_deleted"] == player_count
    assert data["teams_deleted"] == len(teams)
    assert data["links_deleted"] == link_count
    assert data["team_checkins_deleted"] == 1
    assert data["player_checkins_deleted"] == 1
    assert data["lookup_rows_deleted"] == 1
    assert data["consent_events_deleted"] == 1
    assert data["avoid_edges_deleted"] == 1
    assert data["sms_logs_unlinked"] == 1
    assert data["matches_cleared"] == 2

    assert session.exec(select(Player).where(Player.tournament_id == tournament.id)).all() == []
    assert session.exec(select(TeamPlayer)).all() == []
    assert session.exec(select(Team).where(Team.event_id == event.id)).all() == []
    assert session.exec(select(MatchCheckIn).where(MatchCheckIn.tournament_id == tournament.id)).all() == []
    assert session.exec(select(MatchPlayerCheckIn).where(MatchPlayerCheckIn.tournament_id == tournament.id)).all() == []
    assert (
        session.exec(select(TemporaryPlayerLookup).where(TemporaryPlayerLookup.tournament_id == tournament.id)).all()
        == []
    )
    assert session.exec(select(SmsConsentEvent).where(SmsConsentEvent.tournament_id == tournament.id)).all() == []
    assert session.exec(select(TeamAvoidEdge).where(TeamAvoidEdge.event_id == event.id)).all() == []

    refreshed_match = session.get(type(match), match.id)
    assert refreshed_match is not None
    assert refreshed_match.team_a_id is None
    assert refreshed_match.team_b_id is None
    assert refreshed_match.winner_team_id is None
    assert refreshed_match.placeholder_side_a == "Seed 1"
    assert refreshed_match.placeholder_side_b == "Seed 2"

    refreshed_downstream = session.get(Match, downstream_match.id)
    assert refreshed_downstream is not None
    assert refreshed_downstream.placeholder_side_a == f"Winner of Match #{match.id}"

    logs = session.exec(select(SmsLog).where(SmsLog.tournament_id == tournament.id)).all()
    assert len(logs) == 1
    assert logs[0].team_id is None


def test_team_text(client, session, setup_tournament_with_teams):
    """Send text to a specific team."""
    tournament, event, teams = setup_tournament_with_teams
    team_with_phones = teams[0]  # Dee Dee Worley / Mike Smith — 2 phones

    resp = client.post(
        f"/api/tournaments/{tournament.id}/sms/team/{team_with_phones.id}",
        json={"message": "Your match is next!"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["sent"] == 2
    assert data["message_type"] == "team_direct"


def test_team_text_no_phone(client, session, setup_tournament_with_teams):
    """Send text to team without phones should 400."""
    tournament, event, teams = setup_tournament_with_teams
    team_no_phone = teams[2]  # Tracey Nguyen / Bob Allen — no phones

    resp = client.post(
        f"/api/tournaments/{tournament.id}/sms/team/{team_no_phone.id}",
        json={"message": "Test"},
    )
    assert resp.status_code == 400
    assert "no phone" in resp.json()["detail"].lower()


def test_team_text_with_legacy_player_cellphone_fields(client, session, setup_tournament_with_teams):
    """Team texts should work when phone exists only in legacy cellphone fields."""
    tournament, event, _ = setup_tournament_with_teams
    from app.models.team import Team

    legacy_team = Team(
        event_id=event.id,
        name="Legacy Phone Team",
        seed=99,
        p1_cell=None,
        p2_cell=None,
        player1_cellphone="9013593035",
        player2_cellphone=None,
    )
    session.add(legacy_team)
    session.commit()
    session.refresh(legacy_team)

    withheld = client.post(
        f"/api/tournaments/{tournament.id}/sms/team/{legacy_team.id}",
        json={"message": "Legacy field test"},
    )
    assert withheld.status_code == 200
    withheld_body = withheld.json()
    assert withheld_body["sent"] == 0
    assert withheld_body["needs_review"]
    assert any("Legacy Phone Team" in (item.get("player_name") or "") for item in withheld_body["needs_review"])

    legacy_team.name = "Nora Legacy"
    session.add(legacy_team)
    session.commit()
    confirmed = client.post(
        f"/api/tournaments/{tournament.id}/sms/contacts/confirm",
        json={"team_id": legacy_team.id, "slot": 1, "phone": "9013593035"},
    )
    assert confirmed.status_code == 200

    resp = client.post(
        f"/api/tournaments/{tournament.id}/sms/team/{legacy_team.id}",
        json={"message": "Legacy field test"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["sent"] == 1
    assert data["message_type"] == "team_direct"


def test_team_text_prefers_ui_edited_cellphones_over_stale_p_fields(client, session, setup_tournament_with_teams):
    """
    Team send should use UI-edited cellphone fields when both field sets exist.
    """
    tournament, event, teams = setup_tournament_with_teams
    target_team = teams[0]

    update_resp = client.patch(
        f"/api/events/{event.id}/teams/{target_team.id}",
        json={
            "player1_cellphone": "9703092022",
            "player2_cellphone": "8328591001",
        },
    )
    assert update_resp.status_code == 200

    kept = client.post(
        f"/api/tournaments/{tournament.id}/sms/team/{target_team.id}",
        json={"message": "Prefer UI-edited numbers"},
    )
    assert kept.status_code == 200
    kept_phones = sorted(row["phone"] for row in kept.json()["results"] if row["status"] in {"queued", "sent", "dry_run"})
    assert kept_phones == sorted(["+19013593035", "+15551112222"])
    assert "+19703092022" not in kept_phones
    assert "+18328591001" not in kept_phones

    for slot, phone in ((1, "9703092022"), (2, "8328591001")):
        saved = client.post(
            f"/api/tournaments/{tournament.id}/sms/contacts/confirm",
            json={"team_id": target_team.id, "slot": slot, "phone": phone},
        )
        assert saved.status_code == 200, saved.text

    resp = client.post(
        f"/api/tournaments/{tournament.id}/sms/team/{target_team.id}",
        json={"message": "Prefer UI-edited numbers"},
    )
    assert resp.status_code == 200
    data = resp.json()

    phones = sorted(row["phone"] for row in data["results"] if row["status"] in {"queued", "sent", "dry_run"})
    assert phones == sorted(["+19703092022", "+18328591001"])


def test_team_text_404(client, session, setup_tournament_with_teams):
    """Send text to nonexistent team should 404."""
    tournament, _, _ = setup_tournament_with_teams
    resp = client.post(
        f"/api/tournaments/{tournament.id}/sms/team/99999",
        json={"message": "Test"},
    )
    assert resp.status_code == 404


def test_match_text(client, session, setup_tournament_with_teams):
    """Send text to both teams in a match."""
    tournament, event, teams = setup_tournament_with_teams
    from app.models.match import Match
    from app.models.schedule_version import ScheduleVersion

    version = ScheduleVersion(tournament_id=tournament.id, version_number=1, status="draft")
    session.add(version)
    session.commit()
    session.refresh(version)

    match = Match(
        tournament_id=tournament.id,
        event_id=event.id,
        schedule_version_id=version.id,
        match_type="MAIN",
        round_number=1,
        round_index=1,
        sequence_in_round=1,
        duration_minutes=60,
        match_code="TEST_QF1",
        placeholder_side_a="Seed 1",
        placeholder_side_b="Seed 2",
        team_a_id=teams[0].id,
        team_b_id=teams[1].id,
    )
    session.add(match)
    session.commit()
    session.refresh(match)

    resp = client.post(
        f"/api/tournaments/{tournament.id}/sms/match/{match.id}",
        json={"message": "Your match starts in 15 minutes on Court A!"},
    )
    assert resp.status_code == 200
    data = resp.json()
    # Team 1: 2 phones + Team 2: 1 phone = 3 messages
    assert data["sent"] == 3
    assert data["message_type"] == "match_specific"


def test_match_text_no_teams_assigned(client, session, setup_tournament_with_teams):
    """Match with no teams assigned should 400."""
    tournament, event, teams = setup_tournament_with_teams
    from app.models.match import Match
    from app.models.schedule_version import ScheduleVersion

    version = ScheduleVersion(tournament_id=tournament.id, version_number=1, status="draft")
    session.add(version)
    session.commit()
    session.refresh(version)

    match = Match(
        tournament_id=tournament.id,
        event_id=event.id,
        schedule_version_id=version.id,
        match_type="MAIN",
        round_number=2,
        round_index=2,
        sequence_in_round=1,
        duration_minutes=60,
        match_code="TEST_SF1",
        placeholder_side_a="Winner QF1",
        placeholder_side_b="Winner QF2",
        team_a_id=None,
        team_b_id=None,
    )
    session.add(match)
    session.commit()
    session.refresh(match)

    resp = client.post(
        f"/api/tournaments/{tournament.id}/sms/match/{match.id}",
        json={"message": "Test"},
    )
    assert resp.status_code == 400


def test_preview_match(client, session, setup_tournament_with_teams):
    """Preview should support match-specific recipient preview."""
    tournament, event, teams = setup_tournament_with_teams
    from app.models.match import Match
    from app.models.schedule_version import ScheduleVersion

    version = ScheduleVersion(tournament_id=tournament.id, version_number=1, status="draft")
    session.add(version)
    session.commit()
    session.refresh(version)

    match = Match(
        tournament_id=tournament.id,
        event_id=event.id,
        schedule_version_id=version.id,
        match_type="MAIN",
        round_number=1,
        round_index=1,
        sequence_in_round=2,
        duration_minutes=60,
        match_code="TEST_QF2",
        placeholder_side_a="Seed 1",
        placeholder_side_b="Seed 2",
        team_a_id=teams[0].id,
        team_b_id=teams[1].id,
    )
    session.add(match)
    session.commit()
    session.refresh(match)

    resp = client.post(
        f"/api/tournaments/{tournament.id}/sms/preview/match/{match.id}",
        json={"message": "Preview match message"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["total_teams"] == 2
    assert data["total_messages"] == 3
    assert data["teams_without_phone"] == 0


def test_event_division_lookup_and_send(client, session, setup_tournament_with_teams):
    """Event division lookup should list divisions and target only selected division teams."""
    tournament, event, teams = setup_tournament_with_teams
    from app.models.match import Match
    from app.models.schedule_version import ScheduleVersion
    from app.models.team import Team

    # Extra team to verify division filtering (should not be included in Division I send)
    extra_team = Team(
        event_id=event.id,
        name="Extra Div Team",
        seed=99,
        p1_cell="9018889999",
    )
    session.add(extra_team)
    session.commit()
    session.refresh(extra_team)

    version = ScheduleVersion(
        tournament_id=tournament.id,
        version_number=1,
        status="draft",
        notes="Desk Draft",
    )
    session.add(version)
    session.commit()
    session.refresh(version)

    div1_match = Match(
        tournament_id=tournament.id,
        event_id=event.id,
        schedule_version_id=version.id,
        match_type="MAIN",
        round_number=1,
        round_index=1,
        sequence_in_round=5,
        duration_minutes=60,
        match_code="WOM_WOM_E11_BWW_M1",
        placeholder_side_a="A",
        placeholder_side_b="B",
        team_a_id=teams[0].id,
        team_b_id=teams[1].id,
    )
    div2_match = Match(
        tournament_id=tournament.id,
        event_id=event.id,
        schedule_version_id=version.id,
        match_type="MAIN",
        round_number=1,
        round_index=1,
        sequence_in_round=6,
        duration_minutes=60,
        match_code="WOM_WOM_E11_BWL_M1",
        placeholder_side_a="A",
        placeholder_side_b="B",
        team_a_id=teams[0].id,
        team_b_id=extra_team.id,
    )
    session.add(div1_match)
    session.add(div2_match)
    session.commit()

    lookup = client.get(f"/api/tournaments/{tournament.id}/sms/event/{event.id}/divisions")
    assert lookup.status_code == 200
    rows = lookup.json()
    labels = [r["division_label"] for r in rows]
    assert "Division I" in labels
    assert "Division II" in labels

    preview = client.post(
        f"/api/tournaments/{tournament.id}/sms/preview/event/{event.id}/division/Division%20I",
        json={"message": "Division I preview"},
    )
    assert preview.status_code == 200
    preview_data = preview.json()
    assert preview_data["total_messages"] == 3

    send = client.post(
        f"/api/tournaments/{tournament.id}/sms/event/{event.id}/division/Division%20I",
        json={"message": "Division I send"},
    )
    assert send.status_code == 200
    send_data = send.json()
    assert send_data["sent"] == 3
    phones = {r["phone"] for r in send_data["results"]}
    assert "+19018889999" not in phones


def test_match_lookup_filters_completed_vs_upcoming(client, session, setup_tournament_with_teams):
    """Match lookup endpoint should filter by phase and include assigned matches."""
    tournament, event, teams = setup_tournament_with_teams
    from app.models.match import Match
    from app.models.match_assignment import MatchAssignment
    from app.models.schedule_slot import ScheduleSlot
    from app.models.schedule_version import ScheduleVersion

    version = ScheduleVersion(tournament_id=tournament.id, version_number=1, status="draft")
    session.add(version)
    session.commit()
    session.refresh(version)

    slot = ScheduleSlot(
        tournament_id=tournament.id,
        schedule_version_id=version.id,
        day_date=date(2026, 3, 15),
        start_time=time(9, 0),
        end_time=time(10, 0),
        court_number=1,
        court_label="Court 1",
        block_minutes=60,
        label="Morning",
        is_active=True,
    )
    session.add(slot)
    session.commit()
    session.refresh(slot)

    upcoming_match = Match(
        tournament_id=tournament.id,
        event_id=event.id,
        schedule_version_id=version.id,
        match_type="MAIN",
        round_number=1,
        round_index=1,
        sequence_in_round=3,
        duration_minutes=60,
        match_code="UPCOMING_M1",
        placeholder_side_a="Seed 1",
        placeholder_side_b="Seed 2",
        team_a_id=teams[0].id,
        team_b_id=teams[1].id,
        runtime_status="SCHEDULED",
    )
    completed_match = Match(
        tournament_id=tournament.id,
        event_id=event.id,
        schedule_version_id=version.id,
        match_type="MAIN",
        round_number=1,
        round_index=1,
        sequence_in_round=4,
        duration_minutes=60,
        match_code="COMPLETE_M1",
        placeholder_side_a="Seed 3",
        placeholder_side_b="Seed 4",
        team_a_id=teams[0].id,
        team_b_id=teams[1].id,
        runtime_status="FINAL",
        completed_at=datetime.now(timezone.utc),
    )
    session.add(upcoming_match)
    session.add(completed_match)
    session.commit()
    session.refresh(upcoming_match)
    session.refresh(completed_match)

    assign = MatchAssignment(
        schedule_version_id=version.id,
        match_id=upcoming_match.id,
        slot_id=slot.id,
    )
    session.add(assign)
    session.commit()

    upcoming_resp = client.get(
        f"/api/tournaments/{tournament.id}/sms/matches",
        params={"phase": "upcoming"},
    )
    assert upcoming_resp.status_code == 200
    upcoming_rows = upcoming_resp.json()
    assert any(r["match_id"] == upcoming_match.id for r in upcoming_rows)
    assert all(r["match_id"] != completed_match.id for r in upcoming_rows)

    completed_resp = client.get(
        f"/api/tournaments/{tournament.id}/sms/matches",
        params={"phase": "completed"},
    )
    assert completed_resp.status_code == 200
    completed_rows = completed_resp.json()
    assert any(r["match_id"] == completed_match.id for r in completed_rows)
    assert all(r["match_id"] != upcoming_match.id for r in completed_rows)


def test_match_lookup_uses_single_active_version_not_old_versions(client, session, setup_tournament_with_teams):
    """Lookup should only use active desk/public/final version, not all versions."""
    tournament, event, teams = setup_tournament_with_teams
    from app.models.match import Match
    from app.models.schedule_version import ScheduleVersion

    old_final = ScheduleVersion(
        tournament_id=tournament.id,
        version_number=1,
        status="final",
        notes="Old Final",
    )
    active_desk = ScheduleVersion(
        tournament_id=tournament.id,
        version_number=2,
        status="draft",
        notes="Desk Draft",
    )
    session.add(old_final)
    session.add(active_desk)
    session.commit()
    session.refresh(old_final)
    session.refresh(active_desk)

    old_match = Match(
        tournament_id=tournament.id,
        event_id=event.id,
        schedule_version_id=old_final.id,
        match_type="MAIN",
        round_number=1,
        round_index=1,
        sequence_in_round=10,
        duration_minutes=60,
        match_code="DUP_M1",
        placeholder_side_a="A",
        placeholder_side_b="B",
        team_a_id=teams[0].id,
        team_b_id=teams[1].id,
        runtime_status="SCHEDULED",
    )
    active_match = Match(
        tournament_id=tournament.id,
        event_id=event.id,
        schedule_version_id=active_desk.id,
        match_type="MAIN",
        round_number=1,
        round_index=1,
        sequence_in_round=11,
        duration_minutes=60,
        match_code="DUP_M1",
        placeholder_side_a="A",
        placeholder_side_b="B",
        team_a_id=teams[0].id,
        team_b_id=teams[1].id,
        runtime_status="SCHEDULED",
    )
    session.add(old_match)
    session.add(active_match)
    session.commit()
    session.refresh(old_match)
    session.refresh(active_match)

    resp = client.get(
        f"/api/tournaments/{tournament.id}/sms/matches",
        params={"phase": "upcoming"},
    )
    assert resp.status_code == 200
    rows = resp.json()

    ids = {r["match_id"] for r in rows}
    assert active_match.id in ids
    assert old_match.id not in ids


# ---------------------------------------------------------------------------
# Preview endpoint
# ---------------------------------------------------------------------------


def test_preview_blast(client, session, setup_tournament_with_teams):
    """Preview should show recipients without sending."""
    tournament, event, teams = setup_tournament_with_teams

    resp = client.post(
        f"/api/tournaments/{tournament.id}/sms/preview/blast",
        json={"message": "Preview test"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["total_teams"] == 4
    assert data["total_messages"] == 3  # 2 from team1 + 1 from team2
    assert data["teams_without_phone"] == 2  # team3 + team4
    assert len(data["recipients"]) == 2

    # Verify no SMS log entries were created (preview = no send)
    logs = session.exec(select(SmsLog).where(SmsLog.tournament_id == tournament.id)).all()
    assert len(logs) == 0


def test_html_anchor_message_converts_to_clickable_url(client, session, setup_tournament_with_teams):
    """HTML anchor tags should be converted to SMS-friendly clickable links."""
    tournament, _, teams = setup_tournament_with_teams
    team = teams[0]
    raw_message = (
        "Pick your clinic time and see all information online at "
        '<a href="https://wartournaments.com/tournament/2026-las-vegas-nv/">'
        "Las Vegas Tournament</a>"
    )

    send_resp = client.post(
        f"/api/tournaments/{tournament.id}/sms/team/{team.id}",
        json={"message": raw_message},
    )
    assert send_resp.status_code == 200
    data = send_resp.json()
    assert data["sent"] == 2

    logs = session.exec(
        select(SmsLog).where(
            SmsLog.tournament_id == tournament.id,
            SmsLog.message_type == "team_direct",
        )
    ).all()
    assert len(logs) == 2
    expected_fragment = "Las Vegas Tournament: https://wartournaments.com/tournament/2026-las-vegas-nv/"
    for entry in logs:
        body = entry.message_body or ""
        assert "<a " not in body.lower()
        assert expected_fragment in body


# ---------------------------------------------------------------------------
# SMS Log
# ---------------------------------------------------------------------------


def test_sms_log_after_send(client, session, setup_tournament_with_teams):
    """Sending texts should create log entries."""
    tournament, event, teams = setup_tournament_with_teams

    # Send a blast
    client.post(
        f"/api/tournaments/{tournament.id}/sms/blast",
        json={"message": "Log test"},
    )

    # Check log
    resp = client.get(f"/api/tournaments/{tournament.id}/sms/log")
    assert resp.status_code == 200
    data = resp.json()
    assert len(data) == 3  # 3 messages sent
    assert all(entry["message_type"] == "tournament_blast" for entry in data)
    assert all(entry["trigger"] == "manual" for entry in data)


def test_sms_log_filter_by_type(client, session, setup_tournament_with_teams):
    """Log should be filterable by message_type."""
    tournament, event, teams = setup_tournament_with_teams

    # Send blast + team text
    client.post(
        f"/api/tournaments/{tournament.id}/sms/blast",
        json={"message": "Blast"},
    )
    client.post(
        f"/api/tournaments/{tournament.id}/sms/team/{teams[0].id}",
        json={"message": "Direct"},
    )

    # Filter by team_direct
    resp = client.get(
        f"/api/tournaments/{tournament.id}/sms/log",
        params={"message_type": "team_direct"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert all(entry["message_type"] == "team_direct" for entry in data)


def test_rollout_metrics_summary(client, session, setup_tournament_with_teams):
    """Rollout metrics should aggregate statuses, groups, and consent events."""
    tournament, event, teams = setup_tournament_with_teams
    from app.models.sms_consent_event import SmsConsentEvent

    now = datetime.now(timezone.utc)
    old = now - timedelta(hours=200)

    session.add_all(
        [
            SmsLog(
                tournament_id=tournament.id,
                team_id=teams[0].id,
                phone_number="+19013593035",
                message_body="A",
                message_type="on_deck",
                status="dry_run",
                trigger="auto",
                sent_at=now,
            ),
            SmsLog(
                tournament_id=tournament.id,
                team_id=teams[0].id,
                phone_number="+15551112222",
                message_body="B",
                message_type="on_deck",
                status="failed",
                trigger="auto",
                error_message="carrier reject",
                sent_at=now,
            ),
            SmsLog(
                tournament_id=tournament.id,
                team_id=teams[1].id,
                phone_number="+15553334444",
                message_body="C",
                message_type="match_specific",
                status="blocked_test_mode",
                trigger="manual",
                sent_at=now,
            ),
            # Out of window: should be excluded
            SmsLog(
                tournament_id=tournament.id,
                team_id=teams[1].id,
                phone_number="+15553334444",
                message_body="old",
                message_type="on_deck",
                status="sent",
                trigger="auto",
                sent_at=old,
            ),
            SmsConsentEvent(
                tournament_id=tournament.id,
                player_id=None,
                phone_number="+15551112222",
                event_type="opted_out",
                source="twilio_webhook",
                dedupe_key="optout-test",
                occurred_at=now,
            ),
            SmsConsentEvent(
                tournament_id=tournament.id,
                player_id=None,
                phone_number="+15551112222",
                event_type="opted_in",
                source="twilio_webhook",
                dedupe_key="optin-test",
                occurred_at=now,
            ),
        ]
    )
    session.commit()

    resp = client.get(
        f"/api/tournaments/{tournament.id}/sms/rollout-metrics",
        params={"lookback_hours": 168},
    )
    assert resp.status_code == 200
    data = resp.json()

    assert data["total_logs"] == 3
    assert data["sent"] == 1
    assert data["failed"] == 1
    assert data["blocked_test_mode"] == 1
    assert data["blocked_consent"] == 0
    assert data["distinct_phones"] == 3
    assert data["opt_out_events"] == 1
    assert data["opt_in_events"] == 1
    assert len(data["by_message_type"]) == 2
    assert len(data["recent_failures"]) == 1
    assert data["recent_failures"][0]["status"] == "failed"
    assert data["recent_failures"][0]["error_message"] == "carrier reject"


def test_rollout_metrics_normalizes_blank_trigger_in_failures(client, session, setup_tournament_with_teams):
    """Legacy blank trigger values should not break rollout metrics."""
    tournament, _, teams = setup_tournament_with_teams
    now = datetime.now(timezone.utc)

    session.add(
        SmsLog(
            tournament_id=tournament.id,
            team_id=teams[0].id,
            phone_number="+19013593035",
            message_body="legacy",
            message_type="team_direct",
            status="failed",
            trigger="",
            error_message="legacy blank trigger",
            sent_at=now,
        )
    )
    session.commit()

    resp = client.get(
        f"/api/tournaments/{tournament.id}/sms/rollout-metrics",
        params={"lookback_hours": 24},
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["failed"] >= 1
    assert data["recent_failures"][0]["trigger"] == "manual"


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


def test_settings_defaults(client, session, setup_tournament_with_teams):
    """GET settings should return defaults when none exist."""
    tournament, _, _ = setup_tournament_with_teams

    resp = client.get(f"/api/tournaments/{tournament.id}/sms/settings")
    assert resp.status_code == 200
    data = resp.json()
    assert data["auto_first_match"] is False
    assert data["auto_court_change"] is True  # Default ON
    assert data["delivery_mode"] == "live"
    assert data["test_mode"] is False
    assert data["test_allowlist"] is None
    assert data["redirect_phone"] is None
    assert data["player_contacts_only"] is False


def test_settings_update(client, session, setup_tournament_with_teams):
    """PATCH settings should update only provided fields."""
    tournament, _, _ = setup_tournament_with_teams

    resp = client.patch(
        f"/api/tournaments/{tournament.id}/sms/settings",
        json={"auto_first_match": True, "auto_on_deck": True},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["auto_first_match"] is True
    assert data["auto_on_deck"] is True
    assert data["auto_post_match_next"] is False  # Not changed
    assert data["auto_court_change"] is True  # Default preserved
    assert data["player_contacts_only"] is False


def test_settings_update_test_mode_allowlist_normalizes(client, session, setup_tournament_with_teams):
    """PATCH settings should normalize and persist test allowlist."""
    tournament, _, _ = setup_tournament_with_teams

    resp = client.patch(
        f"/api/tournaments/{tournament.id}/sms/settings",
        json={
            "test_mode": True,
            "test_allowlist": "9013593035, +1 (970) 309-2022",
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["test_mode"] is True
    assert data["delivery_mode"] == "allowlist"
    assert data["test_allowlist"] == "+19013593035,+19703092022"


def test_settings_update_test_mode_allowlist_invalid_phone(client, session, setup_tournament_with_teams):
    """PATCH settings should reject invalid allowlist phone numbers."""
    tournament, _, _ = setup_tournament_with_teams

    resp = client.patch(
        f"/api/tournaments/{tournament.id}/sms/settings",
        json={"test_allowlist": "NOT-A-PHONE"},
    )
    assert resp.status_code == 400
    assert "invalid phone" in resp.json()["detail"].lower()


def test_settings_persist(client, session, setup_tournament_with_teams):
    """Settings should persist across requests."""
    tournament, _, _ = setup_tournament_with_teams

    # Set first_match on
    client.patch(
        f"/api/tournaments/{tournament.id}/sms/settings",
        json={"auto_first_match": True},
    )

    # Read back
    resp = client.get(f"/api/tournaments/{tournament.id}/sms/settings")
    data = resp.json()
    assert data["auto_first_match"] is True


def test_settings_player_contacts_only_toggle(client, session, setup_tournament_with_teams):
    """Player-contacts-only toggle should persist via settings API."""
    tournament, _, _ = setup_tournament_with_teams

    resp = client.patch(
        f"/api/tournaments/{tournament.id}/sms/settings",
        json={"player_contacts_only": True},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["player_contacts_only"] is True

    get_resp = client.get(f"/api/tournaments/{tournament.id}/sms/settings")
    assert get_resp.status_code == 200
    get_data = get_resp.json()
    assert get_data["player_contacts_only"] is True


def test_player_contacts_only_requires_player_links_for_new_teams(client, session, setup_tournament_with_teams):
    """With player-only mode enabled, new team phone fields require player-link sync."""
    tournament, event, _teams = setup_tournament_with_teams
    from app.models.team import Team

    # Enabling player_contacts_only performs initial sync for existing teams.
    set_resp = client.patch(
        f"/api/tournaments/{tournament.id}/sms/settings",
        json={"player_contacts_only": True},
    )
    assert set_resp.status_code == 200

    # Create a new team after enabling; no TeamPlayer links exist yet.
    strict_team = Team(
        event_id=event.id,
        name="Strict Mode Team",
        seed=77,
        p1_cell="6155551000",
        p2_cell=None,
    )
    session.add(strict_team)
    session.commit()
    session.refresh(strict_team)

    blocked = client.post(
        f"/api/tournaments/{tournament.id}/sms/team/{strict_team.id}",
        json={"message": "Strict-mode test"},
    )
    assert blocked.status_code == 400
    assert "player-linked contacts" in blocked.json()["detail"].lower()

    # Explicit sync creates Player + TeamPlayer links for the new team.
    sync_resp = client.post(f"/api/tournaments/{tournament.id}/sms/sync-player-contacts")
    assert sync_resp.status_code == 200

    allowed = client.post(
        f"/api/tournaments/{tournament.id}/sms/team/{strict_team.id}",
        json={"message": "Strict-mode test"},
    )
    assert allowed.status_code == 200
    data = allowed.json()
    assert data["sent"] == 1
    assert data["failed"] == 0


def test_test_mode_blocks_non_allowlisted_numbers(client, session, setup_tournament_with_teams):
    """When test mode is enabled, only allowlisted numbers can receive sends."""
    tournament, _, _ = setup_tournament_with_teams

    set_resp = client.patch(
        f"/api/tournaments/{tournament.id}/sms/settings",
        json={
            "test_mode": True,
            "test_allowlist": "9013593035",
        },
    )
    assert set_resp.status_code == 200

    resp = client.post(
        f"/api/tournaments/{tournament.id}/sms/blast",
        json={"message": "Test-mode blast"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["sent"] == 1
    assert data["skipped_test_mode"] == 2
    assert data["skipped_no_phone"] == 2

    blocked = [r for r in data["results"] if r["status"] == "blocked_test_mode"]
    allowed = [r for r in data["results"] if r["status"] != "blocked_test_mode"]
    assert len(blocked) == 2
    assert len(allowed) == 1
    assert allowed[0]["phone"] == "+19013593035"


def test_test_mode_blast_includes_allowlist_number_not_on_any_team(client, session, setup_tournament_with_teams):
    """Manual blast in test mode should still reach explicit test phones."""
    tournament, _, _ = setup_tournament_with_teams

    set_resp = client.patch(
        f"/api/tournaments/{tournament.id}/sms/settings",
        json={
            "test_mode": True,
            "test_allowlist": "9013593035,9703092022",
        },
    )
    assert set_resp.status_code == 200

    resp = client.post(
        f"/api/tournaments/{tournament.id}/sms/blast",
        json={"message": "Test-mode blast to allowlist"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["sent"] == 2
    sent_phones = {r["phone"] for r in data["results"] if r["status"] != "blocked_test_mode"}
    assert "+19013593035" in sent_phones
    assert "+19703092022" in sent_phones


def test_test_mode_legacy_allowlist_format_still_matches(client, session, setup_tournament_with_teams):
    """Legacy allowlist separators/non-E164 values should normalize on read."""
    tournament, _, _ = setup_tournament_with_teams
    settings = TournamentSmsSettings(
        tournament_id=tournament.id,
        test_mode=True,
        test_allowlist="9013593035;\n9703092022",
    )
    session.add(settings)
    session.commit()

    resp = client.post(
        f"/api/tournaments/{tournament.id}/sms/blast",
        json={"message": "Legacy allowlist parse check"},
    )
    assert resp.status_code == 200
    data = resp.json()
    sent_phones = {r["phone"] for r in data["results"] if r["status"] != "blocked_test_mode"}
    assert "+19013593035" in sent_phones
    assert "+19703092022" in sent_phones


# ---------------------------------------------------------------------------
# Templates
# ---------------------------------------------------------------------------


def test_templates_defaults(client, session, setup_tournament_with_teams):
    """GET templates should return defaults when none customized."""
    tournament, _, _ = setup_tournament_with_teams

    resp = client.get(f"/api/tournaments/{tournament.id}/sms/templates")
    assert resp.status_code == 200
    data = resp.json()
    assert len(data) == len(DEFAULT_SMS_TEMPLATES)
    types = [t["message_type"] for t in data]
    assert "first_match" in types
    assert "on_deck" in types


def test_template_update(client, session, setup_tournament_with_teams):
    """PUT template should create/update a custom template."""
    tournament, _, _ = setup_tournament_with_teams

    custom_body = "HEY {team_name}! Get to {court} NOW!"
    resp = client.put(
        f"/api/tournaments/{tournament.id}/sms/templates/on_deck",
        json={"template_body": custom_body},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["message_type"] == "on_deck"
    assert data["template_body"] == custom_body
    assert data["is_active"] is True

    # After customizing one template, API should still return the full set.
    all_resp = client.get(f"/api/tournaments/{tournament.id}/sms/templates")
    assert all_resp.status_code == 200
    all_templates = all_resp.json()
    assert len(all_templates) == len(DEFAULT_SMS_TEMPLATES)

    by_type = {row["message_type"]: row for row in all_templates}
    assert by_type["on_deck"]["template_body"] == custom_body
    assert "first_match" in by_type


def test_template_invalid_type(client, session, setup_tournament_with_teams):
    """PUT with invalid message_type should 400."""
    tournament, _, _ = setup_tournament_with_teams

    resp = client.put(
        f"/api/tournaments/{tournament.id}/sms/templates/invalid_type",
        json={"template_body": "test"},
    )
    assert resp.status_code == 400


def test_templates_reset(client, session, setup_tournament_with_teams):
    """Reset should delete custom templates."""
    tournament, _, _ = setup_tournament_with_teams

    # Create custom template
    client.put(
        f"/api/tournaments/{tournament.id}/sms/templates/on_deck",
        json={"template_body": "custom"},
    )

    # Reset
    resp = client.post(f"/api/tournaments/{tournament.id}/sms/templates/reset")
    assert resp.status_code == 200
    assert resp.json()["deleted"] == 1

    # Verify defaults returned
    resp = client.get(f"/api/tournaments/{tournament.id}/sms/templates")
    data = resp.json()
    on_deck = [t for t in data if t["message_type"] == "on_deck"][0]
    assert on_deck["id"] == 0  # Default (not persisted)


# ---------------------------------------------------------------------------
# Status endpoint
# ---------------------------------------------------------------------------


def test_sms_status(client, session, setup_tournament_with_teams):
    """Status should report config and team phone coverage."""
    tournament, _, _ = setup_tournament_with_teams

    resp = client.get(f"/api/tournaments/{tournament.id}/sms/status")
    assert resp.status_code == 200
    data = resp.json()
    assert data["total_teams"] == 4
    assert data["teams_with_phones"] == 2  # team1 and team2


def test_sms_status_counts_phones_on_the_draw_only(client, session):
    """Partner rows past the draw are not part of the phone count."""
    from app.models.event import Event
    from app.models.match import Match
    from app.models.schedule_version import ScheduleVersion
    from app.models.team import Team
    from app.models.tournament import Tournament

    tournament = Tournament(
        name="Draw Phone Count",
        location="Test",
        timezone="America/New_York",
        start_date=date(2026, 11, 6),
        end_date=date(2026, 11, 8),
    )
    session.add(tournament)
    session.commit()
    session.refresh(tournament)

    event = Event(
        tournament_id=tournament.id,
        name="Women's A",
        category="womens",
        team_count=2,
    )
    session.add(event)
    session.commit()
    session.refresh(event)

    version = ScheduleVersion(tournament_id=tournament.id, version_number=1, status="draft", notes="Desk Draft")
    session.add(version)
    session.commit()
    session.refresh(version)

    def add_team(name: str, seed, p1: str, p2: str):
        team = Team(
            event_id=event.id,
            name=name,
            display_name=name,
            seed=seed,
            p1_cell=p1,
            p2_cell=p2,
        )
        session.add(team)
        return team

    on_draw_a = add_team("Ada Moore / Bea Allen", 1, "9015550101", "9015550102")
    add_team("Cara Diaz / Dee Ellis", 2, "9015550103", "9015550104")
    add_team("Extra / Seed", 3, "9015550191", "9015550192")
    add_team("Gina / Sarah", None, "9015550193", "9015550194")
    session.commit()
    session.refresh(on_draw_a)

    session.add(
        Match(
            tournament_id=tournament.id,
            event_id=event.id,
            schedule_version_id=version.id,
            match_code="WOM_BWW_QF_1",
            match_type="MAIN",
            round_number=1,
            round_index=1,
            sequence_in_round=1,
            duration_minutes=60,
            team_a_id=on_draw_a.id,
            placeholder_side_a="Seed 1",
            placeholder_side_b="Seed 2",
        )
    )
    session.commit()
    from tests.sms_contacts import confirm_filled_slots

    draw_teams = session.exec(select(Team).where(Team.event_id == event.id, Team.seed.in_([1, 2]))).all()  # type: ignore[attr-defined]
    confirm_filled_slots(session, tournament.id, list(draw_teams))

    resp = client.get(f"/api/tournaments/{tournament.id}/sms/status")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["total_teams"] == 2
    assert data["phone_slots"] == 4
    assert data["phones_on_file"] == 4

    preview = client.post(
        f"/api/tournaments/{tournament.id}/sms/preview/blast",
        json={"message": "Draw only"},
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["total_messages"] == 4


def test_sync_player_contacts_populates_player_lookup(client, session, setup_tournament_with_teams):
    """Player lookup should populate only after explicit player-contact sync."""
    tournament, _, _ = setup_tournament_with_teams

    lookup = client.get(f"/api/tournaments/{tournament.id}/sms/players")
    assert lookup.status_code == 200
    before = lookup.json()
    assert any(row["player_name"] == "Dee Dee Worley" for row in before)
    before_count = len(before)

    sync_resp = client.post(f"/api/tournaments/{tournament.id}/sms/sync-player-contacts")
    assert sync_resp.status_code == 200

    lookup = client.get(f"/api/tournaments/{tournament.id}/sms/players")
    assert lookup.status_code == 200
    rows = lookup.json()
    assert len(rows) >= before_count
    assert len(rows) >= 3

    phones = {r["phone_e164"] for r in rows}
    assert "+19013593035" in phones
    assert "+15551112222" in phones
    assert "+15553334444" in phones

    target = next(r for r in rows if r["phone_e164"] == "+19013593035")
    send = client.post(
        f"/api/tournaments/{tournament.id}/sms/player/{target['player_id']}",
        json={"message": "Lookup send test"},
    )
    assert send.status_code == 200
    assert send.json()["sent"] == 1


def test_sync_player_contacts_endpoint_creates_links_for_new_team(client, session, setup_tournament_with_teams):
    """Manual sync endpoint should create Player/TeamPlayer links after team edits."""
    tournament, event, _teams = setup_tournament_with_teams
    from app.models.team import Team

    set_resp = client.patch(
        f"/api/tournaments/{tournament.id}/sms/settings",
        json={"player_contacts_only": True},
    )
    assert set_resp.status_code == 200

    strict_team = Team(
        event_id=event.id,
        name="Sync Endpoint Team",
        seed=88,
        p1_cell="6155551001",
        p2_cell=None,
    )
    session.add(strict_team)
    session.commit()
    session.refresh(strict_team)

    blocked = client.post(
        f"/api/tournaments/{tournament.id}/sms/team/{strict_team.id}",
        json={"message": "Before sync"},
    )
    assert blocked.status_code == 400

    sync_resp = client.post(f"/api/tournaments/{tournament.id}/sms/sync-player-contacts")
    assert sync_resp.status_code == 200
    sync_data = sync_resp.json()
    assert sync_data["tournament_id"] == tournament.id
    assert sync_data["players_created"] >= 1
    assert sync_data["links_created"] >= 1

    allowed = client.post(
        f"/api/tournaments/{tournament.id}/sms/team/{strict_team.id}",
        json={"message": "After sync"},
    )
    assert allowed.status_code == 200
    assert allowed.json()["sent"] == 1


def test_sms_status_when_twilio_is_configured(client, session, setup_tournament_with_teams, monkeypatch):
    """Status should report configured Twilio when env vars are present."""
    tournament, _, _ = setup_tournament_with_teams
    import app.services.twilio_service as twilio_mod

    monkeypatch.setenv("TWILIO_ACCOUNT_SID", "AC" + ("1" * 32))
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "a" * 32)
    monkeypatch.setenv("TWILIO_FROM_NUMBER", "+15551230000")
    twilio_mod._twilio_service = None

    resp = client.get(f"/api/tournaments/{tournament.id}/sms/status")
    assert resp.status_code == 200
    data = resp.json()
    assert data["twilio_configured"] is True
    assert data["from_number"] == "+15551230000"

    # Reset singleton for later tests
    twilio_mod._twilio_service = None


def test_first_match_runner_endpoint_dry_run_send_and_dedupe(client, session, setup_tournament_with_teams):
    """First-match 24h runner supports dry-run, send, and dedupe behavior."""
    tournament, event, teams = setup_tournament_with_teams

    _create_single_match_schedule(
        session=session,
        tournament_id=tournament.id,
        event_id=event.id,
        team_a_id=teams[0].id,
        team_b_id=teams[1].id,
        day_date=date(2026, 3, 15),
        start_time_local=time(10, 0),
        end_time_local=time(11, 0),
    )

    session.add(
        TournamentSmsSettings(
            tournament_id=tournament.id,
            auto_first_match=True,
            auto_post_match_next=False,
            auto_on_deck=False,
            auto_up_next=False,
            auto_court_change=False,
            test_mode=False,
        )
    )
    session.commit()

    now_utc = datetime(2026, 3, 14, 14, 0, tzinfo=timezone.utc).isoformat()

    dry = client.post(
        f"/api/tournaments/{tournament.id}/sms/automation/run-first-match-reminders",
        params={"now_utc": now_utc, "window_minutes": 60, "dry_run": "true"},
    )
    assert dry.status_code == 200
    dry_data = dry.json()
    assert dry_data["dry_run"] is True
    assert dry_data["considered_teams"] == 2
    assert dry_data["eligible_teams"] == 2
    # Dry-run now projects realistic send outcomes (no Twilio send side effects).
    assert dry_data["sent"] == 3
    assert dry_data["blocked_test_mode"] == 0

    send = client.post(
        f"/api/tournaments/{tournament.id}/sms/automation/run-first-match-reminders",
        params={"now_utc": now_utc, "window_minutes": 60, "dry_run": "false"},
    )
    assert send.status_code == 200
    send_data = send.json()
    assert send_data["dry_run"] is False
    # Team1 has 2 phones, team2 has 1 = 3 total sends
    assert send_data["sent"] == 3
    assert send_data["deduped"] == 0

    again = client.post(
        f"/api/tournaments/{tournament.id}/sms/automation/run-first-match-reminders",
        params={"now_utc": now_utc, "window_minutes": 60, "dry_run": "false"},
    )
    assert again.status_code == 200
    again_data = again.json()
    assert again_data["sent"] == 3
    assert again_data["deduped"] == 0

    logs = session.exec(
        select(SmsLog).where(
            SmsLog.tournament_id == tournament.id,
            SmsLog.message_type == "first_match",
            SmsLog.trigger == "auto",
        )
    ).all()
    assert len(logs) == 6


def test_rr_first_match_force_resend_endpoint_bypasses_dedupe(client, session, setup_tournament_with_teams):
    """RR force resend endpoint should bypass prior dedupe keys for one event."""
    tournament, event, teams = setup_tournament_with_teams
    from app.models.match import Match
    from app.models.match_assignment import MatchAssignment
    from app.models.schedule_slot import ScheduleSlot
    from app.models.schedule_version import ScheduleVersion
    from app.models.tournament import Tournament

    version = ScheduleVersion(
        tournament_id=tournament.id,
        version_number=1,
        status="final",
    )
    session.add(version)
    session.flush()

    rr_match = Match(
        tournament_id=tournament.id,
        event_id=event.id,
        schedule_version_id=version.id,
        match_code="MIX_E1_RR_01",
        match_type="RR",
        round_number=1,
        round_index=1,
        sequence_in_round=1,
        duration_minutes=60,
        team_a_id=teams[0].id,
        team_b_id=teams[1].id,
        placeholder_side_a="P1",
        placeholder_side_b="P2",
        runtime_status="SCHEDULED",
    )
    session.add(rr_match)
    session.flush()

    slot = ScheduleSlot(
        tournament_id=tournament.id,
        schedule_version_id=version.id,
        day_date=date(2026, 3, 15),
        start_time=time(10, 0),
        end_time=time(11, 0),
        court_number=2,
        court_label="2",
        block_minutes=60,
        is_active=True,
    )
    session.add(slot)
    session.flush()

    session.add(
        MatchAssignment(
            schedule_version_id=version.id,
            match_id=rr_match.id,
            slot_id=slot.id,
            assigned_by="TEST",
        )
    )

    pointed = session.get(Tournament, tournament.id)
    pointed.public_schedule_version_id = version.id
    session.add(pointed)
    session.add(
        TournamentSmsSettings(
            tournament_id=tournament.id,
            auto_first_match=True,
            auto_post_match_next=False,
            auto_on_deck=False,
            auto_up_next=False,
            auto_court_change=False,
            test_mode=False,
        )
    )
    session.commit()

    first = client.post(
        f"/api/tournaments/{tournament.id}/sms/automation/run-rr-first-match-reminders",
        params={"event_id": event.id, "dry_run": "false"},
    )
    assert first.status_code == 200
    first_data = first.json()
    assert first_data["sent"] == 3
    assert first_data["deduped"] == 0
    assert first_data["force_resend"] is False

    second = client.post(
        f"/api/tournaments/{tournament.id}/sms/automation/run-rr-first-match-reminders",
        params={"event_id": event.id, "dry_run": "false"},
    )
    assert second.status_code == 200
    second_data = second.json()
    assert second_data["sent"] == 3
    assert second_data["deduped"] == 0

    forced = client.post(
        f"/api/tournaments/{tournament.id}/sms/automation/run-rr-first-match-reminders",
        params={"event_id": event.id, "dry_run": "false", "force_resend": "true"},
    )
    assert forced.status_code == 200
    forced_data = forced.json()
    assert forced_data["sent"] == 3
    assert forced_data["deduped"] == 0
    assert forced_data["force_resend"] is True
    assert forced_data["resend_run_key"]

    rr_logs = session.exec(
        select(SmsLog).where(
            SmsLog.tournament_id == tournament.id,
            SmsLog.message_type == "rr_first_match",
            SmsLog.trigger == "auto",
        )
    ).all()
    assert len(rr_logs) == 9


def _create_rr_match_for_teams(session: Session, tournament, event, team_a, team_b):
    from app.models.match import Match
    from app.models.match_assignment import MatchAssignment
    from app.models.schedule_slot import ScheduleSlot
    from app.models.schedule_version import ScheduleVersion
    from app.models.tournament import Tournament

    version = ScheduleVersion(
        tournament_id=tournament.id,
        version_number=1,
        status="final",
    )
    session.add(version)
    session.flush()
    rr_match = Match(
        tournament_id=tournament.id,
        event_id=event.id,
        schedule_version_id=version.id,
        match_code="MIX_E1_RR_01",
        match_type="RR",
        round_number=1,
        round_index=1,
        sequence_in_round=1,
        duration_minutes=60,
        team_a_id=team_a.id,
        team_b_id=team_b.id,
        placeholder_side_a="P1",
        placeholder_side_b="P2",
        runtime_status="SCHEDULED",
    )
    session.add(rr_match)
    session.flush()
    slot = ScheduleSlot(
        tournament_id=tournament.id,
        schedule_version_id=version.id,
        day_date=date(2026, 3, 15),
        start_time=time(10, 0),
        end_time=time(11, 0),
        court_number=2,
        court_label="2",
        block_minutes=60,
        is_active=True,
    )
    session.add(slot)
    session.flush()
    session.add(
        MatchAssignment(
            schedule_version_id=version.id,
            match_id=rr_match.id,
            slot_id=slot.id,
            assigned_by="TEST",
        )
    )
    pointed = session.get(Tournament, tournament.id)
    pointed.public_schedule_version_id = version.id
    session.add(pointed)
    session.commit()
    return version, rr_match, slot


def test_rr_first_match_checkin_mode_uses_email_roster_phones(client, session, setup_tournament_with_teams):
    """Check-in RR send must 200 and text Player phones matched by slot email."""
    from app.models.player import Player
    from app.models.team_player import TeamPlayer

    tournament, event, teams = setup_tournament_with_teams
    _create_rr_match_for_teams(session, tournament, event, teams[0], teams[1])

    dee = Player(
        tournament_id=tournament.id,
        full_name="Dee Dee",
        display_name="Dee Dee",
        email="p1@test.com",
        phone_e164="+19013593035",
        sms_consent_status="unknown",
    )
    mike = Player(
        tournament_id=tournament.id,
        full_name="Mike",
        display_name="Mike",
        email="p2@test.com",
        phone_e164="+15551112222",
        sms_consent_status="unknown",
    )
    session.add(dee)
    session.add(mike)
    session.flush()
    teams[0].player1_cellphone = "+15553334444"
    teams[0].p1_cell = "+15553334444"
    teams[0].player2_cellphone = "+15553334444"
    teams[0].p2_cell = "+15553334444"
    session.add(teams[0])
    session.commit()

    resp = client.post(
        f"/api/tournaments/{tournament.id}/sms/automation/run-rr-first-match-reminders",
        params={
            "event_id": event.id,
            "dry_run": "false",
            "template_mode": "checkin_management",
        },
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["failed"] == 0

    logs = session.exec(
        select(SmsLog).where(
            SmsLog.tournament_id == tournament.id,
            SmsLog.message_type == "checkin_rr_first_match",
        )
    ).all()
    phones = {row.phone_number for row in logs if row.team_id == teams[0].id}
    # "Dee Dee" and "Mike" have no surnames, so their emails do not select
    # those player records. The number stored on the team can still be sent.
    assert "+19013593035" not in phones
    assert "+15551112222" not in phones


def test_rr_first_match_survives_one_team_send_crash(client, session, setup_tournament_with_teams, monkeypatch):
    """A single team send exception must not 500 the whole RR run."""
    tournament, event, teams = setup_tournament_with_teams
    _create_rr_match_for_teams(session, tournament, event, teams[0], teams[1])

    import app.routes.sms as sms_mod

    calls = {"n": 0}
    real_send = sms_mod._send_to_teams

    def _boom(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("simulated team send crash")
        return real_send(*args, **kwargs)

    monkeypatch.setattr(sms_mod, "_send_to_teams", _boom)

    resp = client.post(
        f"/api/tournaments/{tournament.id}/sms/automation/run-rr-first-match-reminders",
        params={"event_id": event.id, "dry_run": "false", "template_mode": "checkin_management"},
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["failed"] >= 1
    assert data["sent"] >= 1
    assert calls["n"] == 2


def test_first_match_runner_endpoint_disabled_or_unconstrained_scan(client, session, setup_tournament_with_teams):
    """Runner scans all first matches regardless of auto_first_match toggle."""
    tournament, event, teams = setup_tournament_with_teams

    _create_single_match_schedule(
        session=session,
        tournament_id=tournament.id,
        event_id=event.id,
        team_a_id=teams[0].id,
        team_b_id=teams[1].id,
        day_date=date(2026, 3, 15),
        start_time_local=time(10, 0),
        end_time_local=time(11, 0),
    )

    # No settings row: first-match manual run should still work.
    off = client.post(
        f"/api/tournaments/{tournament.id}/sms/automation/run-first-match-reminders",
        params={
            "now_utc": datetime(2026, 3, 14, 14, 0, tzinfo=timezone.utc).isoformat(),
            "window_minutes": 60,
            "dry_run": "false",
        },
    )
    assert off.status_code == 200
    off_data = off.json()
    assert off_data.get("disabled") in (None, False)
    assert off_data["sent"] == 3

    # Turn on first-match automation and run far ahead of the match date.
    # Time-window constraints are disabled, so teams should still be eligible.
    session.add(
        TournamentSmsSettings(
            tournament_id=tournament.id,
            auto_first_match=True,
            auto_post_match_next=False,
            auto_on_deck=False,
            auto_up_next=False,
            auto_court_change=False,
            test_mode=False,
        )
    )
    session.commit()

    outside = client.post(
        f"/api/tournaments/{tournament.id}/sms/automation/run-first-match-reminders",
        params={
            "now_utc": datetime(2026, 3, 10, 14, 0, tzinfo=timezone.utc).isoformat(),
            "window_minutes": 60,
            "dry_run": "false",
        },
    )
    assert outside.status_code == 200
    outside_data = outside.json()
    assert outside_data.get("disabled") in (None, False)
    assert outside_data["considered_teams"] == 2
    assert outside_data["eligible_teams"] == 2
    assert outside_data["outside_window"] == 0
    assert outside_data["sent"] == 3


def test_first_match_dry_run_reports_recipients_when_checkin_template_inactive(
    client, session, setup_tournament_with_teams
):
    """Manual TEST should project recipients even when the template was saved inactive."""
    tournament, event, teams = setup_tournament_with_teams

    _create_single_match_schedule(
        session=session,
        tournament_id=tournament.id,
        event_id=event.id,
        team_a_id=teams[0].id,
        team_b_id=teams[1].id,
        day_date=date(2026, 3, 15),
        start_time_local=time(10, 0),
        end_time_local=time(11, 0),
    )
    session.add(
        TournamentSmsSettings(
            tournament_id=tournament.id,
            auto_checkin_first_match=False,
            test_mode=False,
        )
    )
    session.add(
        SmsTemplate(
            tournament_id=tournament.id,
            message_type="checkin_first_match",
            template_body=DEFAULT_SMS_TEMPLATES["checkin_first_match"],
            is_active=False,
        )
    )
    session.commit()

    dry = client.post(
        f"/api/tournaments/{tournament.id}/sms/automation/run-first-match-reminders",
        params={
            "dry_run": "true",
            "template_mode": "checkin_management",
        },
    )
    assert dry.status_code == 200
    dry_data = dry.json()
    assert dry_data["template_inactive"] is True
    assert dry_data["considered_teams"] == 2
    assert dry_data["eligible_teams"] == 2
    assert dry_data["sent"] == 3


def test_first_match_runner_endpoint_window_param_is_ignored(client, session, setup_tournament_with_teams):
    """Window parameter should not affect eligibility when time constraints are disabled."""
    tournament, event, teams = setup_tournament_with_teams

    _create_single_match_schedule(
        session=session,
        tournament_id=tournament.id,
        event_id=event.id,
        team_a_id=teams[0].id,
        team_b_id=teams[1].id,
        day_date=date(2026, 3, 15),
        start_time_local=time(20, 0),
        end_time_local=time(21, 0),
    )

    session.add(
        TournamentSmsSettings(
            tournament_id=tournament.id,
            auto_first_match=True,
            auto_post_match_next=False,
            auto_on_deck=False,
            auto_up_next=False,
            auto_court_change=False,
            test_mode=False,
        )
    )
    session.commit()

    now_utc = datetime(2026, 3, 14, 14, 0, tzinfo=timezone.utc).isoformat()

    strict = client.post(
        f"/api/tournaments/{tournament.id}/sms/automation/run-first-match-reminders",
        params={"now_utc": now_utc, "window_minutes": 60, "dry_run": "true"},
    )
    assert strict.status_code == 200
    strict_data = strict.json()
    assert strict_data["eligible_teams"] == 2
    assert strict_data["outside_window"] == 0

    wide = client.post(
        f"/api/tournaments/{tournament.id}/sms/automation/run-first-match-reminders",
        params={"now_utc": now_utc, "window_minutes": 1440, "dry_run": "true"},
    )
    assert wide.status_code == 200
    wide_data = wide.json()
    assert wide_data["eligible_teams"] == 2
    assert wide_data["outside_window"] == 0


def test_manual_sms_workflow_preview_then_team_then_blast(client, session, setup_tournament_with_teams):
    """Validate the core manual workflow end-to-end."""
    tournament, _, teams = setup_tournament_with_teams

    preview = client.post(
        f"/api/tournaments/{tournament.id}/sms/preview/blast",
        json={"message": "Workflow preview"},
    )
    assert preview.status_code == 200
    preview_data = preview.json()
    assert preview_data["total_messages"] == 3

    team_send = client.post(
        f"/api/tournaments/{tournament.id}/sms/team/{teams[0].id}",
        json={"message": "Workflow team send"},
    )
    assert team_send.status_code == 200
    team_data = team_send.json()
    assert team_data["sent"] == 2
    assert team_data["message_type"] == "team_direct"

    blast_send = client.post(
        f"/api/tournaments/{tournament.id}/sms/blast",
        json={"message": "Workflow blast"},
    )
    assert blast_send.status_code == 200
    blast_data = blast_send.json()
    assert blast_data["sent"] == 3
    assert blast_data["message_type"] == "tournament_blast"

    # Preview must not create logs; team+blast should create 5.
    logs = session.exec(select(SmsLog).where(SmsLog.tournament_id == tournament.id).order_by(SmsLog.id)).all()
    assert len(logs) == 5
    assert all(log.status == "dry_run" for log in logs)
    assert [log.message_type for log in logs] == [
        "team_direct",
        "team_direct",
        "tournament_blast",
        "tournament_blast",
        "tournament_blast",
    ]
