from datetime import date, datetime, time, timezone

from sqlalchemy import text
from sqlmodel import Session

from app.models.event import Event
from app.models.match import Match
from app.models.match_assignment import MatchAssignment
from app.models.schedule_slot import ScheduleSlot
from app.models.schedule_version import ScheduleVersion
from app.models.team import Team
from app.models.temporary_player_lookup import TemporaryPlayerLookup
from app.models.tournament import Tournament
from app.models.tournament_import import TournamentImport
from app.services.canonical_teams import SnapshotPlayer, SnapshotTeam
from app.services.towel_inventory import load_towel_inventory
from app.services.towel_roster import _prefer_existing, reconcile_towel_roster


def _player(rw_id: str, name: str, color: str | None) -> SnapshotPlayer:
    return SnapshotPlayer(rw_id=rw_id, name=name, rating=4.0, towel_color=color, identity_status="confirmed")


def _team(key: str, left: SnapshotPlayer, right: SnapshotPlayer, full: str) -> SnapshotTeam:
    return SnapshotTeam(
        team_key=key,
        draw_kind="womens",
        draw_label="Women's A",
        player1=left,
        player2=right,
        team_rating=8.0,
        rating_status="complete",
        status="Confirmed",
        bucket="active",
        full_name=full,
        display_name=full,
    )


