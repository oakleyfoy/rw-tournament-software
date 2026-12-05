"""Read-only player identity audit.

Open a SQLite file without writing it and compare Teams, players, towels,
photos, notes, and text recipients. This does not send messages and does not
update rows.

Usage:
    python scripts/audit_player_identity.py --db path/to/copy.db --tournament-id 18
"""

from __future__ import annotations

import argparse
import sqlite3
from collections import defaultdict
from pathlib import Path


def connect_readonly(path: Path) -> sqlite3.Connection:
    uri = path.resolve().as_uri() + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only = ON")
    return connection


def _columns(connection: sqlite3.Connection, table: str) -> set[str]:
    rows = connection.execute(f"PRAGMA table_info({table})").fetchall()
    return {row[1] for row in rows}


def _table_exists(connection: sqlite3.Connection, table: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table,),
    ).fetchone()
    return row is not None


def audit(connection: sqlite3.Connection, tournament_id: int) -> dict:
    findings: list[str] = []
    if not _table_exists(connection, "tournament"):
        return {"error": "No tournament table. This file is not a tournament database."}

    tournament = connection.execute(
        "SELECT id, name FROM tournament WHERE id=?",
        (tournament_id,),
    ).fetchone()
    if tournament is None:
        return {"error": f"Tournament {tournament_id} is not in this database."}

    events = connection.execute(
        "SELECT id, name FROM event WHERE tournament_id=?",
        (tournament_id,),
    ).fetchall()
    event_ids = [row["id"] for row in events]
    event_name = {row["id"]: row["name"] for row in events}
    teams = []
    if event_ids:
        marks = ",".join("?" for _ in event_ids)
        teams = connection.execute(
            f"SELECT * FROM team WHERE event_id IN ({marks})",
            event_ids,
        ).fetchall()
    team_ids = [row["id"] for row in teams]

    players = connection.execute(
        "SELECT id, full_name, display_name, phone_e164, email FROM player WHERE tournament_id=?",
        (tournament_id,),
    ).fetchall()
    links = []
    if team_ids and _table_exists(connection, "team_player"):
        marks = ",".join("?" for _ in team_ids)
        links = connection.execute(
            f"SELECT team_id, player_id, lineup_slot FROM team_player WHERE team_id IN ({marks})",
            team_ids,
        ).fetchall()

    phones: dict[str, list[str]] = defaultdict(list)
    emails: dict[str, list[str]] = defaultdict(list)
    for player in players:
        if player["phone_e164"]:
            phones[player["phone_e164"].strip()].append(player["full_name"])
        if player["email"]:
            emails[player["email"].strip().lower()].append(player["full_name"])
    shared_phones = {phone: names for phone, names in phones.items() if len(set(names)) > 1}
    shared_emails = {email: names for email, names in emails.items() if len(set(names)) > 1}
    for names in shared_phones.values():
        findings.append("shared phone needs review: " + " | ".join(sorted(set(names))))
    for names in shared_emails.values():
        findings.append("shared email needs review: " + " | ".join(sorted(set(names))))

    missing_phone_slots = 0
    slot_count = 0
    team_columns = _columns(connection, "team") if teams else set()
    for team in teams:
        for slot, name_field, phone_fields in (
            (1, None, ("player1_cellphone", "p1_cell")),
            (2, None, ("player2_cellphone", "p2_cell")),
        ):
            slot_count += 1
            phone = ""
            for field in phone_fields:
                if field in team_columns and team[field]:
                    phone = str(team[field]).strip()
                    break
            if not phone:
                missing_phone_slots += 1

    photos = []
    if team_ids and _table_exists(connection, "team_official_photo"):
        marks = ",".join("?" for _ in team_ids)
        photos = connection.execute(
            f"SELECT team_id, tournament_id, storage_key FROM team_official_photo WHERE team_id IN ({marks})",
            team_ids,
        ).fetchall()
    for photo in photos:
        key = photo["storage_key"] or ""
        expected = f"team-photos/{tournament_id}/{photo['team_id']}/"
        if expected not in key:
            findings.append(
                f"official photo {photo['team_id']} is not stored under its team id ({key})"
            )
        if photo["tournament_id"] != tournament_id:
            findings.append(f"official photo {photo['team_id']} points at tournament {photo['tournament_id']}")

    notes = 0
    if _table_exists(connection, "player_note"):
        notes = connection.execute(
            "SELECT COUNT(*) FROM player_note WHERE tournament_id=?",
            (tournament_id,),
        ).fetchone()[0]
    team_notes = sum(1 for team in teams if "notes" in team_columns and team["notes"])

    lookups = []
    if _table_exists(connection, "temporary_player_lookup"):
        lookups = connection.execute(
            "SELECT source_name, source_rw_id, towel_color, manual_towel_color, report_url "
            "FROM temporary_player_lookup WHERE tournament_id=?",
            (tournament_id,),
        ).fetchall()
    colored = 0
    for row in lookups:
        if (row["towel_color"] or row["manual_towel_color"] or "").strip():
            colored += 1

    matches = 0
    if _table_exists(connection, "match") and event_ids:
        marks = ",".join("?" for _ in event_ids)
        matches = connection.execute(
            f"SELECT COUNT(*) FROM match WHERE event_id IN ({marks})",
            event_ids,
        ).fetchone()[0]

    return {
        "tournament_id": tournament["id"],
        "tournament_name": tournament["name"],
        "events": len(events),
        "teams": len(teams),
        "players": len(players),
        "team_player_links": len(links),
        "players_with_phone": sum(1 for player in players if player["phone_e164"]),
        "players_with_email": sum(1 for player in players if player["email"]),
        "missing_phone_slots": missing_phone_slots,
        "slot_count": slot_count,
        "shared_phone_groups": len(shared_phones),
        "shared_email_groups": len(shared_emails),
        "official_photos": len(photos),
        "player_notes": notes,
        "team_notes": team_notes,
        "towel_rows": len(lookups),
        "towel_rows_with_color": colored,
        "matches": matches,
        "event_names": [event_name[event_id] for event_id in event_ids],
        "findings": findings,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Read-only player identity audit")
    parser.add_argument("--db", required=True)
    parser.add_argument("--tournament-id", required=True, type=int)
    args = parser.parse_args()
    path = Path(args.db)
    if not path.is_file():
        raise SystemExit(f"Database file not found: {path}")
    connection = connect_readonly(path)
    try:
        report = audit(connection, args.tournament_id)
    finally:
        connection.close()
    if report.get("error"):
        raise SystemExit(report["error"])
    print(f"Tournament {report['tournament_id']}: {report['tournament_name']}")
    print(
        f"Events {report['events']}  Teams {report['teams']}  Players {report['players']}  "
        f"Links {report['team_player_links']}  Matches {report['matches']}"
    )
    print(
        f"Phones {report['players_with_phone']}  Emails {report['players_with_email']}  "
        f"Missing slot phones {report['missing_phone_slots']}/{report['slot_count']}"
    )
    print(
        f"Shared phone groups {report['shared_phone_groups']}  "
        f"Shared email groups {report['shared_email_groups']}"
    )
    print(
        f"Official photos {report['official_photos']}  Player notes {report['player_notes']}  "
        f"Team notes {report['team_notes']}"
    )
    print(f"Towel rows {report['towel_rows']}  With a color {report['towel_rows_with_color']}")
    if not report["findings"]:
        print("No shared-contact or photo-key conflicts in this file.")
    for finding in report["findings"]:
        print(f"- {finding}")
    print("No rows were changed. No text messages were sent.")


if __name__ == "__main__":
    main()
