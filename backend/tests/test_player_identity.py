"""Player records are never associated by a first name, a last name, or the first guess."""

from types import SimpleNamespace

from app.routes.desk import _player_identity_key, _resolve_lookup_player_ids
from app.services.person_names import roster_names_match
from app.services.player_roster_sync import resolve_roster_player_for_slot
from app.services.rw_os_roster_projection import _snapshot_name_match
from app.services.towel_roster import exact_person_name, names_are_exact_person_match


def _player(player_id, full_name, phone=None, email=None):
    return SimpleNamespace(
        id=player_id,
        full_name=full_name,
        display_name=full_name.split(",")[0],
        phone_e164=phone,
        email=email,
    )


def test_same_first_name_is_not_the_same_player():
    assert not roster_names_match("Heather", "Heather Borreca")
    assert not roster_names_match("Heather Borreca", "Heather Evetts")
    assert roster_names_match("Heather Borreca, Alpharetta, GA", "Heather Borreca")


def test_same_last_name_is_not_the_same_player():
    assert not roster_names_match("Borreca", "Heather Borreca")
    assert not roster_names_match("Lisa Jones", "Heather Jones")


def test_duplicate_full_name_is_not_chosen_by_phone():
    from app.services.player_identity import resolve_player_identity

    left = _player(1, "Alex Bose", phone="+15551110001")
    right = _player(2, "Alex Bose", phone="+15551110002")
    assert resolve_roster_player_for_slot(
        players=[left, right],
        links=[],
        team_id=1,
        slot_name="Alex Bose",
        slot_phone="+15551110001",
    ) is None
    decision = resolve_player_identity([left, right], full_name="Alex Bose", phone="+15551110001")
    assert decision.player_id is None
    assert decision.status == "ambiguous"
    by_id = resolve_player_identity([left, right], player_id=1)
    assert by_id.player_id == 1


def test_identical_full_names_stay_separate_people():
    left = _player(1, "Alex Bose")
    right = _player(2, "Alex Bose")
    assert resolve_roster_player_for_slot(
        players=[left, right],
        links=[],
        team_id=1,
        slot_name="Alex Bose",
        slot_phone=None,
    ) is None
    assert _player_identity_key("Alex Bose") == _player_identity_key("Alex Bose")
    assert _player_identity_key("Mary Ann Smith") != _player_identity_key("Mary Smith")


def test_punctuation_and_compound_surnames_stay_intact():
    assert exact_person_name("Mary-Jane O'Brien") == "mary-jane o'brien"
    assert names_are_exact_person_match("Mary-Jane O'Brien", "mary-jane o'brien")
    assert not names_are_exact_person_match("Mary Jane OBrien", "Mary-Jane O'Brien")
    assert roster_names_match("Mary-Jane O'Brien", "O'Brien, Mary-Jane")
    assert not roster_names_match("Mary Jane", "Mary-Jane O'Brien")
    assert roster_names_match("Ana Maria de la Cruz", "Ana Maria de la Cruz")
    assert not roster_names_match("Ana", "Ana Maria de la Cruz")


def test_multi_division_player_uses_one_identity_key():
    assert _player_identity_key("Heather Borreca, Alpharetta, GA") == _player_identity_key("Heather Borreca")


def test_phone_does_not_override_a_different_full_name():
    borreca = _player(1, "Heather Borreca", phone="+15551110001")
    evetts = _player(2, "Heather Evetts", phone="+15551110002")
    resolved = resolve_roster_player_for_slot(
        players=[borreca, evetts],
        links=[],
        team_id=1,
        slot_name="Heather Evetts",
        slot_phone="+15551110001",
    )
    assert resolved is None


def test_ambiguous_email_is_not_the_first_player():
    first = _player(1, "Amy Moore", email="shared@example.com")
    second = _player(2, "Amy Rosa", email="shared@example.com")
    assert resolve_roster_player_for_slot(
        players=[first, second],
        links=[],
        team_id=1,
        slot_name="Amy Moore",
        slot_phone=None,
        slot_email="shared@example.com",
    ) is first
    assert resolve_roster_player_for_slot(
        players=[first, second],
        links=[],
        team_id=1,
        slot_name="Amy Someone",
        slot_phone=None,
        slot_email="shared@example.com",
    ) is None


def test_placeholder_partner_does_not_match_by_first_name_prefix():
    team = SimpleNamespace(
        name="Heather / TBD",
        display_name="Heather / TBD",
        source_team_key="tbd",
        player1_rw_id=None,
        player2_rw_id=None,
    )
    borreca = SimpleNamespace(
        team_key="1/2",
        player1=SimpleNamespace(name="Heather Borreca", rw_id="1"),
        player2=SimpleNamespace(name="Jill Kuzia", rw_id="2"),
    )
    evetts = SimpleNamespace(
        team_key="3/4",
        player1=SimpleNamespace(name="Heather Evetts", rw_id="3"),
        player2=SimpleNamespace(name="Tracey Berta", rw_id="4"),
    )
    assert _snapshot_name_match(team, [borreca, evetts]) is None
    assert _snapshot_name_match(team, [borreca]) is None