def test_shared_first_names_keep_separate_rwos_colors_and_reconcile(session: Session):
    tournament = Tournament(
        name="Palm Springs copy",
        location="Test",
        timezone="America/New_York",
        start_date=date(2026, 3, 20),
        end_date=date(2026, 3, 22),
    )
    session.add(tournament)
    session.commit()
    session.refresh(tournament)
    womens = Event(tournament_id=tournament.id, category="womens", name="Women's A", team_count=2, draw_status="final")
    mixed = Event(tournament_id=tournament.id, category="mixed", name="Mixed A", team_count=1, draw_status="final")
    session.add(womens)
    session.add(mixed)
    session.commit()
    session.refresh(womens)
    session.refresh(mixed)
    heather_a = Team(
        event_id=womens.id,
        name="Heather Borreca / Jill Kuzia",
        display_name="Heather / Jill",
        source_team_key="10623/10624",
    )
    heather_b = Team(
        event_id=womens.id,
        name="Heather Evetts / Amy Moore",
        display_name="Heather / Amy",
        source_team_key="10625/10626",
    )
    mixed_team = Team(
        event_id=mixed.id,
        name="Heather Borreca / Sam Patel",
        display_name="Heather / Sam",
        source_team_key="10623/30001",
    )
    o_brien = Team(
        event_id=womens.id,
        name="Mary-Jane O'Brien / Ann Smith",
        display_name="Mary-Jane / Ann",
        source_team_key="40001/40002",
    )
    session.add(heather_a)
    session.add(heather_b)
    session.add(mixed_team)
    session.add(o_brien)
    session.commit()
    version = ScheduleVersion(tournament_id=tournament.id, version_number=1, status="final")
    session.add(version)
    session.commit()
    session.refresh(version)
    early = ScheduleSlot(
        tournament_id=tournament.id,
        schedule_version_id=version.id,
        day_date=date(2026, 3, 20),
        start_time=time(8, 0),
        end_time=time(9, 0),
        court_number=1,
        court_label="1",
        block_minutes=60,
    )
    late = ScheduleSlot(
        tournament_id=tournament.id,
        schedule_version_id=version.id,
        day_date=date(2026, 3, 21),
        start_time=time(10, 0),
        end_time=time(11, 0),
        court_number=1,
        court_label="1",
        block_minutes=60,
    )
    session.add(early)
    session.add(late)
    session.commit()
    session.refresh(early)
    session.refresh(late)
    first = Match(
        tournament_id=tournament.id,
        event_id=womens.id,
        schedule_version_id=version.id,
        match_code="W_R1_01",
        match_type="MAIN",
        round_number=1,
        sequence_in_round=1,
        duration_minutes=60,
        team_a_id=heather_a.id,
        team_b_id=heather_b.id,
        placeholder_side_a="A",
        placeholder_side_b="B",
        runtime_status="FINAL",
    )
    second = Match(
        tournament_id=tournament.id,
        event_id=mixed.id,
        schedule_version_id=version.id,
        match_code="M_R1_01",
        match_type="MAIN",
        round_number=1,
        sequence_in_round=1,
        duration_minutes=60,
        team_a_id=mixed_team.id,
        placeholder_side_a="A",
        placeholder_side_b="TBD",
    )
    session.add(first)
    session.add(second)
    session.commit()
    session.refresh(first)
    session.refresh(second)
    session.add(MatchAssignment(schedule_version_id=version.id, match_id=first.id, slot_id=early.id))
    session.add(MatchAssignment(schedule_version_id=version.id, match_id=second.id, slot_id=late.id))
    session.add(
        TemporaryPlayerLookup(
            tournament_id=tournament.id,
            source_name="Heather",
            normalized_name="heather",
            towel_color="Orange",
            source_rw_id=None,
        )
    )
    session.add(
        TournamentImport(
            tournament_id=tournament.id,
            source_tournament_id=3599,
            event_name="Palm Springs copy",
            event_date="2026-03-20",
            source_hash="hash",
            plan_status="imported",
            snapshot_json=__import__("json").dumps(
                [
                    _team(
                        "10623/10624",
                        _player("10623", "Heather Borreca", "Blue"),
                        _player("10624", "Jill Kuzia", "Red"),
                        "Heather Borreca / Jill Kuzia",
                    ).to_dict(),
                    _team(
                        "10625/10626",
                        _player("10625", "Heather Evetts", "Green"),
                        _player("10626", "Amy Moore", None),
                        "Heather Evetts / Amy Moore",
                    ).to_dict(),
                    _team(
                        "10623/30001",
                        _player("10623", "Heather Borreca", "Blue"),
                        _player("30001", "Sam Patel", "Gold"),
                        "Heather Borreca / Sam Patel",
                    ).to_dict(),
                    _team(
                        "40001/40002",
                        _player("40001", "Mary-Jane O'Brien", "Pink"),
                        _player("40002", "Ann Smith", "Pink"),
                        "Mary-Jane O'Brien / Ann Smith",
                    ).to_dict(),
                ]
            ),
        )
    )
    session.commit()

    inventory = load_towel_inventory(session, tournament.id, version_id=version.id)
    by_name = {row["name"]: row for row in inventory["players"]}
    assert set(by_name) == {
        "Heather Borreca",
        "Jill Kuzia",
        "Heather Evetts",
        "Amy Moore",
        "Sam Patel",
        "Mary-Jane O'Brien",
        "Ann Smith",
    }
    assert by_name["Heather Borreca"]["towelColor"] == "Blue"
    assert by_name["Heather Evetts"]["towelColor"] == "Green"
    assert by_name["Amy Moore"]["status"] == "missing"
    assert by_name["Amy Moore"]["towelColor"] is None
    assert by_name["Amy Moore"]["reason"] == "The matching RW-OS record has no towel color."
    assert by_name["Amy Moore"]["partner"] == "Heather Evetts"
    assert by_name["Amy Moore"]["division"] == "Women's A"
    assert by_name["Mary-Jane O'Brien"]["towelColor"] == "Pink"
    assert by_name["Heather Borreca"]["firstMatchLabel"].startswith("2026-03-20")
    assert by_name["Sam Patel"]["firstMatchLabel"].startswith("2026-03-21")
    assert by_name["Mary-Jane O'Brien"]["firstMatchKey"] == "unscheduled"
    summary = inventory["summary"]
    assert summary["uniquePlayers"] == 7
    assert summary["assigned"] == 6
    assert summary["missing"] == 1
    assert summary["assigned"] + summary["missing"] == summary["uniquePlayers"]
    assert sum(color["count"] for color in inventory["colors"]) == summary["assigned"]
    assert sum(slot["total"] for slot in inventory["slots"]) == summary["assigned"]
    assert inventory["reconciled"] is True
    again = load_towel_inventory(session, tournament.id, version_id=version.id)
    assert again["summary"] == summary


