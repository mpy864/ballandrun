#!/usr/bin/env python3
"""
check_data_quality.py — asserts properties of the DATA, not of the job.

Job-level monitoring was never going to catch what happened in July 2026: the youth
ingest ran every morning, printed "DB already current — nothing to fetch", exited 0 and
went green, while the newest youth ranking quietly aged to 26 days. `heartbeat.py` said
"all healthy" the whole time, because it only watches the six Telegram feeds.

The sentence that was needed is "the newest youth ranking is 26 days old". So every
check here is a statement about rows in the database, and a failure exits non-zero so
the workflow goes red.

Each check exists because it would have caught a real defect:

  freshness           the 26-day youth outage, on day 8
  band density        age bands read as exclusive, losing everyone competing up
  doubles independence  the API returns RankingPosition == CurrentRank for pairs
  coverage            U11 missing from the collected bands, since January 2024
  enumeration drift   unknown bands / sub-events appearing without anyone noticing

Usage:
    python scripts/check_data_quality.py
    python scripts/check_data_quality.py --dry-run    # print only, always exit 0
"""

import argparse
import os
import sys
from datetime import date, datetime, timezone

import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from tg_common import get_db, record_health                      # noqa: E402
# Imported, never re-declared: a second copy of these lists is exactly how U11 came to
# be missing from one of them for nineteen months.
from fetch_youth_rankings import (BANDS, SINGLE_EVENTS, DOUBLES_EVENTS,   # noqa: E402
                                  latest_available_week, HEADERS as WTT_HEADERS)
# Same rule for the event lists: the check asks about the events the ingests actually
# fetch, so it reads their dicts rather than keeping a third copy that can drift.
from fetch_matches import WTT_2026_EVENT_IDS                      # noqa: E402
from fetch_ittf_matches import ITTF_2026_EVENTS                   # noqa: E402

# Senior publish list. Served with Content-Encoding: br regardless of Accept-Encoding,
# so `brotli` must be installed wherever this runs.
SEN_CDN = "https://wtt-web-frontdoor-withoutcache-cqakg0andqf5hchn.a01.azurefd.net/ranking"

FEED = "data-quality"
PAGE = 1000

# (label, table, column, alert after N days). Generous, for the reason heartbeat.py
# already documents: GitHub's scheduled crons run late, and we only want real outages.
FRESHNESS = [
    ("senior singles",   "rankings_singles_normalized", "ranking_date",  10),
    ("senior doubles",   "rankings_doubles_teams",      "publish_date",  10),
    ("youth singles",    "youth_rankings_singles",      "publish_date",  10),
    ("youth doubles",    "youth_rankings_doubles",      "publish_date",  10),
    ("upcoming entries", "wtt_entries",                 "last_updated",   3),
]

COVERAGE_MIN_ROWS = 20     # ignore groups too small to mean anything
COVERAGE_MAX_NULL = 5.0    # percent

problems = []


def fail(check, msg):
    problems.append((check, msg))
    print(f"  FAIL [{check}] {msg}")


def ok(msg):
    print(f"  ok   {msg}")


# ── Reading ───────────────────────────────────────────────────────────────────

def newest(db, table, col):
    r = db.table(table).select(col).order(col, desc=True).limit(1).execute()
    return (r.data or [{}])[0].get(col)


def age_days(value):
    """Days since a date or timestamp string, or None if unparseable."""
    if not value:
        return None
    s = str(value)
    try:
        if len(s) <= 10:
            return (date.today() - date.fromisoformat(s)).days
        ts = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return (datetime.now(timezone.utc) - ts).total_seconds() / 86400
    except ValueError:
        return None


def group_stats(db, table, publish_date, band, sub):
    """count / nulls / min / max of age_cat_rank for one band+sub-event.

    Deliberately aggregates server-side rather than pulling the week's rows. Two earlier
    attempts failed here and both are worth remembering: paging with .range() and no
    ORDER BY silently overlaps and skips pages (it reported 245 rows for a group of
    285), and adding a total order over ~15k rows on unindexed columns exceeded the
    statement timeout. These are small indexed lookups instead.
    """
    def q():
        return (db.table(table).select("age_cat_rank", count="exact")
                .eq("publish_date", publish_date)
                .eq("age_category", band).eq("sub_event", sub))

    total = q().limit(1).execute().count or 0
    if total == 0:
        return None

    nulls = q().is_("age_cat_rank", "null").limit(1).execute().count or 0

    def edge(desc):
        r = (q().not_.is_("age_cat_rank", "null")
             .order("age_cat_rank", desc=desc).limit(1).execute())
        return (r.data or [{}])[0].get("age_cat_rank")

    return {"total": total, "nulls": nulls, "min": edge(False), "max": edge(True)}


