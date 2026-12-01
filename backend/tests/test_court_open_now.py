"""Dashboard court override opens from the operational clock and leaves the schedule alone."""

from datetime import date, datetime, time, timezone

import pytest
from sqlmodel import Session, select

from app.models.court_availability_override import CourtAvailabilityClosure, CourtAvailabilityOverride
from app.models.event import Event
from app.models.match import Match
from app.models.match_assignment import MatchAssignment
from app.models.schedule_slot import ScheduleSlot
from app.models.schedule_version import ScheduleVersion
from app.models.team import Team
from app.models.tournament import Tournament
from app.services.court_assignment_mode import MODE_PREASSIGNED, replace_court_assignment_modes
from app.services.dashboard_progression import operational_clock, set_test_clock, start_day


DAY = date(2026, 12, 4)


def _tournament(session: Session, name: str) -> tuple[Tournament, ScheduleVersion, Event]:
    tournament = Tournament(
        name=name,
        location="Palm Springs",
        timezone="America/Los_Angeles",
        start_date=DAY,
        end_date=date(2026, 12, 6),
        desk_management_mode="checkin_management",
    )
    session.add(tournament)
    session.flush()
    version = ScheduleVersion(tournament_id=tournament.id, version_number=1, status="draft")
    session.add(version)
    session.flush()
    event = Event(tournament_id=tournament.id, category="mixed", name="Mixed", team_count=8)
    session.add(event)
    session.flush()
    replace_court_assignment_modes(event, {"2026-12-04": MODE_PREASSIGNED})
    session.add(event)
    session.flush()
    return tournament, version, event


def _slot(session, tournament, version, court, start, end, active=True) -> ScheduleSlot:
    slot = ScheduleSlot(
        tournament_id=tournament.id,
        schedule_version_id=version.id,
        day_date=DAY,
        start_time=start,
        end_time=end,
        court_number=court,
        court_label=str(court),
        block_minutes=60,
        is_active=active,
    )
    session.add(slot)
    session.flush()
    return slot


def _match(session, tournament, version, event, slot, code, seed) -> Match:
    side_a = Team(event_id=event.id, name=f"{code} A", display_name=f"{code} A", seed=seed)
    side_b = Team(event_id=event.id, name=f"{code} B", display_name=f"{code} B", seed=seed + 1)
    session.add(side_a)
    session.add(side_b)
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
        team_a_id=side_a.id,
        team_b_id=side_b.id,
        placeholder_side_a="A",
        placeholder_side_b="B",
        runtime_status="SCHEDULED",
    )
    session.add(match)
    session.flush()
    session.add(MatchAssignment(schedule_version_id=version.id, match_id=match.id, slot_id=slot.id))
    session.flush()
    return match


def _status(session: Session, match_id: int) -> str:
    session.expire_all()
    match = session.get(Match, match_id)
    return (match.runtime_status or "").upper()


def _court(session: Session, match_id: int) -> int:
    assignment = session.exec(select(MatchAssignment).where(MatchAssignment.match_id == match_id)).one()
    slot = session.get(ScheduleSlot, assignment.slot_id)
    return slot.court_number


class _NoTexts:
    def __init__(self, *args, **kwargs):
        raise AssertionError("Opening a court must not send texts")