def test_manual_color_is_kept_until_verified_rwos_color_supersedes_it(session: Session):
    from app.services.towel_inventory import assign_manual_towel_color, match_player_to_rwos, retry_rwos_towel_matches

    tournament = Tournament(
        name="Exception copy",
        location="Test",
        timezone="America/New_York",
        start_date=date(2026, 3, 20),
        end_date=date(2026, 3, 22),
    )
    session.add(tournament)
    session.commit()
    session.refresh(tournament)
    event = Event(tournament_id=tournament.id, category="womens", name="Women's B", team_count=1, draw_status="final")
    session.add(event)
    session.commit()
    session.refresh(event)
    team = Team(
        event_id=event.id,
        name="Amy Moore / Jill Kuzia",
        display_name="Amy / Jill",
        source_team_key="10626/10624",
    )
    session.add(team)
    session.commit()
    session.add(
        TournamentImport(
            tournament_id=tournament.id,
            source_tournament_id=3599,
            event_name="Exception copy",
            event_date="2026-03-20",
            source_hash="hash",
            plan_status="imported",
            snapshot_json=__import__("json").dumps(
                [
                    _team(
                        "10626/10624",
                        _player("10626", "Amy Moore", None),
                        _player("10624", "Jill Kuzia", "Red"),
                        "Amy Moore / Jill Kuzia",
                    ).to_dict()
                ]
            ),
        )
    )
    session.commit()

    before = load_towel_inventory(session, tournament.id)
    amy = next(row for row in before["players"] if row["name"] == "Amy Moore")
    assert amy["status"] == "missing"
    assert len(before["players"]) == 2

    assigned = assign_manual_towel_color(session, tournament.id, amy["identity"], "Pink")
    amy = next(row for row in assigned["players"] if row["name"] == "Amy Moore")
    assert amy["towelColor"] == "Pink"
    assert amy["colorSource"] == "manual"
    assert amy["status"] == "assigned"
    assert assigned["summary"]["missing"] == 0
    assert assigned["summary"]["uniquePlayers"] == 2
    assert assigned["reconciled"] is True

    def failed_download(_imported):
        raise RuntimeError("RW-OS unavailable")

    kept = retry_rwos_towel_matches(session, tournament.id, fetcher=failed_download)
    amy = next(row for row in kept["players"] if row["name"] == "Amy Moore")
    assert kept["sync"]["ok"] is False
    assert amy["towelColor"] == "Pink"

    def navy_download(_imported):
        return {
            "teams": [
                _team(
                    "10626/10624",
                    _player("10626", "Amy Moore", "Navy"),
                    _player("10624", "Jill Kuzia", "Red"),
                    "Amy Moore / Jill Kuzia",
                ).to_dict()
            ]
        }

    superseded = retry_rwos_towel_matches(session, tournament.id, fetcher=navy_download)
    amy = next(row for row in superseded["players"] if row["name"] == "Amy Moore")
    assert amy["towelColor"] == "Navy"
    assert amy["colorSource"] == "rwos"
    assert "Pink" in amy["conflict"]
    assert superseded["summary"]["missing"] == 0
    assert any(item["name"] == "Amy Moore" for item in superseded["discrepancies"])

    blank = load_towel_inventory(session, tournament.id)
    other = next(row for row in blank["players"] if row["name"] == "Jill Kuzia")
    linked = match_player_to_rwos(session, tournament.id, other["identity"], "10626")
    jill = next(row for row in linked["players"] if row["name"] == "Jill Kuzia")
    assert jill["towelColor"] == "Navy"
    assert jill["colorSource"] == "rwos"
    assert linked["summary"]["uniquePlayers"] == linked["summary"]["assigned"]


