"""The shared-phone index change keeps every existing row."""

from datetime import date

from sqlalchemy import text
from sqlmodel import select

from app.db_schema_patch import ensure_shared_player_contacts
from app.models.player import Player
from app.models.player_note import PlayerNote
from app.models.team import Team
from app.models.team_photo import TeamOfficialPhoto
from app.models.team_player import TeamPlayer
from app.models.temporary_player_lookup import TemporaryPlayerLookup
from app.models.tournament import Tournament
from app.models.event import Event


def test_shared_phone_migration_preserves_rows_and_allows_a_second_player(session):
    tournament = Tournament(
        name="Migration",
        location="Test",
        timezone="America/New_York",
        start_date=date(2026, 3, 1),
        end_date=date(2026, 3, 2),
    )
    session.add(tournament)
    session.commit()
    session.refresh(tournament)
    event = Event(tournament_id=tournament.id, category="mixed", name="Mixed", team_count=1)
    session.add(event)
    session.commit()
    session.refresh(event)
    team = Team(event_id=event.id, name="Heather Borreca / Jill Kuzia", seed=1)
    session.add(team)
    session.commit()
    session.refresh(team)
    heather = Player(
        tournament_id=tournament.id,
        full_name="Heather Borreca",
        phone_e164="+15551110001",
        email="heather.borreca@example.com",
    )
    session.add(heather)
    session.commit()
    session.refresh(heather)
    session.add(TeamPlayer(team_id=team.id, player_id=heather.id, lineup_slot=1))
    session.add(PlayerNote(tournament_id=tournament.id, player_id=heather.id, body="Keep this note"))
    session.add(
        TemporaryPlayerLookup(
            tournament_id=tournament.id,
            player_id=heather.id,
            source_name="Heather Borreca",
            normalized_name="heather borreca",
            towel_color="Lime",
        )
    )
    session.add(
        TeamOfficialPhoto(
            tournament_id=tournament.id,
            team_id=team.id,
            storage_key=f"team-photos/{tournament.id}/{team.id}/upload-keep01.jpg",
            content_type="image/jpeg",
            byte_size=10,
        )
    )
    session.commit()

    bind = session.get_bind()
    with bind.begin() as conn:
        conn.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_player_tournament_phone "
                "ON player (tournament_id, phone_e164)"
            )
        )
    ensure_shared_player_contacts(bind)

    session.expire_all()
    kept = session.get(Player, heather.id)
    assert kept is not None
    assert kept.full_name == "Heather Borreca"
    assert kept.phone_e164 == "+15551110001"
    assert kept.email == "heather.borreca@example.com"
    assert session.exec(select(TeamPlayer).where(TeamPlayer.player_id == heather.id)).one().team_id == team.id
    assert session.exec(select(PlayerNote).where(PlayerNote.player_id == heather.id)).one().body == "Keep this note"
    towel = session.exec(
        select(TemporaryPlayerLookup).where(TemporaryPlayerLookup.player_id == heather.id)
    ).one()
    assert towel.towel_color == "Lime"
    photo = session.exec(select(TeamOfficialPhoto).where(TeamOfficialPhoto.team_id == team.id)).one()
    assert photo.storage_key.endswith(f"/{team.id}/upload-keep01.jpg")

    session.add(
        Player(
            tournament_id=tournament.id,
            full_name="Heather Evetts",
            phone_e164="+15551110001",
            email="heather.evetts@example.com",
        )
    )
    session.commit()
    both = session.exec(select(Player).where(Player.tournament_id == tournament.id)).all()
    assert sorted(player.full_name for player in both) == ["Heather Borreca", "Heather Evetts"]
    assert {player.phone_e164 for player in both} == {"+15551110001"}


def test_sqlite_backup_then_shared_phone_migration_keeps_the_original(tmp_path):
    """A consistent backup, not a file copy, is what gets migrated."""
    import sqlite3

    from sqlalchemy import create_engine

    source = tmp_path / "live.db"
    backup = tmp_path / "pre-identity.db"
    raw = sqlite3.connect(source)
    raw.execute("CREATE TABLE player (id INTEGER PRIMARY KEY, tournament_id INTEGER, full_name TEXT, phone_e164 TEXT, email TEXT)")
    raw.execute(
        "CREATE UNIQUE INDEX uq_player_tournament_phone ON player (tournament_id, phone_e164)"
    )
    raw.execute(
        "INSERT INTO player (id, tournament_id, full_name, phone_e164, email) VALUES (1, 18, 'Heather Borreca', '+15551110001', 'a@example.com')"
    )
    raw.commit()
    saved = sqlite3.connect(backup)
    raw.backup(saved)
    saved.close()
    raw.execute(
        "INSERT INTO player (id, tournament_id, full_name, phone_e164, email) VALUES (2, 18, 'After Backup', '+15551119999', 'later@example.com')"
    )
    raw.commit()
    raw.close()

    ensure_shared_player_contacts(create_engine(f"sqlite:///{backup.as_posix()}"))
    migrated = sqlite3.connect(backup)
    migrated.execute(
        "INSERT INTO player (id, tournament_id, full_name, phone_e164, email) VALUES (3, 18, 'Heather Evetts', '+15551110001', 'b@example.com')"
    )
    migrated.commit()
    names = [row[0] for row in migrated.execute("SELECT full_name FROM player ORDER BY id")]
    phones = [row[0] for row in migrated.execute("SELECT phone_e164 FROM player ORDER BY id")]
    migrated.close()
    assert names == ["Heather Borreca", "Heather Evetts"]
    assert phones == ["+15551110001", "+15551110001"]

    # Activity recorded on the live file after the backup is not in the backup.
    live = sqlite3.connect(source)
    live_names = [row[0] for row in live.execute("SELECT full_name FROM player ORDER BY id")]
    live.close()
    assert live_names == ["Heather Borreca", "After Backup"]