def test_palm_springs_copy_court_nine_opens_until_end_of_day(client, session: Session, monkeypatch):
    source, source_version, _source_event = _tournament(session, "Palm Springs 2026")
    source_slot = _slot(session, source, source_version, 9, time(12, 0), time(13, 0))
    tournament, version, event = _tournament(session, "Palm Springs 2026 (Copy)")
    early = _slot(session, tournament, version, 1, time(9, 0), time(10, 0))
    noon = _slot(session, tournament, version, 9, time(12, 0), time(13, 0))
    one = _slot(session, tournament, version, 9, time(13, 0), time(14, 0))
    two = _slot(session, tournament, version, 9, time(14, 0), time(15, 0))
    three = _slot(session, tournament, version, 9, time(15, 0), time(16, 0))
    other = _slot(session, tournament, version, 4, time(15, 0), time(16, 0))
    _match(session, tournament, version, event, early, "C1", 1)
    noon_match = _match(session, tournament, version, event, noon, "C9", 3)
    other_match = _match(session, tournament, version, event, other, "C4", 5)
    session.commit()

    start_day(session, tournament, version, DAY)
    set_test_clock(session, tournament, version, DAY, time(11, 30))
    session.commit()
    assert _status(session, noon_match.id) == "SCHEDULED"

    monkeypatch.setattr("app.services.sms_automation.SmsAutomationEngine", _NoTexts)
    opened = client.post(
        f"/api/desk/tournaments/{tournament.id}/court-availability",
        json={
            "version_id": version.id,
            "day_date": "2026-12-04",
            "court_number": 9,
            "scope": "now",
            "action": "open",
        },
    )
    assert opened.status_code == 200, opened.text
    assert _status(session, noon_match.id) == "SCHEDULED"
    assert _court(session, other_match.id) == 4
    session.expire_all()
    stored_noon = session.get(ScheduleSlot, noon.id)
    assert stored_noon.is_active is True
    opening = session.exec(select(CourtAvailabilityOverride).where(CourtAvailabilityOverride.tournament_id == tournament.id)).one()
    assert opening.court_number == 9
    assert opening.day_date == DAY
    assert opening.start_time == time(11, 30)
    assert opening.end_time == time(16, 0)
    assert session.exec(select(CourtAvailabilityOverride).where(CourtAvailabilityOverride.tournament_id == source.id)).all() == []
    assert session.get(ScheduleSlot, source_slot.id).is_active is True

    set_test_clock(session, tournament, version, DAY, time(11, 45))
    session.commit()
    assert _status(session, noon_match.id) == "IN_PROGRESS"
    assert _court(session, noon_match.id) == 9
    assert _status(session, other_match.id) == "SCHEDULED"
    assert _court(session, other_match.id) == 4

    snap = client.get(f"/api/desk/tournaments/{tournament.id}/snapshot?version_id={version.id}").json()
    windows = [row for row in snap["court_availability"] if row["court_number"] == 9]
    assert windows == [{
        "day_date": "2026-12-04",
        "court_number": 9,
        "start_time": "11:30",
        "end_time": "16:00",
        "kind": "open",
    }]
    noon_slot = next(slot for slot in snap["slots"] if slot["slot_id"] == noon.id)
    assert noon_slot["scheduled_active"] is True
    assert noon_slot["is_active"] is True

    removed = client.post(
        f"/api/desk/tournaments/{tournament.id}/court-availability/restore",
        json={"version_id": version.id, "day_date": "2026-12-04", "court_number": 9},
    )
    assert removed.status_code == 200, removed.text
    session.expire_all()
    assert session.exec(select(CourtAvailabilityOverride).where(CourtAvailabilityOverride.tournament_id == tournament.id)).all() == []
    assert session.get(ScheduleSlot, noon.id).is_active is True
    assert session.get(ScheduleSlot, one.id).is_active is True
    assert session.get(ScheduleSlot, two.id).is_active is True
    assert session.get(ScheduleSlot, three.id).is_active is True
    assert _status(session, noon_match.id) == "IN_PROGRESS"
    snap = client.get(f"/api/desk/tournaments/{tournament.id}/snapshot?version_id={version.id}").json()
    assert [row for row in snap["court_availability"] if row["court_number"] == 9] == []


def test_specific_end_blocks_the_next_match_and_leaves_the_current_one_playing(client, session: Session, monkeypatch):
    tournament, version, event = _tournament(session, "Palm Springs 2026 (Copy)")
    early = _slot(session, tournament, version, 1, time(9, 0), time(10, 0))
    noon = _slot(session, tournament, version, 9, time(12, 0), time(13, 0))
    one = _slot(session, tournament, version, 9, time(13, 0), time(14, 0))
    _slot(session, tournament, version, 9, time(15, 0), time(16, 0))
    _match(session, tournament, version, event, early, "EARLY", 11)
    playing = _match(session, tournament, version, event, noon, "NOON", 13)
    later = _match(session, tournament, version, event, one, "ONE", 15)
    session.commit()

    start_day(session, tournament, version, DAY)
    set_test_clock(session, tournament, version, DAY, time(11, 45))
    session.commit()
    monkeypatch.setattr("app.services.sms_automation.SmsAutomationEngine", _NoTexts)
    opened = client.post(
        f"/api/desk/tournaments/{tournament.id}/court-availability",
        json={
            "version_id": version.id,
            "day_date": "2026-12-04",
            "court_number": 9,
            "scope": "now",
            "end_time": "12:30",
        },
    )
    assert opened.status_code == 200, opened.text
    assert _status(session, playing.id) == "IN_PROGRESS"

    playing_row = session.get(Match, playing.id)
    playing_row.runtime_status = "FINAL"
    session.add(playing_row)
    session.commit()
    set_test_clock(session, tournament, version, DAY, time(12, 45))
    session.commit()
    assert _status(session, later.id) == "SCHEDULED"
    assert _court(session, later.id) == 9
    session.expire_all()
    assert session.get(ScheduleSlot, one.id).is_active is True
    closure = session.exec(select(CourtAvailabilityClosure).where(CourtAvailabilityClosure.court_number == 9)).one()
    assert closure.start_time == time(12, 30)
    assert closure.end_time == time(16, 0)


def test_real_tournament_uses_local_time_and_a_copy_keeps_its_clock(session: Session):
    real, real_version, _event = _tournament(session, "Palm Springs 2026")
    copy, copy_version, event = _tournament(session, "Palm Springs 2026 (Copy)")
    early = _slot(session, copy, copy_version, 1, time(9, 0), time(10, 0))
    _match(session, copy, copy_version, event, early, "EARLY", 21)
    session.commit()
    start_day(session, copy, copy_version, DAY)
    set_test_clock(session, copy, copy_version, DAY, time(11, 30))
    session.commit()

    local = operational_clock(
        session,
        real,
        real_version,
        DAY,
        now=datetime(2026, 12, 4, 18, 30, tzinfo=timezone.utc),
    )
    simulated = operational_clock(
        session,
        copy,
        copy_version,
        DAY,
        now=datetime(2026, 12, 4, 18, 30, tzinfo=timezone.utc),
    )
    assert local == time(10, 30)
    assert simulated == time(11, 30)
    with pytest.raises(ValueError, match="Start the day"):
        operational_clock(session, copy, copy_version, date(2026, 12, 5))