def doubles_sample(db, table, publish_date, band, sub, n=500):
    """A slice of (age_cat_rank, current_rank) to test whether they are ever different."""
    r = (db.table(table).select("age_cat_rank,current_rank")
         .eq("publish_date", publish_date)
         .eq("age_category", band).eq("sub_event", sub)
         .not_.is_("age_cat_rank", "null").limit(n).execute())
    return r.data or []


# ── Checks ────────────────────────────────────────────────────────────────────

def check_upstream_gap(db):
    """Is WTT publishing weeks we have not collected?

    Freshness alone cannot answer this. It measures the age of the newest row we
    hold, so a dead feed stays green for the whole threshold window. That is exactly
    what happened on 2026-08-18: the youth sync had been failing for a week, the
    newest week we held was internally perfect, 8 days sat inside the 10-day limit,
    and the check said PASS while WTT had already published W34.

    Asking the source directly is the only way to see an absence.
    """
    print("\nupstream gap")

    # ── youth (both tables share one source) ──
    try:
        y, w = latest_available_week()
        if y is None:
            fail("upstream gap", "youth: WTT returned no published week at all")
        else:
            for table in ("youth_rankings_singles", "youth_rankings_doubles"):
                r = (db.table(table).select("ranking_year,ranking_week")
                     .order("ranking_year", desc=True).order("ranking_week", desc=True)
                     .limit(1).execute())
                if not r.data:
                    fail("upstream gap", f"{table}: empty")
                    continue
                have = (r.data[0]["ranking_year"], r.data[0]["ranking_week"])
                if have < (y, w):
                    fail("upstream gap", f"{table}: WTT has {y} W{w}, we have "
                                         f"{have[0]} W{have[1]} — the ingest is not landing")
                else:
                    ok(f"{table}: current with WTT ({y} W{w})")
    except Exception as e:
        fail("upstream gap", f"youth: could not reach WTT — {type(e).__name__}: {e}")

    # ── senior doubles (CDN publish list; served brotli-encoded) ──
    try:
        r = requests.get(f"{SEN_CDN}/PUBLISH_DATE.json",
                         params={"CategoryCode": "SEN", "q": 1},
                         headers=WTT_HEADERS, timeout=30)
        rows = r.json().get("Result", [])
        y, w = max((int(x["RankingYear"]), int(x["RankingWeek"])) for x in rows)
        d = (db.table("rankings_doubles_teams").select("ranking_year,ranking_week")
             .order("ranking_year", desc=True).order("ranking_week", desc=True)
             .limit(1).execute())
        have = (d.data[0]["ranking_year"], d.data[0]["ranking_week"]) if d.data else (0, 0)
        if have < (y, w):
            fail("upstream gap", f"rankings_doubles_teams: WTT has {y} W{w}, we have "
                                 f"{have[0]} W{have[1]}")
        else:
            ok(f"rankings_doubles_teams: current with WTT ({y} W{w})")
    except Exception as e:
        fail("upstream gap", f"senior doubles: could not reach WTT — {type(e).__name__}: {e}")


def check_entries(db):
    """Entries are the one feed that must SHRINK as well as grow.

    Players withdraw up to the first ball. The ingest was upsert-only until
    2026-08-20, so withdrawals were never removed and counts only ever rose — WTT
    Feeder Olomouc carried 25 phantom entries four days before it started, four of
    them Indian athletes who had pulled out.

    Two things can go wrong now, and neither shows up as a stale publish_date:
      * the refresh stops running, so entries drift from reality
      * an imminent event has no Indian entries at all, which is possible but is
        much more often a sign the fetch is failing for it
    """
    print("\nentries")
    try:
        rows = (db.table("india_upcoming_entries")
                .select("event_name,start_date,days_away,athletes,entries_refreshed_at")
                .order("start_date").limit(20).execute().data or [])
    except Exception as e:
        fail("entries", f"could not read india_upcoming_entries: {type(e).__name__}: {e}")
        return

    if not rows:
        fail("entries", "no Indian entries for any upcoming event — the fetch is not landing")
        return

    stale = [r for r in rows if (age_days(r.get("entries_refreshed_at")) or 99) > 2]
    if stale:
        worst = max(stale, key=lambda r: age_days(r["entries_refreshed_at"]) or 0)
        fail("entries", f"{len(stale)} upcoming event(s) not refreshed in over 2 days "
                        f"(worst: {worst['event_name']}, "
                        f"{age_days(worst['entries_refreshed_at']):.0f}d)")
    else:
        ok(f"{len(rows)} upcoming events, all refreshed within 2 days")

    imminent = [r for r in rows if (r.get("days_away") or 99) <= 7]
    empty = [r for r in imminent if not r.get("athletes")]
    if empty:
        fail("entries", f"event(s) within 7 days with zero Indian entries: "
                        f"{', '.join(r['event_name'] for r in empty)}")
    elif imminent:
        ok(f"{len(imminent)} event(s) within 7 days, all with Indian entries")