def test_first_name_plus_unique_email_is_not_a_match():
    from app.services.player_identity import resolve_player_identity

    darlene = _player(1, "Darlene Oldenberg", phone="+15551110009", email="darlene@example.com")
    resolved = resolve_roster_player_for_slot(
        players=[darlene],
        links=[],
        team_id=1,
        slot_name="Darlene",
        slot_phone=None,
        slot_email="darlene@example.com",
    )
    assert resolved is None
    decision = resolve_player_identity(
        [darlene],
        full_name="Darlene",
        email="darlene@example.com",
    )
    assert decision.player_id is None
    assert decision.needs_review is True
    confirmed = resolve_player_identity(
        [darlene],
        full_name="Darlene Oldenberg",
        email="darlene@example.com",
    )
    assert confirmed.player_id == 1


def test_abbreviation_middle_name_and_partial_surname_do_not_match():
    assert not roster_names_match("H. Borreca", "Heather Borreca")
    assert not roster_names_match("Heather B", "Heather Borreca")
    assert not roster_names_match("Mary Smith", "Mary Ann Smith")
    assert not roster_names_match("Mary A Smith", "Mary Ann Smith")
    assert not roster_names_match("Heather Borreca Jr", "Heather Borreca")
    assert roster_names_match("Mary-Jane O'Brien", "O'Brien, Mary-Jane")
    assert not roster_names_match("Mary Jane O'Brien", "Mary-Jane O'Brien")
    assert not roster_names_match("Ana Cruz", "Ana Maria de la Cruz")
    assert not roster_names_match("Heather", "Heather")
    assert not roster_names_match("Borreca", "Borreca")


def test_shared_phone_keeps_both_players_and_does_not_pick_one():
    from app.services.player_identity import index_by_contact, resolve_player_identity

    borreca = _player(1, "Heather Borreca", phone="+15551110001")
    evetts = _player(2, "Heather Evetts", phone="+15551110001")
    owners = index_by_contact([borreca, evetts], "phone_e164")
    assert [player.id for player in owners["+15551110001"]] == [1, 2]
    shared = resolve_player_identity([borreca, evetts], full_name="Heather", phone="+15551110001")
    assert shared.player_id is None
    assert shared.needs_review is True
    confirmed = resolve_player_identity([borreca, evetts], full_name="Heather Evetts", phone="+15551110001")
    assert confirmed.player_id == 2
    assert confirmed.needs_review is False


def test_shared_email_uses_the_full_name():
    from app.services.player_identity import resolve_player_identity

    moore = _player(1, "Amy Moore", email="Shared@Example.com")
    rosa = _player(2, "Amy Rosa", email="shared@example.com")
    assert resolve_player_identity([moore, rosa], full_name="Amy Rosa", email="SHARED@example.com").player_id == 2
    ambiguous = resolve_player_identity([moore, rosa], full_name="Amy Someone", email="shared@example.com")
    assert ambiguous.player_id is None
    assert ambiguous.status == "conflict"


def test_official_photo_key_is_the_team_not_a_first_name():
    from app.services.team_photo_storage import official_object_key

    borreca = official_object_key(18, 241, "upload-heather-a1")
    evetts = official_object_key(18, 242, "upload-heather-b1")
    assert borreca == "team-photos/18/241/upload-heather-a1.jpg"
    assert evetts == "team-photos/18/242/upload-heather-b1.jpg"
    assert borreca != evetts


def test_text_recipient_for_a_shared_first_name_uses_that_players_phone():
    borreca = _player(1, "Heather Borreca", phone="+15551110001")
    evetts = _player(2, "Heather Evetts", phone="+15551110002")
    chosen = resolve_roster_player_for_slot(
        players=[borreca, evetts],
        links=[],
        team_id=9,
        slot_name="Heather Evetts",
        slot_phone="+15551110002",
    )
    assert chosen is evetts
    assert chosen.phone_e164 == "+15551110002"


def test_lookup_import_does_not_attach_a_first_name(session):
    from app.models.player import Player
    from app.models.tournament import Tournament
    from datetime import date

    tournament = Tournament(
        name="Identity",
        location="Test",
        timezone="America/New_York",
        start_date=date(2026, 3, 20),
        end_date=date(2026, 3, 22),
    )
    session.add(tournament)
    session.commit()
    session.refresh(tournament)
    session.add(Player(tournament_id=tournament.id, full_name="Heather Borreca", display_name="Heather"))
    session.commit()
    resolved = _resolve_lookup_player_ids(
        session,
        tournament.id,
        [{"source_name": "Heather", "towel_color": "Blue", "source_phone": None, "source_email": None}],
    )
    assert resolved[0]["player_id"] is None