def test_mixed_timestamp_rows_still_reconcile(session: Session):
    tournament = Tournament(
        name="Timestamp mix",
        location="Test",
        timezone="America/New_York",
        start_date=date(2026, 3, 20),
        end_date=date(2026, 3, 22),
    )
    session.add(tournament)
    session.commit()
    session.refresh(tournament)
    event = Event(tournament_id=tournament.id, category="womens", name="Women's A", team_count=1, draw_status="final")
    session.add(event)
    session.commit()
    session.refresh(event)
    session.add(
        Team(
            event_id=event.id,
            name="Heather Borreca / Jill Kuzia",
            display_name="Heather / Jill",
            source_team_key="10623/10624",
            player1_cellphone="5551112222",
        )
    )
    naive = TemporaryPlayerLookup(
        tournament_id=tournament.id,
        source_name="Heather Borreca",
        normalized_name="heather borreca",
        towel_color="Blue",
        source="rwos-import",
        updated_at=datetime(2026, 1, 1, 12, 0, 0),
        created_at=datetime(2026, 1, 1, 12, 0, 0),
    )
    aware = TemporaryPlayerLookup(
        tournament_id=tournament.id,
        source_name="Heather Borreca",
        normalized_name="heather borreca",
        towel_color="",
        source="roster",
        updated_at=datetime(2026, 2, 1, 12, 0, 0, tzinfo=timezone.utc),
        created_at=datetime(2026, 2, 1, 12, 0, 0, tzinfo=timezone.utc),
    )
    session.add(naive)
    session.add(aware)
    session.commit()
    session.refresh(naive)
    session.refresh(aware)
    naive.updated_at = datetime(2026, 1, 1, 12, 0, 0)
    aware.updated_at = datetime(2026, 2, 1, 12, 0, 0, tzinfo=timezone.utc)
    naive.towel_color = "Blue"
    aware.towel_color = "Blue"

    assert _prefer_existing(aware, naive) is aware
    assert _prefer_existing(naive, aware) is aware
    reconcile_towel_roster(session, tournament.id)
    inventory = load_towel_inventory(session, tournament.id)
    heather = next(row for row in inventory["players"] if row["name"] == "Heather Borreca")
    assert heather["towelColor"] == "Blue"
    assert inventory["summary"]["uniquePlayers"] == 2


def test_reconcile_does_not_copy_rw_id_onto_a_second_row(session: Session):
    tournament = Tournament(
        name="Duplicate towel rows",
        location="Test",
        timezone="America/New_York",
        start_date=date(2026, 3, 20),
        end_date=date(2026, 3, 22),
    )
    session.add(tournament)
    session.commit()
    session.refresh(tournament)
    event = Event(tournament_id=tournament.id, category="womens", name="Women's A", team_count=1, draw_status="final")
    session.add(event)
    session.commit()
    session.refresh(event)
    session.add(
        Team(
            event_id=event.id,
            name="Heather Borreca / Jill Kuzia",
            display_name="Heather / Jill",
            source_team_key="10623/10624",
        )
    )
    session.add(
        TemporaryPlayerLookup(
            tournament_id=tournament.id,
            source_name="Heather Borreca",
            normalized_name="heather borreca",
            towel_color="",
            source="rwos-import",
            source_team_key="old/key",
            lineup_slot=1,
            source_rw_id="10623",
        )
    )
    session.add(
        TemporaryPlayerLookup(
            tournament_id=tournament.id,
            source_name="Heather Borreca",
            normalized_name="heather borreca",
            towel_color="Blue",
            source="roster",
            source_team_key="10623/10624",
            lineup_slot=1,
        )
    )
    session.commit()
    session.connection().execute(
        text(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_towel_source_rw_id "
            "ON temporary_player_lookup (tournament_id, source_rw_id) "
            "WHERE source_rw_id IS NOT NULL"
        )
    )
    session.commit()

    reconcile_towel_roster(session, tournament.id)
    session.commit()
    inventory = load_towel_inventory(session, tournament.id)
    heather = next(row for row in inventory["players"] if row["name"] == "Heather Borreca")
    assert heather["towelColor"] == "Blue"