EVENT_GRACE_DAYS = 4      # results settle a day or two after the last ball

# Not "zero matches": London 2026 held 5 doubles rows for a 262-tie championship and
# would have passed a zero test. Across the 90 listed events that have finished, every
# properly ingested one has at least 60 matches and the only two below that are the
# broken ones — 0 and 5. Anywhere in that gap is a safe floor.
MIN_EVENT_MATCHES = 20


def listed_events():
    """Every event the two match ingests are told to fetch, as (id, name, end_date).

    fetch_matches.py stores (name, end_date); fetch_ittf_matches.py stores
    (name, start, end, base_url).
    """
    out = [(eid, v[0], v[1]) for eid, v in WTT_2026_EVENT_IDS.items()]
    out += [(eid, v[0], v[2]) for eid, v in ITTF_2026_EVENTS.items()]
    return out


WTT_RESULTS_URL = (
    "https://wtt-website-live-events-api-prod-cmfzgabgbzhphabb.eastasia-01"
    ".azurewebsites.net/api/cms/GetOfficialResult"
)


def source_has_results(eid):
    """Does WTT actually publish results for this event?

    True / False, or None when the question could not be asked (network, timeout) —
    which is not the same as "no", and must not be alerted on.
    """
    try:
        r = requests.get(WTT_RESULTS_URL,
                         params={"EventId": eid, "include_match_card": "true", "take": 1},
                         headers=WTT_HEADERS, timeout=20)
        if r.status_code != 200:
            return None
        data = r.json()
        if not data:
            return False
        # WTT keeps the result list for a finished event but drops the match cards
        # (scores, players) a few weeks after it ends. A list with no cards cannot be
        # collected any more, so it is a lost gap, not a broken ingest.
        if isinstance(data, list) and not any(isinstance(c, dict) and c.get("match_card")
                                              for c in data):
            return "purged"
        return True
    except Exception:
        return None


def check_finished_events(db):
    """An event that finished without producing the matches its source is publishing.

    Both ingests exit 0 whether or not they bring anything back, so an event can be
    fetched every day for a fortnight, 404 every time, and never be mentioned again.
    That is how ITTF World Team Championships London 2026 — India's biggest team event
    of the year — stayed off the dashboard for three months with nothing anywhere
    saying so.

    The check asks TWO questions, not one, and the second is what keeps it usable.
    An empty event is only a failure if the results exist to be collected. Its first
    version asked only the first question and failed every day on five events that WTT
    has never published and India never entered — an alarm that is always red is an
    alarm nobody reads, which is worse than no alarm at all.

    So: no matches AND the source has results → we are broken, say so loudly.
        No matches AND the source is empty too → cancelled or unpublished, stay quiet.
        Could not reach the source → say that, but do not call it a failure.
    """
    print("\nfinished events")
    today = date.today()
    due = [(eid, name, end) for eid, name, end in listed_events()
           if end and (today - date.fromisoformat(end)).days > EVENT_GRACE_DAYS]
    if not due:
        ok("no finished events to check yet")
        return

    empty = []
    for eid, name, end in due:
        n = 0
        try:
            for table in ("wtt_matches_singles", "wtt_matches_doubles"):
                n += (db.table(table).select("match_id", count="exact")
                      .eq("event_id", eid).limit(1).execute().count or 0)
        except Exception as e:
            fail("finished events", f"could not count matches for {eid}: {type(e).__name__}: {e}")
            continue
        if n < MIN_EVENT_MATCHES:
            empty.append((eid, name, end, n))

    if not empty:
        ok(f"{len(due)} finished events, all with matches")
        return

    # Only now, and only for the handful that came up short, ask the source. One request
    # per empty event keeps this cheap — asking for all 90 every day would not be.
    empty.sort(key=lambda r: r[2])
    quiet, unknown, purged = [], [], []
    for eid, name, end, n in empty:
        has = source_has_results(eid)
        if has == "purged":
            purged.append(name)
        elif has is True:
            fail("finished events",
                 f"{name} ({eid}) ended {end} with {n} match(es), but WTT is publishing "
                 f"results for it — the ingest is not collecting them")
        elif has is False:
            quiet.append(name)
        else:
            unknown.append(name)

    if quiet:
        ok(f"{len(quiet)} finished event(s) empty at the source too, so not our gap: "
           f"{', '.join(quiet[:4])}{'…' if len(quiet) > 4 else ''}")
    if unknown:
        ok(f"could not reach WTT for {len(unknown)} event(s): {', '.join(unknown[:4])}")
    if purged:
        ok(f"{len(purged)} finished event(s) missed while the pipeline was down; WTT no "
           f"longer serves their match cards, so they cannot be recovered: "
           f"{', '.join(purged[:4])}{'…' if len(purged) > 4 else ''}")


