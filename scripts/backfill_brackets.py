"""Recover knockout matches for finished WTT events from the event's draw (bracket).

Why this exists: a few weeks after an event ends, WTT drops the match cards from
GetOfficialResult (the feed fetch_matches.py reads), so an event missed while the pipeline
was down can no longer be collected there. The Draws tab on worldtabletennis.com still shows
those matches; it reads GetBrackets, one request per sub-event. This script reads the same
feed and writes the matches in the same shape fetch_matches.py does, with the same match_id,
so a later run of either script updates rows instead of duplicating them.

Limits: brackets hold the knockout rounds and qualification rounds only. Group-stage
matches (Feeder and youth events) are not in them, so those stay missing.

Usage:
  python scripts/backfill_brackets.py --event-id 3376 [--event-id 3250 ...] [--dry-run]
"""
import argparse
import re
import sys
import time
from datetime import datetime, timezone

import requests

from fetch_matches import (SUPABASE_URL, SUPABASE_KEY, RESULTS_URL, COMMON_HEADERS,
                           WTT_2026_EVENT_IDS, ensure_players_in_db)
from supabase import create_client

BRACKETS_URL = ("https://wtt-website-api-vm-frontdoor-hhaec5epbhdyfugz.a01.azurefd.net"
                "/liveeventsapi/api/cms/GetBrackets/{eid}/{sub}")
HEADERS = {**COMMON_HEADERS,
           "Origin": "https://www.worldtabletennis.com",
           "Referer": "https://www.worldtabletennis.com/"}
DOC_LEN = 42            # documentCode length used in match_id, e.g. "TTEMSINGLES-----------FNL-000100----------"
SUB_LEN = 22            # sub-event part: discipline + gender + age band, e.g. "TTEMSINGLES--------U19"

ROUND_NAMES = {
    "FNL-": "Final", "SFNL": "Semifinal", "QFNL": "Quarterfinal", "8FNL": "Round of 16",
    "R32-": "Round of 32", "R64-": "Round of 64", "R128": "Round of 128",
    "QER-": "Qualification Elimination Round", "PREL": "Preliminary",
}


def round_name(code4: str) -> str:
    if code4 in ROUND_NAMES:
        return ROUND_NAMES[code4]
    m = re.fullmatch(r"RND(\d)", code4)
    if m:
        return f"Qualifying Round {m.group(1)}"
    return code4.strip("-")


def sub_events(eid: int) -> list[str]:
    """Sub-event codes for an event, read from the result list (which still lists every match)."""
    r = requests.get(RESULTS_URL, params={"EventId": eid, "take": 2000},
                     headers=COMMON_HEADERS, timeout=30)
    r.raise_for_status()
    subs = {c["documentCode"][:SUB_LEN] for c in (r.json() or [])
            if isinstance(c, dict) and c.get("documentCode") and "TEAM" not in c["documentCode"]}
    return sorted(subs)


def games_from_result(result: str) -> str | None:
    """'3-2 (6:11,8:11,11:9,11:3,11:8)' -> '6-11,8-11,11-9,11-3,11-8' (player 1 first)."""
    m = re.search(r"\(([^)]*)\)", result or "")
    if not m:
        return None
    games = [g.strip().replace(":", "-") for g in m.group(1).split(",") if ":" in g]
    games = [g for g in games if g not in ("0-0",)]
    return ",".join(games) or None


