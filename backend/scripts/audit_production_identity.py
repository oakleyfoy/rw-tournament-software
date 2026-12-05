"""Read-only Palm Springs identity audit.

Run on the Render shell. Nothing is deployed and the database is not copied.

    python - /data/tournament.db 18 <<'PY'
    ...paste this file...
    PY

The script opens SQLite read-only. It does not update rows, sync RW-OS,
rebuild draws, or send texts. Phone numbers and email addresses are never
printed. A value is verified only against RW-OS or a checked identifier.
A value that merely exists is present. A missing authority is cannot_verify.
Text eligibility calls the application's decide_recipient function.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from collections import defaultdict


def connect_readonly(path: str) -> sqlite3.Connection:
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only = ON")
    return connection


def columns(connection: sqlite3.Connection, table: str) -> set[str]:
    if not table_exists(connection, table):
        return set()
    return {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}


def table_exists(connection: sqlite3.Connection, table: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table,),
    ).fetchone()
    return row is not None


def rows(connection: sqlite3.Connection, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
    return connection.execute(sql, args).fetchall()


def contact_evidence(local: str | None, authoritative: str | None, authority_available: bool) -> str:
    """verified, present, conflict, missing, or cannot_verify.

    A stored value is not verified when RW-OS is unavailable.
    """
    local_value = (local or "").strip().lower()
    authoritative_value = (authoritative or "").strip().lower()
    if not authority_available:
        if local_value:
            return "present"
        return "cannot_verify"
    if local_value and authoritative_value:
        return "verified" if local_value == authoritative_value else "conflict"
    if local_value:
        return "present"
    return "missing"


def name_parts(value: str | None) -> tuple[str, str]:
    words = [part for part in (value or "").replace(",", " ").split() if part]
    if len(words) >= 2:
        return (" ".join(words[:-1]).casefold(), words[-1].casefold())
    if len(words) == 1:
        return (words[0].casefold(), "")
    return ("", "")


def load_snapshot(connection: sqlite3.Connection, tournament_id: int) -> dict[str, dict]:
    """Stored RW-OS snapshot, keyed by team key. Empty when the import row is absent."""
    if not table_exists(connection, "tournament_import"):
        return {}
    found = rows(
        connection,
        "SELECT snapshot_json FROM tournament_import WHERE tournament_id=? ORDER BY id DESC LIMIT 1",
        (tournament_id,),
    )
    if not found or not found[0]["snapshot_json"]:
        return {}
    try:
        document = json.loads(found[0]["snapshot_json"])
    except json.JSONDecodeError:
        return {}
    teams = document.get("teams") if isinstance(document, dict) else document
    if not isinstance(teams, list):
        return {}
    by_key = {}
    for team in teams:
        if not isinstance(team, dict):
            continue
        key = str(team.get("teamKey") or team.get("team_key") or "")
        if key:
            by_key[key] = team
    return by_key


def snapshot_player(team: dict, slot: int) -> dict:
    raw = team.get(f"player{slot}") if isinstance(team, dict) else None
    return raw if isinstance(raw, dict) else {}


def phone_key(value: str | None) -> str:
    digits = "".join(ch for ch in (value or "") if ch.isdigit())
    if len(digits) == 11 and digits.startswith("1"):
        return digits[1:]
    return digits


def snapshot_rw_id(player: dict) -> str:
    return str(player.get("rw_id") or player.get("rwId") or "").strip()


def name_evidence(full_name: str | None, player_links: list, team_by_id: dict, snapshot: dict) -> str:
    """An RW id or an unambiguous RW-OS full name verifies the player.

    Two words in the stored name are not verification.
    """
    from app.services.person_names import name_identity, roster_names_match

    given, surname = name_identity(full_name)
    saw_authority = False
    for link in player_links:
        team = team_by_id.get(link["team_id"])
        if team is None or "source_team_key" not in team.keys():
            continue
        snap = snapshot.get(team["source_team_key"] or "")
        if not snap:
            continue
        saw_authority = True
        slot = int(link["lineup_slot"] or 0)
        snap_player = snapshot_player(snap, slot)
        slot_rw = ""
        if slot == 1 and "player1_rw_id" in team.keys():
            slot_rw = str(team["player1_rw_id"] or "").strip()
        elif slot == 2 and "player2_rw_id" in team.keys():
            slot_rw = str(team["player2_rw_id"] or "").strip()
        rwos_id = snapshot_rw_id(snap_player)
        rwos_name = snap_player.get("name") or ""
        if slot_rw and rwos_id and slot_rw == rwos_id:
            if surname and roster_names_match(full_name, rwos_name) is False and name_identity(rwos_name)[1]:
                if name_identity(rwos_name)[1] != surname or name_identity(rwos_name)[0] != given:
                    return "conflict"
            return "verified"
        if surname and roster_names_match(full_name, rwos_name):
            return "verified"
    if given and surname:
        return "present" if not saw_authority else "present"
    if not saw_authority:
        return "cannot_verify" if not given else "incomplete"
    return "incomplete"


def towel_evidence(towel_rows: list, snap_player: dict, authority_available: bool) -> str:
    if len(towel_rows) > 1:
        colors = {(row["towel_color"] or "").strip().casefold() for row in towel_rows}
        return "conflict" if len(colors) > 1 else "duplicate"
    if not towel_rows:
        return "missing" if authority_available else "cannot_verify"
    actual = (towel_rows[0]["towel_color"] or "").strip()
    expected = (snap_player.get("towelColor") or snap_player.get("towel_color") or "").strip()
    return contact_evidence(actual, expected, authority_available and bool(snap_player))


def rating_evidence(snap_player: dict, authority_available: bool) -> str:
    """This database stores a combined team rating, not an individual rating.

    The individual comparison is therefore cannot_verify on the local side.
    The RW-OS individual rating is reported on its own.
    """
    if not authority_available:
        return "cannot_verify"
    value = snap_player.get("rating")
    if value is None or str(value).strip() == "":
        return "cannot_verify;rwos_individual=missing"
    return "cannot_verify;rwos_individual=present"


def photo_evidence(rows_for_team: list, tournament_id: int, team_id: int) -> str:
    if len(rows_for_team) > 1:
        return "duplicate"
    if not rows_for_team:
        return "missing"
    key = str(rows_for_team[0]["storage_key"] or "")
    prefix = f"team-photos/{int(tournament_id)}/{int(team_id)}/"
    if ".." in key or not key.startswith(prefix) or not key.endswith(".jpg"):
        return "conflict"
    return "verified"


def audit(connection: sqlite3.Connection, tournament_id: int) -> None:
    tournament = rows(connection, "SELECT id, name FROM tournament WHERE id=?", (tournament_id,))
    if not tournament:
        print(f"TOURNAMENT {tournament_id} NOT_FOUND")
        return
    print(f"TOURNAMENT {tournament[0]['id']} {tournament[0]['name']}")
    print("MODE read-only")

    events = rows(connection, "SELECT id, name FROM event WHERE tournament_id=?", (tournament_id,))
    event_name = {row["id"]: row["name"] for row in events}
    event_ids = list(event_name)
    print(f"EVENTS {len(events)}")

    teams = []
    if event_ids:
        marks = ",".join("?" for _ in event_ids)
        teams = rows(connection, f"SELECT * FROM team WHERE event_id IN ({marks})", tuple(event_ids))
    team_by_id = {row["id"]: row for row in teams}
    print(f"TEAMS {len(teams)} ACTIVE {sum(1 for row in teams if not row['is_defaulted'])}")

    players = rows(connection, "SELECT * FROM player WHERE tournament_id=?", (tournament_id,))
    player_by_id = {row["id"]: row for row in players}
    print(f"PLAYERS {len(players)}")

    team_ids = list(team_by_id)
    links = []
    if team_ids and table_exists(connection, "team_player"):
        marks = ",".join("?" for _ in team_ids)
        links = rows(connection, f"SELECT * FROM team_player WHERE team_id IN ({marks})", tuple(team_ids))
    print(f"LINKS {len(links)}")
    links_by_player = defaultdict(list)
    links_by_team = defaultdict(list)
    for link in links:
        links_by_player[link["player_id"]].append(link)
        links_by_team[link["team_id"]].append(link)

    snapshot = load_snapshot(connection, tournament_id)
    print(f"RWOS_SNAPSHOT_TEAMS {len(snapshot)}")
    if not snapshot:
        print("AUTHORITATIVE_SOURCE unavailable")

    lookups = []
    if table_exists(connection, "temporary_player_lookup"):
        lookups = rows(
            connection,
            "SELECT * FROM temporary_player_lookup WHERE tournament_id=?",
            (tournament_id,),
        )
    notes = []
    if table_exists(connection, "player_note"):
        player_ids = list(player_by_id)
        if player_ids:
            marks = ",".join("?" for _ in player_ids)
            notes = rows(connection, f"SELECT * FROM player_note WHERE player_id IN ({marks})", tuple(player_ids))
    notes_by_player = defaultdict(int)
    for note in notes:
        notes_by_player[note["player_id"]] += 1

    photos = []
    if team_ids and table_exists(connection, "team_official_photo"):
        marks = ",".join("?" for _ in team_ids)
        photos = rows(connection, f"SELECT * FROM team_official_photo WHERE team_id IN ({marks})", tuple(team_ids))
    photos_by_team = defaultdict(list)
    for row in photos:
        photos_by_team[row["team_id"]].append(row)

    matches = []
    if table_exists(connection, "match"):
        matches = rows(connection, "SELECT * FROM match WHERE tournament_id=?", (tournament_id,))
    matches_by_team = defaultdict(list)
    for match in matches:
        if match["team_a_id"]:
            matches_by_team[match["team_a_id"]].append(match["id"])
        if match["team_b_id"]:
            matches_by_team[match["team_b_id"]].append(match["id"])

    logs = []
    if table_exists(connection, "sms_log"):
        logs = rows(connection, "SELECT player_id, team_id FROM sms_log WHERE tournament_id=?", (tournament_id,))
    logs_by_player = defaultdict(int)
    for log in logs:
        if log["player_id"]:
            logs_by_player[log["player_id"]] += 1

    linked_player_ids = {link["player_id"] for link in links}
    orphan_players = [player for player in players if player["id"] not in linked_player_ids]
    dangling_links = [link for link in links if link["player_id"] not in player_by_id]
    print(f"ORPHAN_PLAYERS {len(orphan_players)}")
    for player in orphan_players:
        print(f" ORPHAN_PLAYER id={player['id']} name={player['full_name']}")
    print(f"DANGLING_LINKS {len(dangling_links)}")

    full_name_groups = defaultdict(list)
    first_name_groups = defaultdict(list)
    for player in players:
        given, surname = name_parts(player["full_name"])
        full_name_groups[(given, surname)].append(player)
        if given:
            first_name_groups[given.split()[0]].append(player)
    duplicate_full_names = {key: value for key, value in full_name_groups.items() if key[1] and len(value) > 1}
    print(f"DUPLICATE_FULL_NAMES {len(duplicate_full_names)}")
    for (given, surname), group in sorted(duplicate_full_names.items()):
        print(f" DUPLICATE_FULL_NAME {given} {surname} ids={','.join(str(player['id']) for player in group)}")

    shared_first = {key: value for key, value in first_name_groups.items() if len(value) > 1}
    print(f"SHARED_FIRST_NAME_GROUPS {len(shared_first)} PLAYERS {sum(len(value) for value in shared_first.values())}")

    phone_counts = defaultdict(list)
    email_counts = defaultdict(list)
    for player in players:
        if (player["phone_e164"] or "").strip():
            phone_counts[player["phone_e164"].strip()].append(player["full_name"])
        if (player["email"] or "").strip():
            email_counts[player["email"].strip().lower()].append(player["full_name"])
    print(f"SHARED_PHONE_GROUPS {sum(1 for value in phone_counts.values() if len(value) > 1)}")
    for names in phone_counts.values():
        if len(names) > 1:
            print(f" SHARED_PHONE {' | '.join(names)}")
    print(f"SHARED_EMAIL_GROUPS {sum(1 for value in email_counts.values() if len(value) > 1)}")
    for names in email_counts.values():
        if len(names) > 1:
            print(f" SHARED_EMAIL {' | '.join(names)}")

    counts = defaultdict(int)
    print("PLAYER_REVIEW")
    for player in sorted(players, key=lambda row: (row["full_name"] or "", row["id"])):
        player_links = links_by_player.get(player["id"], [])
        partners = []
        phone_states = []
        email_states = []
        towel_states = []
        report_states = []
        rating_states = []
        for link in player_links:
            team = team_by_id.get(link["team_id"])
            if team is None:
                counts["missing_team"] += 1
                continue
            slot = int(link["lineup_slot"] or 0)
            other = [item for item in links_by_team.get(team["id"], []) if item["player_id"] != player["id"]]
            partner_name = player_by_id[other[0]["player_id"]]["full_name"] if other and other[0]["player_id"] in player_by_id else "MISSING"
            partners.append(f"{event_name.get(team['event_id'], '?')}:{partner_name}")
            snap = snapshot.get(team["source_team_key"] or "") if "source_team_key" in team.keys() else None
            snap_player = snapshot_player(snap, slot) if snap else {}
            authoritative = bool(snap)
            phone_states.append(
                contact_evidence(phone_key(player["phone_e164"]), phone_key(snap_player.get("cellphone")), authoritative)
            )
            email_states.append(contact_evidence(player["email"], snap_player.get("email"), authoritative))
            towel_rows = [
                row
                for row in lookups
                if "source_team_key" in team.keys()
                and row["source_team_key"] == team["source_team_key"]
                and int(row["lineup_slot"] or 0) == slot
            ]
            towel_states.append(towel_evidence(towel_rows, snap_player, authoritative))
            if not towel_rows:
                report_states.append("cannot_verify" if not authoritative else "missing")
            elif len(towel_rows) > 1 and len({(row["report_url"] or "").strip() for row in towel_rows}) > 1:
                report_states.append("conflict")
            else:
                report_states.append("present" if (towel_rows[0]["report_url"] or "").strip() else "missing")
            rating_states.append(rating_evidence(snap_player, authoritative))
        if not player_links:
            phone_states.append("present" if player["phone_e164"] else "cannot_verify")
            email_states.append("present" if player["email"] else "cannot_verify")
        full_name_state = name_evidence(player["full_name"], player_links, team_by_id, snapshot)
        for state in phone_states + email_states + towel_states:
            counts[state] += 1
        print(
            " PLAYER"
            f" id={player['id']}"
            f" name={player['full_name']}"
            f" name_state={full_name_state}"
            f" teams={len(player_links)}"
            f" partners={' ; '.join(partners) or 'none'}"
            f" phone={','.join(phone_states) or 'none'}"
            f" email={','.join(email_states) or 'none'}"
            f" rating={','.join(rating_states) or 'none'}"
            f" towel={','.join(towel_states) or 'none'}"
            f" report={','.join(report_states) or 'none'}"
            f" notes={notes_by_player[player['id']]}"
            f" matches={sum(len(matches_by_team.get(link['team_id'], [])) for link in player_links)}"
            f" texts={logs_by_player[player['id']]}"
        )

    print("SHARED_FIRST_NAME_REVIEW")
    for given, group in sorted(shared_first.items()):
        print(f" FIRST {given} count={len(group)}")
        for player in group:
            surname = name_parts(player["full_name"])[1] or "NO_SURNAME"
            print(f"  id={player['id']} surname={surname} full_name={player['full_name']}")

    print("TEAM_REVIEW")
    for team in sorted(teams, key=lambda row: row["id"]):
        slot_links = sorted(links_by_team.get(team["id"], []), key=lambda row: int(row["lineup_slot"] or 99))
        confirmed = []
        for slot in (1, 2):
            match = [link for link in slot_links if int(link["lineup_slot"] or 0) == slot]
            if not match or match[0]["player_id"] not in player_by_id:
                confirmed.append(f"slot{slot}=missing")
                continue
            person = player_by_id[match[0]["player_id"]]
            confirmed.append(f"slot{slot}={person['full_name']}")
        snap = snapshot.get(team["source_team_key"] or "") if "source_team_key" in team.keys() else None
        individual_ratings = []
        if snap:
            for slot in (1, 2):
                individual_ratings.append(rating_evidence(snapshot_player(snap, slot), True))
        else:
            individual_ratings = ["cannot_verify", "cannot_verify"]
        print(
            " TEAM"
            f" id={team['id']}"
            f" key={team['source_team_key'] if 'source_team_key' in team.keys() else 'unavailable'}"
            f" event={event_name.get(team['event_id'], '?')}"
            f" active={not team['is_defaulted']}"
            f" players={' | '.join(confirmed)}"
            f" photo={photo_evidence(photos_by_team.get(team['id'], []), tournament_id, team['id'])}"
            f" individual_ratings={','.join(individual_ratings)}"
            f" notes={'present' if (team['notes'] or '').strip() else 'none'}"
            f" draw_matches={len(matches_by_team.get(team['id'], []))}"
            f" snapshot={'present' if snap else 'cannot_verify'}"
        )

    text_audit(players, teams, links_by_team, player_by_id, snapshot, matches)
    print("SUMMARY")
    for key in sorted(counts):
        print(f" {key} {counts[key]}")
    print(f"OFFICIAL_PHOTOS {len(photos)}")
    print(f"TOWEL_ROWS {len(lookups)}")
    print(f"NOTES {len(notes)}")
    print(f"MATCHES {len(matches)}")
    print(f"TEXT_LOGS {len(logs)}")
    print("NO_ROWS_CHANGED")


def slot_label(team: sqlite3.Row, slot: int) -> str:
    source = (team["name"] or "").strip()
    if " / " in source:
        parts = [part.strip() for part in source.split(" / ") if part.strip()]
    elif "/" in source:
        parts = [part.strip() for part in source.split("/") if part.strip()]
    else:
        parts = [source] if source else []
    if slot == 1:
        return parts[0] if parts else ""
    return parts[1] if len(parts) > 1 else ""


def text_decision(identity: str, player, snap_player: dict, slot_phone: str | None, slot_rw_id: str) -> tuple[str, str]:
    """Same decide_recipient call the application makes before a text is sent."""
    from app.services.recipient_decision import decide_recipient

    player_name = ""
    player_phone = None
    if player is not None:
        player_name = player["full_name"] if "full_name" in player.keys() else ""
        player_phone = player["phone_e164"] if "phone_e164" in player.keys() else None
    status, _phone, reason = decide_recipient(
        identity_name=identity,
        slot_phone=slot_phone,
        player_name=player_name,
        player_phone=player_phone,
        staff_confirmed=False,
        rwos_name=(snap_player or {}).get("name"),
        rwos_phone=(snap_player or {}).get("cellphone"),
        slot_rw_id=slot_rw_id,
        rwos_rw_id=snapshot_rw_id(snap_player or {}),
    )
    return status, reason


def text_audit(players, teams, links_by_team, player_by_id, snapshot, matches) -> None:
    print("TEXT_ELIGIBILITY")
    counts = defaultdict(int)
    withheld = []
    seen_players = set()
    scheduled_team_ids = set()
    for match in matches:
        status = (match["runtime_status"] or "").upper() if "runtime_status" in match.keys() else ""
        if status == "FINAL":
            continue
        if match["team_a_id"]:
            scheduled_team_ids.add(match["team_a_id"])
        if match["team_b_id"]:
            scheduled_team_ids.add(match["team_b_id"])
    from app.services.recipient_decision import select_slot_player, slot_identity_name

    active_teams = [team for team in teams if not team["is_defaulted"]]
    for team in active_teams:
        snap = snapshot.get(team["source_team_key"] or "") if "source_team_key" in team.keys() else None
        display_name = team["display_name"] if "display_name" in team.keys() else ""
        for slot in (1, 2):
            identity = slot_identity_name(team["name"], display_name, slot)
            snap_player = snapshot_player(snap, slot) if snap else {}
            phone_column = "player1_cellphone" if slot == 1 else "player2_cellphone"
            legacy_column = "p1_cell" if slot == 1 else "p2_cell"
            email_column = "player1_email" if slot == 1 else "player2_email"
            legacy_email = "p1_email" if slot == 1 else "p2_email"
            rw_column = "player1_rw_id" if slot == 1 else "player2_rw_id"
            slot_phone = team[phone_column] if phone_column in team.keys() and team[phone_column] else team[legacy_column] if legacy_column in team.keys() else None
            slot_email = team[email_column] if email_column in team.keys() and team[email_column] else team[legacy_email] if legacy_email in team.keys() else None
            slot_rw_id = str(team[rw_column] or "") if rw_column in team.keys() else ""
            if not identity:
                counts["incomplete_label"] += 1
                withheld.append((team["id"], f"slot {slot}", "incomplete_label", "Team label does not name this player.", team["id"] in scheduled_team_ids))
                continue
            player = select_slot_player(list(player_by_id.values()), identity, slot_phone, slot_email)
            state, reason = text_decision(identity, player, snap_player, slot_phone, slot_rw_id)
            counts[state] += 1
            if state in {"verified", "present"} and player is not None:
                seen_players.add(player["id"])
            if state == "unverified" and not reason:
                counts["no_phone"] += 1
                counts["unverified"] -= 1
                withheld.append((team["id"], identity, "missing_phone", "No phone number is stored.", team["id"] in scheduled_team_ids))
            elif state in {"unverified", "conflict"}:
                withheld.append((team["id"], identity, state, reason, team["id"] in scheduled_team_ids))
    active_slots = len(active_teams) * 2
    reported = (
        counts["verified"]
        + counts["present"]
        + counts["no_phone"]
        + counts["unverified"]
        + counts["conflict"]
        + counts["incomplete_label"]
    )
    print(f"UNIQUE_PLAYERS {len(players)}")
    print(f"ACTIVE_TEAMS {len(active_teams)}")
    print(f"ACTIVE_SLOTS {active_slots}")
    print(f"SLOTS_REPORTED {reported}")
    print(f"SLOTS_INCOMPLETE_LABEL {counts['incomplete_label']}")
    print(f"SLOTS_VERIFIED {counts['verified']}")
    print(f"SLOTS_PRESENT {counts['present']}")
    print(f"SLOTS_MISSING_PHONE {counts['no_phone']}")
    print(f"SLOTS_IDENTITY_REVIEW {counts['unverified']}")
    print(f"SLOTS_CONFLICT {counts['conflict']}")
    print(f"SLOTS_ELIGIBLE {counts['verified'] + counts['present']}")
    print(f"SLOTS_WITHHELD {counts['no_phone'] + counts['unverified'] + counts['conflict'] + counts['incomplete_label']}")
    print(f"PLAYERS_WITH_AN_ELIGIBLE_SLOT {len(seen_players)}")
    print("TEXT_WITHHELD")
    for team_id, identity, state, reason, scheduled in withheld:
        print(f" WITHHELD team={team_id} player={identity} state={state} scheduled_match={scheduled} reason={reason}")
    print("TEXT_WORKFLOWS individual team blast match next_match use the same slot decision")
    print("TEXT_NUMBERS_OMITTED")


def main() -> None:
    path = sys.argv[1] if len(sys.argv) > 1 else "/data/tournament.db"
    tournament_id = int(sys.argv[2]) if len(sys.argv) > 2 else 18
    connection = connect_readonly(path)
    try:
        audit(connection, tournament_id)
    finally:
        connection.close()


if __name__ == "__main__":
    main()