def check_freshness(db):
    print("\nfreshness")
    for label, table, col, limit in FRESHNESS:
        v = newest(db, table, col)
        if v is None:
            fail("freshness", f"{label}: table is empty")
            continue
        days = age_days(v)
        if days is None:
            fail("freshness", f"{label}: cannot read {col}={v!r}")
        elif days > limit:
            fail("freshness", f"{label}: newest is {days:.0f} days old ({v}), limit {limit}")
        else:
            ok(f"{label}: {days:.0f}d old ({v})")


def check_groups(db, table, publish_date, subs):
    """Coverage, band density and doubles independence, band by band."""
    seen = 0
    for band in BANDS:
        for sub in subs:
            s = group_stats(db, table, publish_date, band, sub)
            if s is None:            # combination simply has no competitors
                continue
            seen += 1
            total, nulls, lo, hi = s["total"], s["nulls"], s["min"], s["max"]
            ranked = total - nulls

            # coverage
            pct = 100.0 * nulls / total
            if total >= COVERAGE_MIN_ROWS and pct > COVERAGE_MAX_NULL:
                fail("coverage", f"{table} {band}/{sub}: age_cat_rank null on "
                                 f"{nulls}/{total} rows ({pct:.0f}%)")

            # band density — positions must be a clean 1..N over the ranked rows.
            # A gap makes max > n; a duplicate makes max < n. Either fails.
            if ranked and (lo != 1 or hi != ranked):
                fail("band density", f"{table} {band}/{sub}: {ranked} ranked rows but "
                                     f"positions run {lo}..{hi} (expected 1..{ranked})")

            # doubles independence — U19 is the widest band, so position == world rank
            # is correct there. Anywhere narrower, identity on every row means the band
            # position was never actually computed.
            if table.endswith("_doubles") and band != BANDS[-1] and ranked >= COVERAGE_MIN_ROWS:
                rows = doubles_sample(db, table, publish_date, band, sub)
                if rows and all(r["age_cat_rank"] == r["current_rank"] for r in rows):
                    fail("doubles independence",
                         f"{table} {band}/{sub}: age_cat_rank equals current_rank on all "
                         f"{len(rows)} sampled rows — band position is not being computed")

    print(f"  checked {seen} band/sub-event groups")


def check_drift(db, table, publish_date, subs):
    """Anything outside the lists the ingest actually collects."""
    for col, allowed in (("age_category", BANDS), ("sub_event", subs)):
        r = (db.table(table).select(col)
             .eq("publish_date", publish_date)
             .not_.in_(col, allowed).limit(5).execute())
        found = sorted({row[col] for row in (r.data or [])})
        if found:
            fail("enumeration drift",
                 f"{table}: unknown {col} {found} — not in {allowed}. The ingest does "
                 f"not collect these, so their rows carry no band position.")
        else:
            ok(f"{table}: {col} within {allowed}")


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true",
                    help="print findings, write nothing, always exit 0")
    # Daily monitoring only cares about the newest week. Verifying a backfill chunk
    # means asking about an older one, so allow the week to be named.
    ap.add_argument("--publish-date", metavar="YYYY-MM-DD",
                    help="check this published week instead of the newest")
    args = ap.parse_args()

    db = get_db()
    if db is None:
        sys.exit("Missing SUPABASE_URL / SUPABASE_SERVICE_KEY")

    if not args.publish_date:        # all three are meaningless for a named past week
        check_freshness(db)
        check_upstream_gap(db)
        check_entries(db)
        check_finished_events(db)

    for table, subs in (("youth_rankings_singles", SINGLE_EVENTS),
                        ("youth_rankings_doubles", DOUBLES_EVENTS)):
        pub = args.publish_date or newest(db, table, "publish_date")
        if not pub:
            continue
        print(f"\n{table} @ {pub}")
        check_drift(db, table, pub, subs)
        check_groups(db, table, pub, subs)

    print()
    if not problems:
        print("PASS — all checks clean.")
        if not args.dry_run:
            record_health(db, FEED, "ok", "all checks clean")
        return 0

    by_check = {}
    for check, msg in problems:
        by_check.setdefault(check, []).append(msg)
    summary = "; ".join(f"{k} x{len(v)}" for k, v in sorted(by_check.items()))
    print(f"FAIL — {len(problems)} problem(s): {summary}")

    if args.dry_run:
        print("(dry run — nothing written, exiting 0)")
        return 0

    # last_detail is what heartbeat.py puts in the Telegram alert, so lead with the
    # summary and let the first few specifics follow.
    detail = summary + " | " + " | ".join(m for _, m in problems[:4])
    record_health(db, FEED, "error", detail)
    return 1


if __name__ == "__main__":
    sys.exit(main())