def parse_item(item: dict, eid: int, category: str) -> tuple[str, dict] | None:
    places = sorted(item.get("CompetitorPlace") or [], key=lambda p: p.get("Pos") or 9)
    if len(places) < 2 or not all(p.get("Competitor") for p in places[:2]):
        return None                                  # bye or not yet drawn
    p1, p2 = places[0], places[1]
    r1, r2 = str(p1.get("Result") or ""), str(p2.get("Result") or "")
    if not (r1.isdigit() and r2.isdigit()):
        score = f"{r1 or 0}-{r2 or 0} WO" if (p1.get("Wlt") or p2.get("Wlt")) else None
    else:
        score = f"{r1}-{r2}"
    if not score:
        return None
    result = {"W": "W", "L": "L"}.get(p1.get("Wlt") or "")
    unit = (item.get("Unit") or item.get("Code") or "")
    doc = unit.ljust(DOC_LEN, "-")
    match_no = int(doc[26:32]) // 100 if doc[26:32].isdigit() else 1
    rnd = round_name(doc[SUB_LEN:SUB_LEN + 4])
    age = next((a for a in ("U19", "U17", "U15", "U13", "U11") if a in category), None)
    base = {
        "match_id":       f"{eid}_{doc}",
        "event_id":       eid,
        "event_category": category,
        "round_phase":    f"{category} - {rnd} - Match {match_no}",
        "age_group":      age,
        "match_score":    score,
        "game_scores":    games_from_result(item.get("Result")),
        "result":         result,
        "event_date":     item.get("Date"),
        "last_updated":   datetime.now(timezone.utc).isoformat(),
    }

    def athletes(place):
        comp = place["Competitor"]
        ath = ((comp.get("Composition") or {}).get("Athlete")) or []
        return comp, [int(a["Code"]) for a in ath if str(a.get("Code", "")).isdigit()]

    c1, a1 = athletes(p1)
    c2, a2 = athletes(p2)
    if len(a1) == 1 and len(a2) == 1:
        games = (base["game_scores"] or "").split(",") if base["game_scores"] else []
        base.update(comp1_id=a1[0], comp2_id=a2[0],
                    comp1_scores=",".join(g.split("-")[0] for g in games) or None,
                    comp2_scores=",".join(g.split("-")[1] for g in games) or None)
        return "singles", base
    if len(a1) == 2 and len(a2) == 2:
        base.update(comp1_id=str(c1.get("Code")), comp1_p1_id=a1[0], comp1_p2_id=a1[1],
                    comp2_id=str(c2.get("Code")), comp2_p1_id=a2[0], comp2_p2_id=a2[1])
        return "doubles", base
    return None


def fetch_event(eid: int) -> tuple[list[dict], list[dict]]:
    singles, doubles = [], []
    for sub in sub_events(eid):
        url = BRACKETS_URL.format(eid=eid, sub=sub.ljust(DOC_LEN, "-"))
        r = requests.get(url, headers=HEADERS, timeout=30)
        if r.status_code != 200 or not r.content:
            print(f"    {sub}: HTTP {r.status_code}, nothing")
            continue
        comp = (r.json() or {}).get("Competition") or {}
        category = (((comp.get("ExtendedInfos") or {}).get("SportDescription") or {})
                    .get("EventName")) or sub
        n0 = len(singles) + len(doubles)
        for bracket in comp.get("Bracket") or []:
            for level in bracket.get("BracketItems") or []:
                for item in level.get("BracketItem") or []:
                    parsed = parse_item(item, eid, category)
                    if parsed:
                        (singles if parsed[0] == "singles" else doubles).append(parsed[1])
        print(f"    {category}: {len(singles) + len(doubles) - n0} matches")
        time.sleep(0.5)
    return singles, doubles


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--event-id", type=int, action="append", required=True)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    sb = None if args.dry_run else create_client(SUPABASE_URL, SUPABASE_KEY)
    total = 0
    for eid in args.event_id:
        name = WTT_2026_EVENT_IDS.get(eid, (str(eid),))[0]
        print(f"\n{name} ({eid})")
        singles, doubles = fetch_event(eid)
        print(f"  parsed {len(singles)} singles, {len(doubles)} doubles")
        total += len(singles) + len(doubles)
        if args.dry_run:
            for row in (singles + doubles)[:2]:
                print("  sample", row)
            continue
        for table, rows in (("wtt_matches_singles", singles), ("wtt_matches_doubles", doubles)):
            for i in range(0, len(rows), 500):
                sb.table(table).upsert(rows[i:i + 500], on_conflict="match_id").execute()
        ensure_players_in_db(sb, singles + [
            {"comp1_id": d["comp1_p1_id"], "comp2_id": d["comp1_p2_id"]} for d in doubles] + [
            {"comp1_id": d["comp2_p1_id"], "comp2_id": d["comp2_p2_id"]} for d in doubles])
    print(f"\nTotal: {total} matches {'parsed (dry run)' if args.dry_run else 'written'}")


if __name__ == "__main__":
    sys.exit(main())
