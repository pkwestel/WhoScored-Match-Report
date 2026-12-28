"""
history_db.py
==============
Persistence layer for building a season-long database out of individual
match reports (combined_streamlit_app.py, or the standalone WhoScored/FotMob
apps) - the "database of it all" piece, separate from the scraping itself.

Backend: SQLite locally (zero setup, good for testing) or Postgres once
you've got a hosted database (Supabase/Neon/etc.) - selected purely by the
DATABASE_URL you pass in:
    sqlite:///history.db                                   -> local SQLite
    postgresql://user:pass@host:port/dbname                -> hosted Postgres

No ORM (SQLAlchemy) is used deliberately - just the stdlib `sqlite3` module
plus `psycopg2` (only imported if you actually use a postgres:// URL, so
there's no hard dependency on it for local SQLite testing). Both backends
support the exact same SQL here (CREATE TABLE IF NOT EXISTS, INSERT ...
ON CONFLICT ... DO UPDATE), so there's one copy of every query, not two.

SCHEMA DESIGN
-------------
matches            - one row per match (match_id is FotMob's own numeric
                     matchId, since that's a stable global identifier both
                     the standalone FotMob app and the combined app already
                     have on hand). 'referee' is best-effort (see fotmob_
                     report.extract_referee()) - None for matches saved
                     before that field existed. Score/xG for the Fixtures
                     tab are NOT columns here - see fetch_fixtures(), which
                     pulls them from team_match_stats' 'fm_totals' instead.
team_match_stats   - one row per (match, team). Rather than hard-coding
                     every column name from every report variant (WhoScored's
                     Totals tab and FotMob's Totals tab don't share a column
                     schema, and combined_report.py keeps them separate on
                     purpose - see its own docstring), every stat that came
                     back from either source is stored as-is inside a single
                     JSON 'extra_json' column, namespaced by source
                     ({"ws_totals": {...}, "fm_totals": {...}}). This avoids
                     brittle guessing at exact column names now, and avoids a
                     schema migration every time FotMob adds/renames a stat
                     group (see compute_totals()'s own docstring - this
                     varies by competition/match already). A few of the most
                     commonly-needed fields (is_home) get a real column;
                     everything else lives in extra_json and gets flattened
                     back out by fetch_team_trends() below.
player_match_stats - same idea, one row per (match, team, player), with
                     per-player stats from whichever report tabs you publish
                     (Passing, Defensive Actions, Plus Minus, Touches, ...)
                     each nested under their own key in extra_json.
                     'ws_touches' (on BOTH team_match_stats and
                     player_match_stats - compute_touches()'s team_summary
                     and player_third tables respectively) carries
                     Progressive Carries/Carries into Final Third/Carries
                     into Box (team_match_stats only) and Passes Received/
                     Progressive Passes Received (player_match_stats only,
                     summed across players for a team total - see
                     fetch_season_touches_totals()) - added after the raw
                     `touches` table below already existed, so matches saved
                     before this key existed won't have it; those matches'
                     season Touches totals just show 0 for these specific
                     stats (re-save the match to backfill it), same pattern
                     as 'referee' being None for pre-existing matches.
shots              - the one genuinely well-known, stable shape across every
                     report (compute_shots()'s own column list), so this one
                     gets real columns instead of a JSON blob - it's the
                     table most worth querying/aggregating directly (season
                     shot maps, etc).
passes             - one row per pass (whoscored_report.compute_all_passes()),
                     with pitch coordinates - backs both single-match and
                     season-long Pass Map / Passes Received visuals.
touches            - one row per touch, any event type (compute_all_
                     touches()), with pitch coordinates - backs single-match
                     and season-long touch heat maps. Only matches saved
                     after this table existed will have rows here.

Everything here is UPSERT (INSERT ... ON CONFLICT DO UPDATE), keyed on a
natural key per table, so re-publishing the same match twice (e.g. you
re-ran a report) overwrites rather than duplicates.
"""

import json
import math
import re
import sqlite3
from collections import Counter
from datetime import datetime, timezone

import pandas as pd

# ============================================================
# Connection handling
# ============================================================
class DB:
    """
    Thin wrapper so the rest of this module can write ONE version of every
    query using '?' placeholders (sqlite3's style) - translated to '%s' for
    psycopg2 automatically. Not a query builder/ORM, just enough to avoid
    two copies of every SQL statement.

    Auto-reconnects on a dead Postgres connection (see execute() below) -
    dashboard_app.py caches one DB instance for the life of the whole
    Streamlit server process (@st.cache_resource), but Neon's free tier
    scales its compute down to zero after 5 minutes idle and closes the
    underlying connection when it does. Without reconnect logic, the very
    next query after any idle gap fails with psycopg2.OperationalError
    ("server closed the connection unexpectedly" or similar) - which looks
    like a real bug but is really just a stale connection to a database
    that went to sleep.
    """

    def __init__(self, database_url: str):
        self.database_url = database_url
        self.backend = "postgres" if database_url.startswith(("postgres://", "postgresql://")) else "sqlite"
        self._connect()

    def _connect(self):
        if self.backend == "postgres":
            import psycopg2  # only required if you actually use a postgres:// URL
            self._conn = psycopg2.connect(self.database_url)
        else:
            path = (self.database_url.replace("sqlite:///", "", 1)
                    if self.database_url.startswith("sqlite:///") else self.database_url)
            self._conn = sqlite3.connect(path)
            self._conn.execute("PRAGMA foreign_keys = ON")

    def execute(self, sql: str, params: tuple = ()):
        sql = sql.replace("?", "%s") if self.backend == "postgres" else sql
        try:
            cur = self._conn.cursor()
            cur.execute(sql, params)
            return cur
        except Exception as e:
            # Only Postgres connections go stale this way (Neon's scale-to-
            # zero) - a SQLite error means something else is actually wrong
            # (e.g. a genuine syntax error), so it's re-raised untouched.
            if self.backend != "postgres":
                raise
            import psycopg2
            if not isinstance(e, (psycopg2.OperationalError, psycopg2.InterfaceError)):
                raise
            self._connect()
            cur = self._conn.cursor()
            cur.execute(sql, params)
            return cur

    def commit(self):
        self._conn.commit()

    def rollback(self):
        self._conn.rollback()

    def close(self):
        self._conn.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.commit()
        else:
            self.rollback()
        self.close()


def get_db(database_url: str) -> DB:
    return DB(database_url)


# ============================================================
# Schema
# ============================================================
def init_schema(db: DB):
    """Create every table if it doesn't already exist. Safe to call every run."""
    db.execute("""
        CREATE TABLE IF NOT EXISTS matches (
            match_id      TEXT PRIMARY KEY,
            competition   TEXT,
            match_date    TEXT,
            home_team     TEXT,
            away_team     TEXT,
            ws_events     INTEGER,
            fm_shots      INTEGER,
            referee       TEXT,
            matchweek     TEXT,
            ws_url        TEXT,
            fm_url        TEXT,
            scraped_at    TEXT
        )
    """)
    # Migration for databases that already had a 'matches' table BEFORE the
    # referee/matchweek columns were added above - CREATE TABLE IF NOT
    # EXISTS only applies to brand new tables, so an existing one needs its
    # own ALTER TABLE. Wrapped in try/except because there's no portable
    # "ADD COLUMN IF NOT EXISTS" across SQLite and Postgres both - re-running
    # this against a database that already has the column just raises
    # "duplicate column"/"already exists", which is fine to ignore.
    try:
        db.execute("ALTER TABLE matches ADD COLUMN referee TEXT")
        db.commit()
    except Exception:
        db.rollback()
    try:
        db.execute("ALTER TABLE matches ADD COLUMN matchweek TEXT")
        db.commit()
    except Exception:
        db.rollback()
    try:
        db.execute("ALTER TABLE matches ADD COLUMN ws_url TEXT")
        db.commit()
    except Exception:
        db.rollback()
    try:
        db.execute("ALTER TABLE matches ADD COLUMN fm_url TEXT")
        db.commit()
    except Exception:
        db.rollback()
    try:
        db.execute("ALTER TABLE carries ADD COLUMN ends_with_shot INTEGER")
        db.commit()
    except Exception:
        db.rollback()
    db.execute("""
        CREATE TABLE IF NOT EXISTS team_match_stats (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            match_id      TEXT NOT NULL REFERENCES matches(match_id),
            team          TEXT NOT NULL,
            is_home       INTEGER,
            extra_json    TEXT,
            UNIQUE(match_id, team)
        )
    """ if db.backend == "sqlite" else """
        CREATE TABLE IF NOT EXISTS team_match_stats (
            id            SERIAL PRIMARY KEY,
            match_id      TEXT NOT NULL REFERENCES matches(match_id),
            team          TEXT NOT NULL,
            is_home       INTEGER,
            extra_json    TEXT,
            UNIQUE(match_id, team)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS player_match_stats (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            match_id      TEXT NOT NULL REFERENCES matches(match_id),
            team          TEXT NOT NULL,
            player        TEXT NOT NULL,
            extra_json    TEXT,
            UNIQUE(match_id, team, player)
        )
    """ if db.backend == "sqlite" else """
        CREATE TABLE IF NOT EXISTS player_match_stats (
            id            SERIAL PRIMARY KEY,
            match_id      TEXT NOT NULL REFERENCES matches(match_id),
            team          TEXT NOT NULL,
            player        TEXT NOT NULL,
            extra_json    TEXT,
            UNIQUE(match_id, team, player)
        )
    """)
    # NOTE on the UNIQUE key: it deliberately does NOT include x/y. Those are
    # NULL for combined_shots (compute_combined_shots() carries no pitch
    # coordinates - see combined_report.py), and NULL never equals NULL in
    # SQL, so a UNIQUE constraint involving a nullable column would silently
    # stop deduplicating for exactly the rows that need it most. 'outcome' is
    # always populated in every shot shape this gets fed, so it's used as
    # the tiebreaker instead (same player + same minute + same outcome twice
    # in one match is an extremely rare rebound edge case, and an acceptable
    # one to risk here).
    db.execute("""
        CREATE TABLE IF NOT EXISTS shots (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            match_id      TEXT NOT NULL REFERENCES matches(match_id),
            team          TEXT,
            player        TEXT,
            minute        REAL,
            added_time    REAL,
            situation     TEXT,
            body_part     TEXT,
            outcome       TEXT,
            on_target     INTEGER,
            xg            REAL,
            xgot          REAL,
            x             REAL,
            y             REAL,
            extra_json    TEXT,
            UNIQUE(match_id, team, player, minute, added_time, outcome)
        )
    """ if db.backend == "sqlite" else """
        CREATE TABLE IF NOT EXISTS shots (
            id            SERIAL PRIMARY KEY,
            match_id      TEXT NOT NULL REFERENCES matches(match_id),
            team          TEXT,
            player        TEXT,
            minute        REAL,
            added_time    REAL,
            situation     TEXT,
            body_part     TEXT,
            outcome       TEXT,
            on_target     INTEGER,
            xg            REAL,
            xgot          REAL,
            x             REAL,
            y             REAL,
            extra_json    TEXT,
            UNIQUE(match_id, team, player, minute, added_time, outcome)
        )
    """)
    # Every pass in the match (WhoScored's compute_all_passes()) - one row per
    # pass, both ends of it, so a single table backs both the Pass Map
    # (group by passer) and Passes Received (group by receiver) visuals on
    # dashboard_app.py without duplicating storage or re-deriving anything.
    # UNIQUE key deliberately doesn't include 'receiver' (it's NULL for
    # incomplete passes, and NULL never equals NULL - see the shots table
    # note above) - (match_id, team, passer, minute, second, x, y) already
    # pins down a specific event uniquely, since WhoScored's own timestamps
    # are only whole-second resolution but origin coordinates disambiguate
    # any same-second passes by the same player.
    db.execute("""
        CREATE TABLE IF NOT EXISTS passes (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            match_id        TEXT NOT NULL REFERENCES matches(match_id),
            team            TEXT,
            passer          TEXT,
            receiver        TEXT,
            minute          REAL,
            second          REAL,
            x               REAL,
            y               REAL,
            end_x           REAL,
            end_y           REAL,
            completed       INTEGER,
            is_progressive  INTEGER,
            is_key_pass     INTEGER,
            category        TEXT,
            UNIQUE(match_id, team, passer, minute, second, x, y)
        )
    """ if db.backend == "sqlite" else """
        CREATE TABLE IF NOT EXISTS passes (
            id              SERIAL PRIMARY KEY,
            match_id        TEXT NOT NULL REFERENCES matches(match_id),
            team            TEXT,
            passer          TEXT,
            receiver        TEXT,
            minute          REAL,
            second          REAL,
            x               REAL,
            y               REAL,
            end_x           REAL,
            end_y           REAL,
            completed       INTEGER,
            is_progressive  INTEGER,
            is_key_pass     INTEGER,
            category        TEXT,
            UNIQUE(match_id, team, passer, minute, second, x, y)
        )
    """)
    # Every touch in the match (WhoScored's compute_all_touches()) - one row
    # per touch, any event type, with pitch location. Backs a touch heat map
    # (single-match or season-long, once enough matches are published) the
    # same way the passes table backs the Pass Map - a per-third COUNT
    # (what player_match_stats' extra_json already stores) can't reconstruct
    # WHERE on the pitch those touches happened, only raw points can. Only
    # matches saved AFTER this table was added will have rows here - there's
    # no way to backfill touch locations for older matches without
    # re-scraping them (WhoScored match pages don't stay up forever, so
    # that's not always possible either).
    db.execute("""
        CREATE TABLE IF NOT EXISTS touches (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            match_id      TEXT NOT NULL REFERENCES matches(match_id),
            team          TEXT,
            player        TEXT,
            minute        REAL,
            second        REAL,
            x             REAL,
            y             REAL,
            UNIQUE(match_id, team, player, minute, second, x, y)
        )
    """ if db.backend == "sqlite" else """
        CREATE TABLE IF NOT EXISTS touches (
            id            SERIAL PRIMARY KEY,
            match_id      TEXT NOT NULL REFERENCES matches(match_id),
            team          TEXT,
            player        TEXT,
            minute        REAL,
            second        REAL,
            x             REAL,
            y             REAL,
            UNIQUE(match_id, team, player, minute, second, x, y)
        )
    """)
    # Individual carries (inferred from event gaps) - one row per carry,
    # with full pitch coordinates and category. Backs the Carries Map
    # the same way the passes table backs the Pass Map.
    db.execute("""
        CREATE TABLE IF NOT EXISTS carries (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            match_id        TEXT NOT NULL REFERENCES matches(match_id),
            team            TEXT,
            player          TEXT,
            cumulative_mins REAL,
            x               REAL,
            y               REAL,
            end_x           REAL,
            end_y           REAL,
            is_progressive  INTEGER,
            into_final_third INTEGER,
            into_box        INTEGER,
            ends_with_shot  INTEGER,
            xt_carry        REAL,
            category        TEXT,
            UNIQUE(match_id, team, player, cumulative_mins, x, y)
        )
    """ if db.backend == "sqlite" else """
        CREATE TABLE IF NOT EXISTS carries (
            id              SERIAL PRIMARY KEY,
            match_id        TEXT NOT NULL REFERENCES matches(match_id),
            team            TEXT,
            player          TEXT,
            cumulative_mins REAL,
            x               REAL,
            y               REAL,
            end_x           REAL,
            end_y           REAL,
            is_progressive  INTEGER,
            into_final_third INTEGER,
            into_box        INTEGER,
            ends_with_shot  INTEGER,
            xt_carry        REAL,
            category        TEXT,
            UNIQUE(match_id, team, player, cumulative_mins, x, y)
        )
    """)
    db.commit()


# ============================================================
# Publish (upsert) helpers
# ============================================================
def upsert_match(db: DB, match_id, home_team, away_team, competition=None, match_date=None,
                  ws_events=None, fm_shots=None, referee=None, matchweek=None,
                  ws_url=None, fm_url=None):
    db.execute("""
        INSERT INTO matches (match_id, competition, match_date, home_team, away_team,
                              ws_events, fm_shots, referee, matchweek, ws_url, fm_url, scraped_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(match_id) DO UPDATE SET
            competition = excluded.competition,
            match_date  = excluded.match_date,
            home_team   = excluded.home_team,
            away_team   = excluded.away_team,
            ws_events   = excluded.ws_events,
            fm_shots    = excluded.fm_shots,
            referee     = excluded.referee,
            matchweek   = excluded.matchweek,
            ws_url      = excluded.ws_url,
            fm_url      = excluded.fm_url,
            scraped_at  = excluded.scraped_at
    """, (str(match_id), competition, match_date, home_team, away_team,
          ws_events, fm_shots, referee,
          str(matchweek) if matchweek is not None else None,
          ws_url, fm_url,
          datetime.now(timezone.utc).isoformat()))


def upsert_team_stats(db: DB, match_id, team, extra: dict, is_home=None):
    """extra is a plain dict, e.g. {'ws_totals': {...}, 'fm_totals': {...}} - JSON-encoded as-is."""
    db.execute("""
        INSERT INTO team_match_stats (match_id, team, is_home, extra_json)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(match_id, team) DO UPDATE SET
            is_home    = excluded.is_home,
            extra_json = excluded.extra_json
    """, (str(match_id), team, int(bool(is_home)) if is_home is not None else None,
          json.dumps(extra, default=str)))


def upsert_player_stats(db: DB, match_id, team, player, extra: dict):
    db.execute("""
        INSERT INTO player_match_stats (match_id, team, player, extra_json)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(match_id, team, player) DO UPDATE SET
            extra_json = excluded.extra_json
    """, (str(match_id), team, player, json.dumps(extra, default=str)))


_SHOTS_KNOWN_COLS = {"Team", "Player", "Minute", "Added Time", "Situation", "Body Part",
                     "Outcome", "On Target", "xG", "xGOT", "PSxG", "X", "Y"}


def upsert_shots(db: DB, match_id, shots_df: pd.DataFrame):
    """
    Accepts either shot shape this project produces: compute_shots()'s own
    (Team, Player, Minute, Added Time, Situation, Body Part, Outcome,
    On Target, xG, xGOT, X, Y) or combined_report.compute_combined_shots()'s
    (no On Target/X/Y, 'PSxG' instead of 'xGOT', plus Distance (yd) and
    SCA1/2_Player/Action) - whichever of xGOT/PSxG is present is stored in
    the xgot column, and anything else not explicitly mapped (Distance (yd),
    the SCA columns) is kept in extra_json rather than dropped.
    """
    if shots_df is None or shots_df.empty:
        return
    extra_cols = [c for c in shots_df.columns if c not in _SHOTS_KNOWN_COLS]
    for _, r in shots_df.iterrows():
        post_shot_xg = r.get("xGOT")
        if post_shot_xg is None or (isinstance(post_shot_xg, float) and pd.isna(post_shot_xg)):
            post_shot_xg = r.get("PSxG")
        extra = {c: r.get(c) for c in extra_cols} if extra_cols else {}
        db.execute("""
            INSERT INTO shots (match_id, team, player, minute, added_time, situation,
                                body_part, outcome, on_target, xg, xgot, x, y, extra_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(match_id, team, player, minute, added_time, outcome) DO UPDATE SET
                situation  = excluded.situation,
                body_part  = excluded.body_part,
                on_target  = excluded.on_target,
                xg         = excluded.xg,
                xgot       = excluded.xgot,
                x          = excluded.x,
                y          = excluded.y,
                extra_json = excluded.extra_json
        """, (
            str(match_id), r.get("Team"), r.get("Player"),
            _num(r.get("Minute")), _num(r.get("Added Time")), _text(r.get("Situation")),
            _text(r.get("Body Part")), _text(r.get("Outcome")),
            int(bool(r.get("On Target"))) if pd.notna(r.get("On Target")) else None,
            _num(r.get("xG")), _num(post_shot_xg), _num(r.get("X")), _num(r.get("Y")),
            json.dumps(extra, default=str) if extra else None,
        ))


def upsert_passes(db: DB, match_id, passes_df: pd.DataFrame):
    """
    Bulk-loads whoscored_report.compute_all_passes()'s output (one row per
    pass, both passer and receiver already resolved). See that function's
    docstring for why passes are computed once for the whole match rather
    than per-player before being published here.
    """
    if passes_df is None or passes_df.empty:
        return
    for _, r in passes_df.iterrows():
        receiver = _text(r.get("receiver"))
        db.execute("""
            INSERT INTO passes (match_id, team, passer, receiver, minute, second,
                                 x, y, end_x, end_y, completed, is_progressive,
                                 is_key_pass, category)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(match_id, team, passer, minute, second, x, y) DO UPDATE SET
                receiver       = excluded.receiver,
                end_x          = excluded.end_x,
                end_y          = excluded.end_y,
                completed      = excluded.completed,
                is_progressive = excluded.is_progressive,
                is_key_pass    = excluded.is_key_pass,
                category       = excluded.category
        """, (
            str(match_id), r.get("team"), r.get("passer"), receiver,
            _num(r.get("minute")), _num(r.get("second")), _num(r.get("x")), _num(r.get("y")),
            _num(r.get("endX")), _num(r.get("endY")),
            int(bool(r.get("completed"))), int(bool(r.get("is_progressive"))),
            int(bool(r.get("is_key_pass"))), _text(r.get("category")),
        ))


def upsert_touches(db: DB, match_id, touches_df: pd.DataFrame):
    """
    Bulk-loads whoscored_report.compute_all_touches()'s output (one row per
    touch, any event type, with pitch location) - see that function's
    docstring for why this exists as its own raw table rather than only the
    per-third counts already stored in player_match_stats.extra_json.
    """
    if touches_df is None or touches_df.empty:
        return
    for _, r in touches_df.iterrows():
        db.execute("""
            INSERT INTO touches (match_id, team, player, minute, second, x, y)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(match_id, team, player, minute, second, x, y) DO NOTHING
        """, (
            str(match_id), _text(r.get("team")), _text(r.get("player")),
            _num(r.get("minute")), _num(r.get("second")), _num(r.get("x")), _num(r.get("y")),
        ))


def upsert_carries(db: DB, match_id, carries_df: pd.DataFrame):
    """
    Bulk-loads whoscored_report.compute_all_carries()'s output (one row per
    inferred carry, with coordinates and category) - backs the Carries Map
    the same way upsert_passes() backs the Pass Map.
    """
    if carries_df is None or carries_df.empty:
        return
    for _, r in carries_df.iterrows():
        db.execute("""
            INSERT INTO carries (match_id, team, player, cumulative_mins,
                                  x, y, end_x, end_y, is_progressive,
                                  into_final_third, into_box, ends_with_shot,
                                  xt_carry, category)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(match_id, team, player, cumulative_mins, x, y) DO UPDATE SET
                end_x            = excluded.end_x,
                end_y            = excluded.end_y,
                is_progressive   = excluded.is_progressive,
                into_final_third = excluded.into_final_third,
                into_box         = excluded.into_box,
                ends_with_shot   = excluded.ends_with_shot,
                xt_carry         = excluded.xt_carry,
                category         = excluded.category
        """, (
            str(match_id), _text(r.get("team")), _text(r.get("player")),
            _num(r.get("cumulative_mins")),
            _num(r.get("x")), _num(r.get("y")),
            _num(r.get("endX")), _num(r.get("endY")),
            int(bool(r.get("is_progressive"))), int(bool(r.get("into_final_third"))),
            int(bool(r.get("into_box"))), int(bool(r.get("ends_with_shot"))),
            _num(r.get("xt_carry")),
            _text(r.get("category")),
        ))


def _num(v):
    """NaN/None -> None (so it round-trips through the DB as NULL, not the string 'nan')."""
    return None if v is None or (isinstance(v, float) and pd.isna(v)) else float(v)


def _text(v):
    """
    Same idea as _num() but for TEXT columns (situation, receiver, category,
    etc). A pandas/numpy NaN (e.g. from _pass_receiver_map()'s shift(-1)
    heuristic finding no valid receiver, or a merge with no match) is a
    float, not a string or None - passed straight into a TEXT column param,
    some drivers (psycopg2/Postgres in particular) coerce it into the
    literal text 'NaN' on insert rather than a real NULL. That string then
    round-trips forever as its own bogus value (a fake player/situation
    showing up in a dropdown). Catch it here before it ever reaches SQL.
    """
    if v is None:
        return None
    if isinstance(v, float) and pd.isna(v):
        return None
    return v


def _find_stale_duplicate_match_ids(db: DB, match_id, home_team, away_team, match_date) -> list:
    """
    Looks for OTHER match rows for the same real-world fixture (same
    home_team + away_team + calendar date) but a DIFFERENT match_id than
    the one this save is about to use - the signature of a match that got
    saved once, then re-scraped/re-saved later under a match_id that came
    out differently the second time around.

    This matters because match_id in this project is parsed straight out
    of the source URL (fotmob_report.extract_match_id() pulls the numeric
    id after '#' in the FotMob URL) rather than read from anything on the
    scraped page itself - it is NOT guaranteed to come out the same twice
    for "the same" real match if the pasted URL differs even slightly
    between saves (missing the '#1234567' fragment, a shortened or
    redirected link, etc. all parse to a different id). publish_report()'s
    own delete-then-insert step (below) only clears rows for the match_id
    THIS save actually computed, so a match_id drift like that leaves the
    PREVIOUS save's row sitting there as an untouched orphan under its own,
    different match_id - invisible on the Fixtures tab (which just happens
    to look like a duplicate row of the same fixture) but still fully
    summed into every season-wide Team Stats table right alongside the new
    row, silently doubling every number for that match's players and teams
    (confirmed happening in production - a re-saved match's Team Stats
    numbers came out exactly 2x).

    Matched on calendar date only (the first 10 characters of match_date,
    'YYYY-MM-DD') rather than exact match_date string equality, since the
    same real match can legitimately be saved once with a precise kickoff
    date+time and once with just a fallback date-only value (see
    save_report_to_db()'s own docstring on kickoff vs. the date picker) -
    exact-string matching would miss that as a duplicate. A match_date of
    None never matches anything here - too big a false-positive risk to
    treat every date-less match as a duplicate of every other.

    Returns a list of the OTHER match_id(s) found (usually zero or one,
    but not assumed to be at most one) - publish_report() fully deletes
    every one of them, across every child table AND the matches row
    itself, before proceeding with this save.
    """
    if not match_date:
        return []
    date_part = str(match_date)[:10]
    cur = db.execute("""
        SELECT match_id FROM matches
        WHERE home_team = ? AND away_team = ? AND match_id != ?
          AND substr(match_date, 1, 10) = ?
    """, (home_team, away_team, str(match_id), date_part))
    return [r[0] for r in cur.fetchall()]


def _existing_has_fotmob(db: DB, match_id) -> bool:
    """True if any saved team row for match_id has a non-empty fm_totals namespace."""
    try:
        cur = db.execute("SELECT extra_json FROM team_match_stats WHERE match_id = ?", (str(match_id),))
        rows = cur.fetchall()
    except Exception:
        return False
    for (raw,) in rows:
        try:
            extra = json.loads(raw) if isinstance(raw, str) else (raw or {})
        except (TypeError, ValueError):
            continue
        if isinstance(extra, dict) and extra.get('fm_totals'):
            return True
    return False


def publish_report(db: DB, match_id, home_team, away_team, team_stats: dict, player_stats: dict,
                    shots_df: pd.DataFrame = None, passes_df: pd.DataFrame = None,
                    touches_df: pd.DataFrame = None, carries_df: pd.DataFrame = None,
                    competition=None, match_date=None, ws_events=None, fm_shots=None, referee=None,
                    matchweek=None, ws_url=None, fm_url=None):
    """
    One-call orchestrator for a full match publish, wrapped in a single
    transaction (all-or-nothing - if any part fails, nothing is written).

    team_stats:   {team_name: {'ws_totals': {...}, 'fm_totals': {...}}, ...}
    player_stats: {(team_name, player_name): {'ws_passing': {...}, ...}, ...}
    shots_df:     combined/whoscored/fotmob shots dataframe, or None to skip.
    passes_df:    whoscored_report.compute_all_passes() output, or None to skip
                  (e.g. publishing a FotMob-only report with no event data).
    touches_df:   whoscored_report.compute_all_touches() output, or None to
                  skip (same reasoning as passes_df).
    carries_df:   whoscored_report.compute_all_carries() output, or None to
                  skip (same reasoning as passes_df).
    referee:      fotmob_report.extract_referee() output, or None if unknown.
    matchweek:    fotmob_report.extract_matchweek() output, or None if unknown -
                  powers the Fixtures tab's matchweek filter.
    """
    # Safety net: refuse to replace a match that already has FotMob data with
    # a save that has none (a blocked/wrong-match FotMob scrape). Raising here,
    # before anything is deleted, keeps the existing data intact and surfaces
    # the failure to the caller (the batch runner shows it as a failed match).
    _new_has_fm = any(isinstance(ex, dict) and ex.get('fm_totals') for ex in team_stats.values())
    if not _new_has_fm and _existing_has_fotmob(db, match_id):
        raise RuntimeError(
            f"FotMob data was NOT updated for match {match_id}: this scrape came back "
            "without FotMob data, and the database already has FotMob data for this "
            "match. Nothing was saved - the existing data is unchanged."
        )

    try:
        # See _find_stale_duplicate_match_ids()'s own docstring - this
        # catches a re-saved match whose match_id came out DIFFERENT from a
        # previous save (a URL/parsing quirk, not a real second fixture),
        # which the match_id-scoped delete-then-insert below can't catch on
        # its own since it only knows about ITS OWN match_id. Deleting the
        # stale row(s) entirely - matches row included - before this save
        # proceeds guarantees at most one row per real-world fixture,
        # regardless of what match_id string this particular scrape/URL
        # happened to produce.
        for _stale_id in _find_stale_duplicate_match_ids(db, match_id, home_team, away_team, match_date):
            for _table in ("shots", "passes", "touches", "carries", "team_match_stats", "player_match_stats", "matches"):
                db.execute(f"DELETE FROM {_table} WHERE match_id = ?", (_stale_id,))

        upsert_match(db, match_id, home_team, away_team, competition, match_date, ws_events,
                     fm_shots, referee, matchweek, ws_url=ws_url, fm_url=fm_url)
        # A re-save of an already-published match is meant to be a full
        # replace, not a merge: every child table below is keyed on tuples
        # like (match_id, team, player, minute, second, x, y) or similar, so
        # if the newly computed rows don't line up EXACTLY with the old
        # ones - a receiver that resolves differently now, a fixed team-name
        # alias, a code change that drops/adds a row, or literally any
        # difference between the two runs - the old rows that no longer
        # match anything new just sit there forever as orphans, still
        # counted in every season table/graphic. Clearing everything tied to
        # this match_id first (inside the same transaction as the upserts
        # below, so a failed save still rolls back cleanly) guarantees the
        # old version can never linger and pollute aggregates.
        for _table in ("shots", "passes", "touches", "carries", "team_match_stats", "player_match_stats"):
            db.execute(f"DELETE FROM {_table} WHERE match_id = ?", (str(match_id),))
        for team, extra in team_stats.items():
            upsert_team_stats(db, match_id, team, extra, is_home=(team == home_team))
        for (team, player), extra in player_stats.items():
            upsert_player_stats(db, match_id, team, player, extra)
        if shots_df is not None:
            upsert_shots(db, match_id, shots_df)
        if passes_df is not None:
            upsert_passes(db, match_id, passes_df)
        if touches_df is not None:
            upsert_touches(db, match_id, touches_df)
        if carries_df is not None:
            upsert_carries(db, match_id, carries_df)
        db.commit()
    except Exception:
        db.rollback()
        raise


# ============================================================
# Read helpers (used by dashboard_app.py)
# ============================================================
def fetch_matches(db: DB) -> pd.DataFrame:
    cur = db.execute("SELECT * FROM matches ORDER BY match_date DESC, scraped_at DESC")
    cols = [d[0] for d in cur.description]
    return pd.DataFrame(cur.fetchall(), columns=cols)


def _load_team_extras(db: DB) -> dict:
    """
    Load every team's extra_json from team_match_stats, keyed as
    {match_id: {team: extra_dict}}.  Used by every read function below.
    """
    cur = db.execute("SELECT match_id, team, extra_json FROM team_match_stats")
    out = {}
    for match_id, team, extra_json in cur.fetchall():
        out.setdefault(match_id, {})[team] = json.loads(extra_json) if extra_json else {}
    return out


def _team_match_totals(extras: dict) -> dict:
    """
    Given ONE team's extra_dict from team_match_stats, return a merged
    totals dict with the best available values, preferring fm_totals over
    ws_totals where both exist.

    Keys returned (may be None when neither source has the value):
      Goals, Total xG, Shots, Ball possession
    """
    fm = extras.get("fm_totals") or {}
    ws = extras.get("ws_totals") or {}
    return {
        "Goals": fm.get("Goals") if fm.get("Goals") is not None else ws.get("Goals"),
        "Total xG": fm.get("Total xG"),                   # WhoScored has no xG
        "Shots": fm.get("Shots") if fm.get("Shots") is not None else ws.get("Shots"),
        "Ball possession": (fm.get("Ball possession")
                            if fm.get("Ball possession") is not None
                            else ws.get("Possession %")),
    }


def _season_label(date_str):
    """
    Derives a 'YYYY/YY' season label (e.g. '2026/27') from a match's date -
    there's no real 'season' field scraped from anywhere (FotMob's match
    JSON doesn't carry one - see fotmob_report.extract_league_name()'s
    docstring), so this is computed on the fly from match_date instead of
    stored. Uses the standard European football season convention (roughly
    July - June): a date in July or later belongs to the season starting
    that year, anything before July belongs to the season that started the
    PREVIOUS year. Returns None if match_date is missing/unparseable rather
    than raising - a match with a bad/blank date just won't have a season
    filter value.
    """
    if not date_str:
        return None
    try:
        year, month = int(str(date_str)[:4]), int(str(date_str)[5:7])
    except (ValueError, IndexError):
        return None
    start_year = year if month >= 7 else year - 1
    return f"{start_year}/{(start_year + 1) % 100:02d}"


# Season(s) to keep out of general view - per explicit request, matches from
# these seasons now exist in the database, but should stay hidden from every
# page EXCEPT the Man Utd Team Page (League Overview, the Player Stats tab,
# the Fixtures tab, and every OTHER team's own Team Page should all behave as
# if these seasons don't exist at all). Not a data-quality decision - the
# matches are presumably fine - purely a "don't show this yet" visibility
# rule, so it's kept as its own small, clearly-labeled set rather than
# folded into any filtering logic that implies something's wrong with the
# data itself. Add/remove season labels here (see _season_label() for the
# 'YYYY/YY' format) if this list ever needs to change.
_HIDDEN_SEASONS = {"2023/24"}

# Man Utd name-variant markers - duplicated from pitch_viz._MANU_MARKERS/
# _is_man_utd() rather than imported (same "small helper duplicated across
# files instead of a cross-module import" reasoning as this file's own
# _pitch_third()/_in_box() duplication of whoscored_report.py's third()/
# in_box() - see fetch_season_touches_totals()'s comment above). Used only
# to decide whether _HIDDEN_SEASONS should stay hidden for a given team.
_MANU_MARKERS = ["man utd", "man united", "manchester united"]


def _is_man_utd(team_name):
    """True when team_name is some spelling of Manchester United - see
    _MANU_MARKERS above. False (never crashes) for None/empty."""
    if not team_name:
        return False
    name = str(team_name).strip().lower()
    return any(marker in name for marker in _MANU_MARKERS)


def fetch_fixtures(db: DB, include_hidden_seasons=False) -> pd.DataFrame:
    """
    One row per match, shaped for dashboard_app.py's Fixtures tab: match_id
    (kept for the clickable link to the match detail view, not meant to be
    shown as its own column), Date, Competition, Matchweek, Season, Home
    Team, Home xG, Score, Away xG, Away Team, Referee.

    Score and xG aren't their own columns on the 'matches' table - they're
    pulled from each team's own 'fm_totals' entry inside team_match_stats.
    extra_json (Goals / 'Total xG'), which every match saved via
    combined_streamlit_app.py or batch_lib.py already carries. That means
    this works retroactively for every match already in the database - no
    re-scraping or backfill needed, unlike Referee/Matchweek (genuinely new
    fields - see fotmob_report.extract_referee()/extract_matchweek()),
    which are None for anything saved before those existed. Season needs no
    backfill at all since it's derived from match_date, which every match
    has always had.

    Matches from any season in _HIDDEN_SEASONS are dropped unless
    include_hidden_seasons=True (default False) - the Fixtures tab itself
    never passes it, so those matches stay fully hidden there regardless of
    which teams played in them (that tab has no per-team scoping to make an
    exception with in the first place). fetch_team_match_log() below is the
    one caller that passes True, and only when the team it's building a log
    for is Man Utd (see _is_man_utd()) - the same "hidden everywhere except
    the Man Utd Team Page" rule fetch_available_seasons() already applies,
    just threaded through here too so that page's own Match Log table isn't
    silently emptied out for a season its season dropdown otherwise offers.
    """
    matches = fetch_matches(db)
    cols = ["match_id", "Date", "Competition", "Matchweek", "Season", "Home Team", "Home xG",
            "Score", "Away xG", "Away Team", "Referee"]
    if matches.empty:
        return pd.DataFrame(columns=cols)

    extras_by_match = _load_team_extras(db)

    records = []
    for _, m in matches.iterrows():
        match_extras = extras_by_match.get(m["match_id"], {})
        home_merged = _team_match_totals(match_extras.get(m["home_team"], {}))
        away_merged = _team_match_totals(match_extras.get(m["away_team"], {}))
        home_goals, away_goals = home_merged["Goals"], away_merged["Goals"]
        score = (f"{int(home_goals)} - {int(away_goals)}"
                 if home_goals is not None and away_goals is not None else None)
        records.append({
            "match_id": m["match_id"],
            "Date": m["match_date"],
            "Competition": m["competition"],
            "Matchweek": m.get("matchweek"),
            "Season": _season_label(m["match_date"]),
            "Home Team": m["home_team"],
            "Home xG": home_merged["Total xG"],
            "Score": score,
            "Away xG": away_merged["Total xG"],
            "Away Team": m["away_team"],
            "Referee": m.get("referee"),
        })
    out = pd.DataFrame(records, columns=cols)
    if not include_hidden_seasons:
        out = out[~out["Season"].isin(_HIDDEN_SEASONS)]
    # Ascending by Date - oldest match first, newest at the bottom - even
    # though fetch_matches() itself (used above) is newest-first (that order
    # suits other callers, e.g. season-cumulative tables that want to short-
    # circuit on recent matches). A match with no date at all sorts last.
    return out.sort_values("Date", na_position="last").reset_index(drop=True)


def fetch_team_match_log(db: DB, team, season, competition=None) -> pd.DataFrame:
    """
    One team's own slice of fetch_fixtures() - identical columns/row shape,
    filtered down to just the matches this team played in this season.
    Powers the Team Page's match log table, which is deliberately built to
    look exactly like the Fixtures tab's table (same renderer - see
    dashboard_app._render_fixtures_like_table()). Already in ascending date
    order since fetch_fixtures() itself is.

    competition: optional Competition filter (fetch_fixtures()'s own column
    of that name, same underlying matches.competition value) - see
    fetch_team_season_scoring_stats()'s own docstring for the exact same
    convention (None includes every competition together). The Team Page
    passes its own selected Competition through here too, so the match log
    always lists only the matches actually counted in the tables above it.

    Passes include_hidden_seasons=True into fetch_fixtures() when team is
    Man Utd (see _is_man_utd()), so a hidden season that's only reachable
    via the Man Utd Team Page's own season dropdown (see fetch_available_
    seasons()) still gets a populated Match Log table there instead of
    coming back empty - fetch_fixtures() would otherwise strip those
    matches out before this function ever gets to filter by team/season.
    """
    fixtures = fetch_fixtures(db, include_hidden_seasons=_is_man_utd(team))
    if fixtures.empty:
        return fixtures
    scoped = fixtures[
        ((fixtures["Home Team"] == team) | (fixtures["Away Team"] == team))
        & (fixtures["Season"] == season)
    ]
    if competition is not None:
        scoped = scoped[scoped["Competition"] == competition]
    return scoped.reset_index(drop=True)


def _flatten_extra(rows, id_cols):
    """Turn a list of (id_col_values..., extra_json) rows into one wide DataFrame,
    with each namespaced JSON key flattened to '<namespace>.<stat>' columns."""
    records = []
    for row in rows:
        *ids, extra_json = row
        rec = dict(zip(id_cols, ids))
        extra = json.loads(extra_json) if extra_json else {}
        for namespace, stats in extra.items():
            if isinstance(stats, dict):
                for k, v in stats.items():
                    rec[f"{namespace}.{k}"] = v
        records.append(rec)
    return pd.DataFrame(records)


def fetch_team_trends(db: DB, team: str) -> pd.DataFrame:
    """Every match_date + all of this team's stats (flattened from extra_json), oldest first."""
    cur = db.execute("""
        SELECT m.match_date, t.match_id, t.team, t.is_home, t.extra_json
        FROM team_match_stats t JOIN matches m ON m.match_id = t.match_id
        WHERE t.team = ?
        ORDER BY m.match_date ASC
    """, (team,))
    rows = [(r[0], r[1], r[2], r[3], r[4]) for r in cur.fetchall()]
    df = _flatten_extra(rows, ["match_date", "match_id", "team", "is_home"])
    return df


def fetch_team_stats_for_match(db: DB, match_id) -> pd.DataFrame:
    """
    Both teams' stats (flattened from extra_json) for ONE match - the
    match detail view's equivalent of fetch_team_trends(), scoped to a
    single match instead of a single team across the whole season.
    """
    cur = db.execute("""
        SELECT team, is_home, extra_json
        FROM team_match_stats
        WHERE match_id = ?
    """, (str(match_id),))
    rows = [(r[0], r[1], r[2]) for r in cur.fetchall()]
    return _flatten_extra(rows, ["team", "is_home"])


# (display label, fm_totals key) - the key names are exactly what
# compute_totals() in fotmob_report.py produces, confirmed against a real
# match. 'Shots on target' is deliberately FotMob's own published stat
# (lowercase 't'), not the shot-map-derived 'Shots on Target' (capital
# 'T') that also lives in the same fm_totals dict under a different key -
# same "prefer FotMob's own published figure" reasoning as 'Total xG' (see
# compute_totals()'s own docstring), and confirmed to matter in practice:
# the two disagreed by a wide margin on a real match (13 vs 5).
_MATCH_SUMMARY_FIELDS = [
    ("Goals", "Goals"),
    ("Shots", "Shots"),
    ("Shots on target", "Shots on target"),
    ("Shots inside box", "Shots inside box"),
    ("Possession", "Ball possession"),
    ("Big Chances", "Big chances"),
    ("Corners", "Corners"),
    ("Fouls", "Fouls committed"),
]


def _fmt_match_summary_value(value, label):
    if value is None:
        return "-"
    try:
        if label == "Possession":
            return f"{float(value):.0f}%"
        if float(value) == int(float(value)):
            return str(int(float(value)))
        return f"{float(value):.2f}"
    except (TypeError, ValueError):
        return str(value)


def fetch_match_summary(db: DB, match_id) -> pd.DataFrame:
    """
    Compact home-vs-away summary table for the match detail view's Team
    Totals tab: one row per stat (Goals, Shots, Shots on target, Shots
    inside box, Possession, Big Chances, Corners, Fouls), laid out as
    <home team name> | Metric | <away team name> - the two team names ARE
    the column headers (rather than generic 'Home'/'Away' headers plus a
    separate leading 'Team' data row repeating them), so the table reads
    top-to-bottom as a single side-by-side comparison with no redundant
    first row. xG deliberately isn't repeated here - it already shows in
    the page header above this table (see _render_match_detail()).

    Reads straight from team_match_stats.extra_json's 'fm_totals' namespace
    (compute_totals()'s own output) by field name, rather than going
    through fetch_team_stats_for_match()'s generic flattened-everything
    table - see _MATCH_SUMMARY_FIELDS above for why that distinction
    matters for 'Shots on target' specifically.

    A stat an older saved match doesn't have (Possession/Big Chances/
    Corners/Shots inside box/FotMob's own Shots on target weren't captured
    at all before a fix to where FotMob's stat groups actually live in the
    raw JSON - see fotmob_report._get_fotmob_stat_groups()) shows as '-'
    rather than a misleading 0 - re-save that match to backfill it.
    """
    matches = fetch_matches(db)
    match_row = matches[matches["match_id"] == str(match_id)]
    if match_row.empty:
        return pd.DataFrame(columns=["Home", "Metric", "Away"])
    match_row = match_row.iloc[0]
    home_team, away_team = match_row["home_team"], match_row["away_team"]
    cols = [home_team, "Metric", away_team]

    cur = db.execute("SELECT team, extra_json FROM team_match_stats WHERE match_id = ?", (str(match_id),))
    merged_by_team = {}
    for team, extra_json in cur.fetchall():
        extra = json.loads(extra_json) if extra_json else {}
        fm = extra.get("fm_totals") or {}
        ws = extra.get("ws_totals") or {}
        # Merge: fm_totals preferred, fall back to ws_totals for shared keys
        merged = dict(fm)  # start with all fm_totals
        for k, v in ws.items():
            if k == "Possession %":
                merged.setdefault("Ball possession", v)
            else:
                merged.setdefault(k, v)
        merged_by_team[team] = merged

    home_stats = merged_by_team.get(home_team, {})
    away_stats = merged_by_team.get(away_team, {})

    records = []
    for label, key in _MATCH_SUMMARY_FIELDS:
        records.append({
            home_team: _fmt_match_summary_value(home_stats.get(key), label),
            "Metric": label,
            away_team: _fmt_match_summary_value(away_stats.get(key), label),
        })
    return pd.DataFrame(records, columns=cols)


def _fmt_adv_plain_int(value):
    """Formats a plain count (Shots, Duels won, Number of sprints, 10+ Pass
    Sequences, ...) as a whole number - '-' if genuinely missing rather than
    a misleading 0, matching _fmt_match_summary_value()'s convention."""
    if value is None:
        return "-"
    try:
        return str(int(round(float(value))))
    except (TypeError, ValueError):
        return str(value)


def _fmt_adv_decimal(value, dp=2):
    """Formats a decimal stat (PPDA, Passes per Sequence, the xG family) to
    a fixed number of decimal places. Handles FotMob's own xG fields, which
    are already-formatted STRINGS like '1.01' rather than floats (see
    fotmob_report._get_fotmob_stat_groups()'s raw JSON shape), just as
    happily as WhoScored's own float fields."""
    if value is None:
        return "-"
    try:
        return f"{float(value):.{dp}f}"
    except (TypeError, ValueError):
        return str(value)


def _fmt_adv_percent(value, dp=1):
    """Field Tilt - stored as a plain float (e.g. 62.3), '%' added here."""
    if value is None:
        return "-"
    try:
        return f"{float(value):.{dp}f}%"
    except (TypeError, ValueError):
        return str(value)


def _fmt_adv_metres(value, dp=1):
    """Defensive Action Height - already stored in metres."""
    if value is None:
        return "-"
    try:
        return f"{float(value):.{dp}f}m"
    except (TypeError, ValueError):
        return str(value)


def _fmt_adv_km_from_m(value, dp=1):
    """FotMob's own Distance covered/Sprinting distance stats are published
    in raw METRES (e.g. 118485) - converted to km here for a readable
    scoreboard-style number ('118.5 km') rather than a 6-digit metre count."""
    if value is None:
        return "-"
    try:
        return f"{float(value) / 1000:.{dp}f} km"
    except (TypeError, ValueError):
        return str(value)


def _fmt_adv_passthrough(value):
    """FotMob already formats some stats as a ready-to-display string
    ('28 (60%)' for Ground/Aerial duels won and Successful dribbles) -
    passed straight through rather than reformatted."""
    return "-" if value is None else str(value)


# Each entry: (table title, [(display label, source namespace, source key,
# formatter function), ...]). 'ws_totals'/'fm_totals' are the two namespaces
# batch_lib.build_db_stats() saves under team_match_stats.extra_json per
# team - 'ws_totals' is whoscored_report.compute_totals()'s output (Field
# Tilt/PPDA/10+ Pass Sequences/Avg Passes per Sequence/Defensive Action
# Height are WhoScored/Opta-style advanced metrics FotMob doesn't publish
# at all), 'fm_totals' is fotmob_report.compute_totals()'s output
# (everything else here is FotMob's own published stat, preferred over
# recomputing it ourselves wherever FotMob publishes it at all - same
# "trust FotMob's own number" reasoning as Total xG/Goals there). Backs
# fetch_advanced_stats_tables() below - the match detail view's Advanced
# Stats tab.
_ADVANCED_STATS_TABLES = [
    ("Team Style", [
        ("Field Tilt", "ws_totals", "Field Tilt %", _fmt_adv_percent),
        ("PPDA", "ws_totals", "PPDA", lambda v: _fmt_adv_decimal(v, 2)),
        ("10+ Pass Sequences", "ws_totals", "10+ Pass Sequences", _fmt_adv_plain_int),
        ("Passes per Sequence", "ws_totals", "Avg Passes per Sequence", lambda v: _fmt_adv_decimal(v, 2)),
        ("Deep Completions", "ws_totals", "Deep Completions", _fmt_adv_plain_int),
        ("Def Line Height", "ws_totals", "Defensive Action Height (m)", lambda v: _fmt_adv_metres(v, 1)),
    ]),
    ("Shots", [
        ("Shots", "fm_totals", "Shots", _fmt_adv_plain_int),
        ("Shots on Target", "fm_totals", "Shots on target", _fmt_adv_plain_int),
        ("Shots Inside box", "fm_totals", "Shots inside box", _fmt_adv_plain_int),
        ("Shots outside box", "fm_totals", "Shots outside box", _fmt_adv_plain_int),
        ("Hit woodwork", "fm_totals", "Hit woodwork", _fmt_adv_plain_int),
        ("Shots blocked", "fm_totals", "Blocked shots", _fmt_adv_plain_int),
    ]),
    ("Expected Goals", [
        ("Total xG", "fm_totals", "Total xG", lambda v: _fmt_adv_decimal(v, 2)),
        ("non-penalty xG", "fm_totals", "xG non-penalty", lambda v: _fmt_adv_decimal(v, 2)),
        ("Post-Shot xG", "fm_totals", "xG on target (xGOT)", lambda v: _fmt_adv_decimal(v, 2)),
        ("Open Play xG", "fm_totals", "xG open play", lambda v: _fmt_adv_decimal(v, 2)),
        ("Set Piece xG", "fm_totals", "xG set play", lambda v: _fmt_adv_decimal(v, 2)),
    ]),
    ("Duels", [
        ("Duels won", "fm_totals", "Duels won", _fmt_adv_plain_int),
        ("Ground duels won", "fm_totals", "Ground duels won", _fmt_adv_passthrough),
        ("Aerial duels won", "fm_totals", "Aerial duels won", _fmt_adv_passthrough),
        ("Successful dribbles", "fm_totals", "Successful dribbles", _fmt_adv_passthrough),
    ]),
    ("Physical", [
        ("Number of sprints", "fm_totals", "Number of sprints", _fmt_adv_plain_int),
        ("Total sprinting distance", "fm_totals", "Sprinting distance", lambda v: _fmt_adv_km_from_m(v, 2)),
        ("Total distance covered", "fm_totals", "Distance covered", lambda v: _fmt_adv_km_from_m(v, 1)),
    ]),
]


def fetch_advanced_stats_tables(db: DB, match_id) -> dict:
    """
    The match detail view's Advanced Stats tab: five small Home/Metric/Away
    tables (Team Style, Shots, Expected Goals, Duels, Physical), each shaped
    exactly like fetch_match_summary()'s Team Totals table (the two team
    names as the column headers, one row per stat, no separate 'Team' row)
    so dashboard_app.py can render every one of them with that same shared
    HTML-table styling helper - just smaller, laid out up to 3 across per
    row. See _ADVANCED_STATS_TABLES above for the exact field-to-namespace/
    key mapping and why each field lives where it does.

    Returns an (insertion-ordered) dict of {table title: DataFrame}, always
    all 5 titles even for a match with zero saved stats (each such
    DataFrame is then empty) - dashboard_app.py can treat "no rows" as
    "show an info box" uniformly rather than a missing dict key. A stat
    this match's save doesn't have (an older save from before that stat was
    captured, or a competition/match FotMob simply didn't publish it for)
    shows as '-' per-cell rather than a misleading 0/blank row, same
    convention as fetch_match_summary().
    """
    empty_result = {title: pd.DataFrame(columns=["Home", "Metric", "Away"])
                     for title, _ in _ADVANCED_STATS_TABLES}

    matches = fetch_matches(db)
    match_row = matches[matches["match_id"] == str(match_id)]
    if match_row.empty:
        return empty_result
    match_row = match_row.iloc[0]
    home_team, away_team = match_row["home_team"], match_row["away_team"]
    cols = [home_team, "Metric", away_team]

    cur = db.execute("SELECT team, extra_json FROM team_match_stats WHERE match_id = ?", (str(match_id),))
    stats_by_team = {}
    for team, extra_json in cur.fetchall():
        stats_by_team[team] = json.loads(extra_json) if extra_json else {}

    home_extra = stats_by_team.get(home_team, {})
    away_extra = stats_by_team.get(away_team, {})

    result = {}
    for title, fields in _ADVANCED_STATS_TABLES:
        records = []
        for label, namespace, key, fmt in fields:
            home_val = (home_extra.get(namespace) or {}).get(key)
            away_val = (away_extra.get(namespace) or {}).get(key)
            records.append({
                home_team: fmt(home_val),
                "Metric": label,
                away_team: fmt(away_val),
            })
        result[title] = pd.DataFrame(records, columns=cols)
    return result


def fetch_player_stats_for_match(db: DB, match_id) -> pd.DataFrame:
    """Every player's stats (flattened from extra_json) for ONE match."""
    cur = db.execute("""
        SELECT team, player, extra_json
        FROM player_match_stats
        WHERE match_id = ?
    """, (str(match_id),))
    rows = [(r[0], r[1], r[2]) for r in cur.fetchall()]
    return _flatten_extra(rows, ["team", "player"])


def _fetch_player_namespaces(db: DB, match_id, namespaces: list) -> pd.DataFrame:
    """
    Pulls just the given namespace(s) out of every player_match_stats row
    for this match - e.g. ['ws_passing', 'fm_line_breaking_passes'] - merged
    into one 'Team'/'Player' + stat-columns DataFrame, rather than going
    through fetch_player_stats_for_match()'s everything-flattened table.
    Used by each of the category-specific fetch_player_*() functions below
    (Scoring Stats/Possession/Passing/Defensive Actions/Defensive Action
    Locations) so each only pulls the couple of namespaces it actually
    needs, and gets back plain field names (no 'namespace.' prefix, no
    underscores) ready to show as real column headers.

    SPLIT-ROW HEALING: a player whose WhoScored name and FotMob name
    didn't match at save time (see batch_lib.build_db_stats()'s docstring)
    will have TWO player_match_stats rows in the DB - one keyed by the
    WhoScored spelling (holding ws_* namespaces), one by the FotMob
    spelling (holding fm_* namespaces). When both spellings are present
    for the SAME team in a single match, this function merges them so
    callers see a single player with all their data, using the WhoScored
    name. This is a read-time fix for data saved before build_db_stats()'s
    own post-processing merge was added; once those matches are re-scraped
    (with the new merge), only one row per player will exist and this
    code-path is a no-op.
    """
    cur = db.execute("""
        SELECT team, player, extra_json
        FROM player_match_stats
        WHERE match_id = ?
    """, (str(match_id),))

    # First pass: collect raw rows with their full extra_json dicts so we
    # can detect and merge split entries before flattening.
    raw_rows = []
    for team, player, extra_json in cur.fetchall():
        extra = json.loads(extra_json) if extra_json else {}
        raw_rows.append((team, player, extra))

    # Detect split rows: for each team, find rows that have ONLY fm_*
    # namespaces and try to merge them into a row that has ws_* namespaces.
    # This mirrors batch_lib.build_db_stats()'s post-processing merge.
    if len(raw_rows) > 1:
        raw_rows = _heal_split_player_rows(raw_rows)

    records = []
    for team, player, extra in raw_rows:
        rec = {"Team": team, "Player": player}
        found_any = False
        for ns in namespaces:
            ns_dict = extra.get(ns)
            if isinstance(ns_dict, dict):
                found_any = True
                rec.update(ns_dict)
        if found_any:
            records.append(rec)
    return pd.DataFrame(records)


def _heal_split_player_rows(raw_rows):
    """
    Merge split player_match_stats rows where one row has only ws_*
    namespaces and another has only fm_* namespaces for the same real
    player on the same team. Returns the (possibly shorter) list of
    (team, player, extra_dict) tuples.

    NOTE: this function deliberately does NOT import combined_report.py
    (which transitively imports whoscored_report → selenium) because it
    runs on Streamlit Cloud where selenium isn't installed. Instead it
    duplicates the tiny _normalize_name() logic inline (accent stripping +
    lowercasing). The full PLAYER_NAME_ALIASES lookup isn't needed here -
    alias-resolvable cases are already handled at SAVE time by
    batch_lib.build_db_stats()'s _to_ws_player_name(); this function only
    catches cases where plain normalization or last-name matching suffices
    for data that was saved before that fix existed.
    """
    import unicodedata as _ud

    def _norm(name):
        """Strip accents, lowercase, collapse whitespace."""
        if not isinstance(name, str):
            return ""
        nfkd = _ud.normalize("NFKD", name)
        ascii_name = "".join(c for c in nfkd if not _ud.combining(c))
        ascii_name = re.sub(r"[^a-zA-Z0-9]+", " ", ascii_name)
        return " ".join(ascii_name.lower().split())

    def _has_ws(extra):
        return any(k.startswith("ws_") for k in extra)

    def _has_fm(extra):
        return any(k.startswith("fm_") for k in extra)

    def _last_name(name):
        parts = _norm(name).split()
        return parts[-1] if parts else ""

    # Index FM-only rows by team
    fm_only_indices = []
    ws_indices_by_team = {}
    for i, (team, player, extra) in enumerate(raw_rows):
        if _has_fm(extra) and not _has_ws(extra):
            fm_only_indices.append(i)
        if _has_ws(extra):
            ws_indices_by_team.setdefault(team, []).append(i)

    if not fm_only_indices:
        return raw_rows

    merged_into = {}  # fm_index -> ws_index
    for fi in fm_only_indices:
        fm_team, fm_player, fm_extra = raw_rows[fi]
        fm_canon = _norm(fm_player)

        # Pass 1: normalized-name match
        for wi in ws_indices_by_team.get(fm_team, []):
            ws_team, ws_player, ws_extra = raw_rows[wi]
            if _norm(ws_player) == fm_canon:
                merged_into[fi] = wi
                break

        # Pass 2: unique last-name match (only if one WhoScored entry
        # on the same team shares the last name and lacks fm_ data)
        if fi not in merged_into:
            fm_last = _last_name(fm_player)
            if fm_last:
                candidates = [
                    wi for wi in ws_indices_by_team.get(fm_team, [])
                    if _last_name(raw_rows[wi][1]) == fm_last
                    and not _has_fm(raw_rows[wi][2])
                ]
                if len(candidates) == 1:
                    merged_into[fi] = candidates[0]

    if not merged_into:
        return raw_rows

    # Apply merges
    for fi, wi in merged_into.items():
        fm_team, fm_player, fm_extra = raw_rows[fi]
        ws_team, ws_player, ws_extra = raw_rows[wi]
        # Merge fm_* namespaces into the ws entry
        for k, v in fm_extra.items():
            ws_extra.setdefault(k, v)

    # Return rows excluding the merged FM-only ones
    return [row for i, row in enumerate(raw_rows) if i not in merged_into]


def _player_category_table(db: DB, match_id, home_team, away_team, namespaces: list,
                            columns: list) -> dict:
    """
    Shared plumbing for every Player Stats category table on the match
    detail view: pulls the given namespace(s) (see _fetch_player_namespaces()
    above), keeps only the requested columns (in the given order), then
    splits into (home, away) with a 'Team Total' row appended to each
    summing every numeric column - matching the requested layout (two
    separate tables, home on top / away below, each with a bottom total
    row).

    A column that's ENTIRELY missing for this match - e.g. 'fm_scoring'
    (Scoring Stats) or 'ws_defensive_locations' (Defensive Action Locations)
    not existing at all for a match saved before those namespaces were
    added - shows '-' for every player AND the Team Total, rather than a
    fabricated 0 that would misleadingly read as "confirmed zero shots/
    sprints/etc for every single player". A column that DOES exist but is
    blank for one specific player (a real, individually-confirmed zero -
    e.g. a substitute with 0 Tackles) still shows a real 0. Re-save the
    match to backfill a genuinely '-' column.

    Returns {'home': DataFrame, 'away': DataFrame} - either can be empty if
    that team has no saved rows for these namespaces yet at all (e.g. an
    older match saved before this category existed).

    Every table returned here also gets a 'Position' column (GK/DEF/MID/
    FWD) inserted right after 'Player', sourced from the 'fm_position'
    namespace (fotmob_report.extract_player_positions()) via
    _fetch_position_map() below - kept as a separate lookup rather than
    folded into the namespaces/columns handling above because Position is
    a text label ('MID'), not a numeric stat, and would break the
    pd.to_numeric/round/astype(int) handling below. Shows '-' for the
    Team Total row (a position doesn't apply to a team-wide sum) and for
    any player missing from the fm_position namespace (an older match
    saved before it existed) - same "don't fabricate missing data"
    convention as every other column here.
    """
    df = _fetch_player_namespaces(db, match_id, namespaces)
    if df.empty:
        empty = pd.DataFrame(columns=["Player", "Position"] + columns)
        return {"home": empty, "away": empty}

    position_map = _fetch_position_map(db, match_id)

    missing_cols = [c for c in columns if c not in df.columns]
    present_cols = [c for c in columns if c in df.columns]

    for c in present_cols:
        df[c] = pd.to_numeric(df[c], errors="coerce").fillna(0)
        # xG/xA-style decimal stats keep 2 decimal places; every other
        # column here is a plain count, shown as a whole number. Decided by
        # a fixed name list rather than "is every value in this particular
        # match a whole number" so a column's display type can't flip
        # between matches depending on what happened to be scored that day.
        if c in _DECIMAL_STAT_COLUMNS:
            df[c] = df[c].round(2)
        else:
            df[c] = df[c].astype(int)

    def _one(team_name):
        sub = df[df["Team"] == team_name][["Player"] + present_cols].reset_index(drop=True)
        if sub.empty:
            return sub
        for c in missing_cols:
            sub[c] = "-"
        sub = sub[["Player"] + columns]
        sub.insert(1, "Position", [position_map.get((team_name, p), "-") for p in sub["Player"]])
        total = {c: (sub[c].sum() if c in present_cols else "-") for c in columns}
        total["Player"] = "Team Total"
        total["Position"] = "-"
        total_df = pd.DataFrame([total])[sub.columns]
        return pd.concat([sub, total_df], ignore_index=True)

    return {"home": _one(home_team), "away": _one(away_team)}


def _fetch_position_map(db: DB, match_id) -> dict:
    """
    Every player's broad GK/DEF/MID/FWD group for this match, keyed by
    (Team, Player) - sourced from the 'fm_position' namespace (fotmob_
    report.extract_player_positions(), merged into player_stats by
    batch_lib.build_db_stats()). Used by _player_category_table() above to
    add a 'Position' column to every Player Stats category table on the
    match detail view. Returns {} for a match saved before the fm_position
    namespace existed, or if no player on either side had a usable
    usualPosition value - callers already treat a missing key as '-', so
    an empty dict just means every player on this table shows '-'.
    """
    df = _fetch_player_namespaces(db, match_id, ["fm_position"])
    if df.empty or "Position" not in df.columns:
        return {}
    return {(row["Team"], row["Player"]): row["Position"] for _, row in df.iterrows()}


# Column order for each Player Stats category table - see the docstrings on
# fetch_player_scoring_stats()/fetch_player_possession()/fetch_player_passing()/
# fetch_player_defensive_actions()/fetch_player_defensive_locations() below
# for where each field is sourced from.
_SCORING_STATS_COLUMNS = ["Minutes Played", "Goals", "Assists", "Shots", "SCA",
                           "NPxG", "PS-xG", "xA", "PK", "PK Attempted", "Sprints"]
_DECIMAL_STAT_COLUMNS = {"NPxG", "PS-xG", "xA", "xG Buildup", "xT", "xT Carry", "xT Received"}
_POSSESSION_COLUMNS = ["Total Touches", "Own third", "Middle third", "Final third",
                        "Attacking Box", "Progressive Carries", "Carries into Final Third",
                        "Carries into Box", "Passes Received", "Progressive Passes Received",
                        "Zone 14 Touches", "xT Carry", "xT Received"]
# xG Buildup (whoscored_report.compute_xg_buildup(), merged into
# passing_out by combined_report.merge_xg_buildup() before it's saved)
# lands in the SAME 'ws_passing' namespace as every other column here,
# since it's just one more field on that same per-player row - no
# separate namespace needed. Kept as the table's final column per
# request. A match saved before this feature existed simply has no
# 'xG Buildup' key in its stored ws_passing dict, so this column shows up
# as missing (handled the same "-" vs real-0 way as every other column -
# see _player_category_table()'s own docstring).
_PASSING_COLUMNS = ["Passes Completed", "Passes Attempted", "Passes Forward", "Headed",
                     "Crosses Attempted", "Crosses Completed", "Passes into Final 1/3",
                     "Passes into the Box", "Progressive Passes", "Shot Assists", "SCA",
                     "xT", "Line Breaking Passes", "xG Buildup"]
_DEFENSIVE_ACTIONS_COLUMNS = ["Tackles", "Interceptions", "Passes Blocked", "Shots Blocked"]
_DEFENSIVE_LOCATIONS_COLUMNS = [
    f"{stat} {third}" for stat in ("Tackles", "Interceptions", "Passes Blocked", "Ball Recoveries")
    for third in ("Own Third", "Middle Third", "Final Third")
]


def _insert_g_pk_column(df):
    """
    Inserts the derived 'G-PK' column (non-penalty goals - Goals minus PK,
    i.e. penalties actually SCORED, not PK Attempted) into a Scoring Stats
    table (see fetch_player_scoring_stats()), immediately to the right of
    Assists, per request. df is one side's DataFrame (home or away, already
    including its own 'Team Total' row) from _player_category_table() -
    its Goals/PK Team Total values are already sums-across-players, and
    Goals - PK computed on that summed row gives the correct season total
    directly (sum-then-subtract is mathematically identical to subtracting
    each player's own difference and summing those, same reasoning as this
    project's other derived difference columns).

    Shows '-' for every row if Goals or PK is entirely missing for this
    match (an older match saved before 'fm_scoring' existed - see
    _player_category_table()'s own docstring on when a column is entirely
    '-') rather than fabricating a number from missing data.
    """
    if df.empty or "Goals" not in df.columns or "PK" not in df.columns:
        return df
    df = df.copy()
    if (df["Goals"] == "-").any() or (df["PK"] == "-").any():
        g_pk = "-"
    else:
        g_pk = df["Goals"] - df["PK"]
    df.insert(df.columns.get_loc("Assists") + 1, "G-PK", g_pk)
    return df


def fetch_player_scoring_stats(db: DB, match_id, home_team, away_team) -> dict:
    """
    Scoring Stats category: Minutes Played, Goals, Assists, G-PK, Shots,
    SCA, NPxG, PS-xG, xA, PK, PK Attempted, Sprints - one row per player,
    'Team Total' row at the bottom. Minutes Played/Goals/Assists/Shots/
    NPxG/PS-xG/xA/PK/PK Attempted/Sprints all come from the 'fm_scoring'
    namespace (fotmob_report.compute_player_scoring_stats()); SCA is
    pulled in from 'ws_passing' instead of being duplicated into
    fm_scoring, since it's also the Passing category's own SCA figure
    (fotmob_report.compute_passing()'s real Shot-Creating-Actions count,
    not a FotMob proxy) - one real number, shown on both tables. G-PK is
    a derived column (Goals minus PK) added afterward - see
    _insert_g_pk_column().
    """
    tables = _player_category_table(db, match_id, home_team, away_team,
                                     ["fm_scoring", "ws_passing"], _SCORING_STATS_COLUMNS)
    return {side: _insert_g_pk_column(side_df) for side, side_df in tables.items()}


def fetch_player_possession(db: DB, match_id, home_team, away_team) -> dict:
    """
    Possession category: the same per-player fields as the WhoScored report's
    own Touches tab (Total Touches, thirds, Attacking Box, Progressive
    Carries/Carries into Final Third/Box, Passes Received, Progressive
    Passes Received, Zone 14 Touches) - read straight from the 'ws_touches'
    namespace (whoscored_report.compute_touches()'s player_third table).
    """
    return _player_category_table(db, match_id, home_team, away_team,
                                   ["ws_touches"], _POSSESSION_COLUMNS)


def fetch_player_passing(db: DB, match_id, home_team, away_team) -> dict:
    """
    Passing category: the same per-player fields as the WhoScored report's
    own Passing tab (Passes Completed/Attempted/Forward, Headed, Crosses
    Attempted/Completed, Passes into Final 1/3/the Box, Progressive Passes,
    Shot Assists, SCA - from the 'ws_passing' namespace, whoscored_report.
    compute_passing()), plus Line Breaking Passes (FotMob's own figure,
    'fm_line_breaking_passes' namespace) folded in as an extra column per
    the request to add it to this tab specifically, and xG Buildup
    (combined_report.compute_xg_buildup(), merged into passing_out - and
    so into this same 'ws_passing' namespace - before saving; see
    merge_xg_buildup()'s docstring) as the final column.
    """
    return _player_category_table(db, match_id, home_team, away_team,
                                   ["ws_passing", "fm_line_breaking_passes"], _PASSING_COLUMNS)


def fetch_player_defensive_actions(db: DB, match_id, home_team, away_team) -> dict:
    """
    Defensive Actions category: the same per-player fields as the
    WhoScored report's own Defensive Actions tab (Tackles, Interceptions,
    Passes Blocked, Shots Blocked) - read straight from the 'ws_defensive'
    namespace (whoscored_report.compute_defensive_actions()).
    """
    return _player_category_table(db, match_id, home_team, away_team,
                                   ["ws_defensive"], _DEFENSIVE_ACTIONS_COLUMNS)


def fetch_player_defensive_locations(db: DB, match_id, home_team, away_team) -> dict:
    """
    Defensive Action Locations category: the same per-player fields as the
    WhoScored report's own Defensive Action Location tab (Tackles/
    Interceptions/Passes Blocked/Ball Recoveries, each broken down by Own/
    Middle/Final Third) - read straight from the 'ws_defensive_locations'
    namespace (whoscored_report.compute_defensive_action_location()). Only
    populated for matches saved after this namespace was added - an older
    match saved before then shows an all-zero table rather than raising
    (see _player_category_table()'s own docstring on missing columns).
    """
    return _player_category_table(db, match_id, home_team, away_team,
                                   ["ws_defensive_locations"], _DEFENSIVE_LOCATIONS_COLUMNS)


def fetch_distinct_players(db: DB) -> list:
    """
    Every distinct player name that's ever appeared in player_match_stats,
    sorted alphabetically - lets dashboard_app.py offer a dropdown instead
    of a free-text "type the exact name" box for Player Trends. A typed
    name has to match fetch_player_trends()'s WHERE p.player = ? exactly,
    including case and whitespace, with no fuzzy fallback - a dropdown
    populated from the real saved names removes that whole class of typo/
    capitalization bugs instead of just warning about it.
    """
    cur = db.execute("SELECT DISTINCT player FROM player_match_stats ORDER BY player")
    return [r[0] for r in cur.fetchall()]


def fetch_player_trends(db: DB, player: str) -> pd.DataFrame:
    cur = db.execute("""
        SELECT m.match_date, p.match_id, p.team, p.player, p.extra_json
        FROM player_match_stats p JOIN matches m ON m.match_id = p.match_id
        WHERE p.player = ?
        ORDER BY m.match_date ASC
    """, (player,))
    rows = [(r[0], r[1], r[2], r[3], r[4]) for r in cur.fetchall()]
    df = _flatten_extra(rows, ["match_date", "match_id", "team", "player"])
    return df


def fetch_shots(db: DB, match_id=None, team=None, player=None,
                 minute_min=None, minute_max=None) -> pd.DataFrame:
    """
    minute_min/minute_max: optional inclusive range on this shot's EFFECTIVE
    minute - 'minute' plus any stoppage-time 'added_time' (FotMob's own
    bookkeeping - a 90+3 shot has minute=90, added_time=3, effective minute
    93), not 'minute' alone, so a slider range like '80-Full Time' correctly
    includes stoppage-time shots rather than cutting them off at 90. See
    fetch_match_max_minute() for how a caller gets this match's own real
    upper bound (never a fixed 90) to build that slider in the first place.
    None (the default) for either bound means "no restriction on that side" -
    both left None reproduces this function's original all-shots behavior
    exactly, so every existing caller is unaffected.
    """
    sql = "SELECT * FROM shots WHERE 1=1"
    params = []
    if match_id is not None:
        sql += " AND match_id = ?"
        params.append(str(match_id))
    if team is not None:
        sql += " AND team = ?"
        params.append(team)
    if player is not None:
        sql += " AND player = ?"
        params.append(player)
    if minute_min is not None:
        sql += " AND (minute + COALESCE(added_time, 0)) >= ?"
        params.append(minute_min)
    if minute_max is not None:
        sql += " AND (minute + COALESCE(added_time, 0)) <= ?"
        params.append(minute_max)
    cur = db.execute(sql, tuple(params))
    cols = [d[0] for d in cur.description]
    return pd.DataFrame(cur.fetchall(), columns=cols)


def fetch_match_max_minute(db: DB, match_id) -> int:
    """
    This match's own actual last recorded minute, across every event-level
    table (shots/passes/touches) - the real 'Full Time' upper bound for the
    match report's minute-range slider (see dashboard_app._minute_range_
    slider()), rather than a fixed 90 that would either clip off a match
    with real stoppage time or overstate one that's missing data. Shots use
    'minute + added_time' as their effective minute (see fetch_shots()'s own
    docstring on why); passes/touches only ever carry a plain WhoScored
    'minute', no separate stoppage-time field. Returns 90 (a safe fallback)
    if this match has no rows in any of the three tables yet (e.g. an older
    match saved before they existed) - matches _no_scroll_height()-style
    "never error, just fall back to a sane default" handling used elsewhere
    in this project for missing/backfill-pending data.
    """
    shot_max = db.execute(
        "SELECT MAX(minute + COALESCE(added_time, 0)) FROM shots WHERE match_id = ?",
        (str(match_id),)
    ).fetchone()[0]
    pass_max = db.execute(
        "SELECT MAX(minute) FROM passes WHERE match_id = ?", (str(match_id),)
    ).fetchone()[0]
    touch_max = db.execute(
        "SELECT MAX(minute) FROM touches WHERE match_id = ?", (str(match_id),)
    ).fetchone()[0]
    candidates = [v for v in (shot_max, pass_max, touch_max) if v is not None]
    return int(max(candidates)) if candidates else 90


# Same column set/order as combined_report.COMBINED_SHOTS_COLUMNS - see
# fetch_shot_creating_actions() below for why this is reconstructed from
# the shots table rather than read as one of its own real columns.
_COMBINED_SHOTS_DISPLAY_COLUMNS = [
    'Minute', 'Added Time', 'Player', 'Team', 'xG', 'PSxG', 'Outcome', 'Distance (yd)',
    'Body Part', 'Situation', 'SCA 1 (Player)', 'SCA 1 (Action)', 'SCA 2 (Player)', 'SCA 2 (Action)',
]


def _fmt_shots_decimal(value):
    """
    Formats a Shots-tab xG/PSxG value to exactly two decimal places (e.g.
    "0.34", "1.00") for display. A genuinely missing value (None/NaN) is
    left as None rather than being coerced into a fabricated "0.00" -
    compute_combined_shots() deliberately leaves a shot's FotMob-sourced
    fields (including xG/PSxG) blank when that shot couldn't be matched to
    a FotMob shot (e.g. a shot-count mismatch leaves the extra WhoScored
    shot(s) without FotMob data), and this formatting step must preserve
    that "genuinely unknown" signal rather than overwrite it.
    """
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except TypeError:
        pass
    try:
        return f"{float(value):.2f}"
    except (TypeError, ValueError):
        return value


def fetch_shot_creating_actions(db: DB, match_id, minute_min=None, minute_max=None) -> pd.DataFrame:
    """
    The match detail view's Shots tab: reconstructs exactly the table the
    combined report's own 'Shot Creating Actions' tab shows
    (combined_report.compute_combined_shots()'s output - WhoScored's shot
    list, enriched with the SCA1/SCA2 contributing actions, plus FotMob's
    Minute/Added Time/xG/PSxG/Outcome/Situation attached to each row).

    Every match saved via publish_report() already carries this data -
    shots_df passed in there is always report['combined_shots'] - but the
    'shots' table's own fixed columns (see upsert_shots()'s docstring) only
    cover Team/Player/Minute/Added Time/Situation/Body Part/Outcome/xG/
    xGOT-or-PSxG; Distance (yd) and the four SCA1/SCA2 fields aren't among
    those fixed columns, so upsert_shots() stashes them in shots.extra_json
    instead of dropping them. This just reads that JSON back out and
    reshapes the result into the exact same column set/order the combined
    report itself used, rather than the DB's own storage shape - so this is
    a reformat of already-saved data, not a new computation, and works
    retroactively for every match saved via the combined report (no
    re-save needed).

    minute_min/minute_max: same optional effective-minute range (minute +
    added_time) as fetch_shots() - see that function's own docstring.
    """
    sql = """
        SELECT team, player, minute, added_time, situation, body_part, outcome, xg, xgot, extra_json
        FROM shots
        WHERE match_id = ?
    """
    params = [str(match_id)]
    if minute_min is not None:
        sql += " AND (minute + COALESCE(added_time, 0)) >= ?"
        params.append(minute_min)
    if minute_max is not None:
        sql += " AND (minute + COALESCE(added_time, 0)) <= ?"
        params.append(minute_max)
    cur = db.execute(sql, tuple(params))
    records = []
    for team, player, minute, added_time, situation, body_part, outcome, xg, xgot, extra_json in cur.fetchall():
        extra = json.loads(extra_json) if extra_json else {}
        records.append({
            'Minute': minute,
            'Added Time': added_time,
            'Player': player,
            'Team': team,
            'xG': _fmt_shots_decimal(xg),
            'PSxG': _fmt_shots_decimal(xgot),
            'Outcome': outcome,
            'Distance (yd)': extra.get('Distance (yd)'),
            'Body Part': body_part,
            'Situation': situation,
            'SCA 1 (Player)': extra.get('SCA1_Player'),
            'SCA 1 (Action)': extra.get('SCA1_Action'),
            'SCA 2 (Player)': extra.get('SCA2_Player'),
            'SCA 2 (Action)': extra.get('SCA2_Action'),
        })
    df = pd.DataFrame(records, columns=_COMBINED_SHOTS_DISPLAY_COLUMNS)
    if df.empty:
        return df
    # Drop xG/PSxG columns entirely when ALL values are None (WhoScored-
    # only matches have no FotMob xG data — showing columns full of dashes
    # is clutter, so remove them).
    for xg_col in ('xG', 'PSxG'):
        if xg_col in df.columns and df[xg_col].isna().all():
            df = df.drop(columns=[xg_col])
    return df.sort_values(['Team', 'Minute', 'Added Time'], na_position='first').reset_index(drop=True)


def fetch_team_shot_pairs(db: DB, team, match_id=None, competition=None,
                           minute_min=None, minute_max=None, match_ids=None) -> pd.DataFrame:
    """
    Shot Pairs tab: every distinct shot_taker -> passer combination for one
    team, either for a single match or summed across every one of that
    team's saved matches (same match_id/competition scoping as fetch_team_
    passing_pairs() above). The passer is whoever's SCA1 action was itself
    a pass - mirrors whoscored_report.compute_shot_pairs()'s own filter
    exactly (sca1_action starts with 'Pass', sca1_player not null) - and is
    reconstructed from the shots table's own extra_json rather than needing
    a dedicated pairs table of its own, the same way fetch_shot_creating_
    actions() above reconstructs the match report's SCA columns from
    already-saved data. Returns ['shot_taker', 'passer', 'count'], sorted
    by count descending. Empty DataFrame (right columns, no rows) if this
    team has no saved shot data - or no pass-assisted shots at all - for
    the given scope.

    minute_min/minute_max: same optional effective-minute range as
    fetch_shots() - passed straight through to that call, so a match's own
    Shot Pairs tab can be scoped to a slider range exactly like Shots/Pass
    Map/Touch Map.
    """
    cols = ["shot_taker", "passer", "count"]
    shots = fetch_shots(db, match_id=match_id, team=team, minute_min=minute_min, minute_max=minute_max)
    if shots.empty:
        return pd.DataFrame(columns=cols)
    if match_id is None and competition is not None:
        keep_ids = _match_ids_for_competition(db, competition)
        shots = shots[shots["match_id"].astype(str).isin(keep_ids)]
    # match_ids: optional extra scope (e.g. one season, from the Team Page).
    if match_id is None and match_ids is not None:
        shots = shots[shots["match_id"].astype(str).isin({str(m) for m in match_ids})]
    if shots.empty:
        return pd.DataFrame(columns=cols)
    records = []
    for _, r in shots.iterrows():
        extra = json.loads(r["extra_json"]) if r.get("extra_json") else {}
        sca1_player = extra.get("SCA1_Player")
        sca1_action = extra.get("SCA1_Action")
        if sca1_player and str(sca1_action).startswith("Pass"):
            records.append({"shot_taker": r["player"], "passer": sca1_player})
    if not records:
        return pd.DataFrame(columns=cols)
    out = (pd.DataFrame(records).groupby(["shot_taker", "passer"]).size()
           .reset_index(name="count")
           .sort_values("count", ascending=False)
           .reset_index(drop=True))
    return out[cols]


def fetch_season_shot_totals(db: DB, competition=None, season=None):
    """
    Season-cumulative Shots/Goals/Total xG per team, broken down by shot
    'situation' (FotMob's own vocabulary - Open Play, Set Piece, Corner,
    ... - see fotmob_report.SITUATION_DISPLAY_MAP for the raw-to-display
    name mapping used by the dashboard's Shots tab), split into 'for'
    (that team's own shots) and 'against' (shots faced FROM whichever team
    they played in each match). Powers dashboard_app.py's season-wide Shots
    tab, which shows two small leaderboard tables (For/Against) rather than
    a per-match shot log.

    competition: optional matches.competition filter (see the League
    Overview tab's league dropdown) - None (the default) includes every
    saved match regardless of competition.

    season: optional season-label filter (see _season_label()/the League
    Overview tab's season dropdown) - None (the default) includes every
    saved match regardless of season. Without this, a match from an
    entirely different season (e.g. one added years before this project's
    current data) would get silently folded into whatever season is
    currently on screen.

    'against' isn't a real column anywhere - a row in the shots table only
    knows which team took the shot, not who it was against - so this is
    derived here by joining each shot's match_id to that match's
    home_team/away_team and attributing the shot to whichever side ISN'T
    the shooting team. A shot whose own team doesn't match either the
    match's home_team or away_team (a genuine, unresolved team-name
    mismatch - see build_db_stats()'s docstring in batch_lib.py for the
    usual cause of this) can't be safely attributed to an opponent, so it's
    just dropped from the 'against' table only (still counted normally in
    'for').

    Returns (for_df, against_df), each with columns Team, Situation, Shots,
    Goals, Total xG - one row per (team, situation) combination that
    actually has at least one shot; a combination with zero shots simply
    has no row (callers should treat a missing combination as zero, not
    error). Situation is the RAW FotMob value (e.g. 'RegularPlay') -
    dashboard_app.py handles converting that to a friendly display label.
    """
    cols = ["Team", "Situation", "Shots", "Goals", "Total xG"]
    shots = fetch_shots(db)
    if shots.empty:
        return pd.DataFrame(columns=cols), pd.DataFrame(columns=cols)

    shots = shots.copy()
    # Some shots saved before upsert_shots() sanitized this already have the
    # literal string 'NaN' stored in the situation column (Postgres's own
    # text rendering of a stray float NaN that slipped through on insert -
    # see upsert_shots()'s docstring/comment) rather than a real NULL, so a
    # plain fillna() alone won't catch it - fold it into "Unknown" too.
    shots["situation"] = shots["situation"].replace(
        {"NaN": "Unknown", "nan": "Unknown", "": "Unknown"}
    )
    shots["situation"] = shots["situation"].fillna("Unknown")

    matches = fetch_matches(db)[["match_id", "home_team", "away_team", "competition", "match_date"]]
    if competition is not None:
        matches = matches[matches["competition"] == competition]
    if season is not None:
        matches = matches[matches["match_date"].apply(_season_label) == season]
    # Inner join (rather than the previous left join against every match)
    # so a competition filter actually drops shots from other competitions'
    # matches, not just leaves their home_team/away_team blank - every real
    # shot's match_id has a matching row in the (possibly filtered) matches
    # table, so this changes nothing when competition=None.
    merged = shots.merge(matches, on="match_id", how="inner")

    def _agg(df, team_col):
        if df.empty:
            return pd.DataFrame(columns=cols)
        out = (df.groupby([team_col, "situation"])
                 .agg(Shots=("id", "size"),
                      Goals=("outcome", lambda s: int((s == "Goal").sum())),
                      **{"Total xG": ("xg", "sum")})
                 .reset_index()
                 .rename(columns={team_col: "Team", "situation": "Situation"}))
        out["Total xG"] = out["Total xG"].round(2)
        return out[cols]

    for_df = _agg(merged, "team")

    def _opponent(r):
        if r["team"] == r["home_team"]:
            return r["away_team"]
        if r["team"] == r["away_team"]:
            return r["home_team"]
        return None  # unresolved team-name mismatch - can't attribute safely

    against_raw = merged.copy()
    against_raw["opponent"] = against_raw.apply(_opponent, axis=1)
    against_raw = against_raw.dropna(subset=["opponent"])
    against_df = _agg(against_raw, "opponent")

    return for_df, against_df


def fetch_season_corners(db: DB, competition=None, season=None):
    """
    Season-cumulative corner kicks taken per team, read from team_match_stats
    .extra_json's 'fm_totals' namespace ('Corners' key — FotMob's own
    already-team-level figure, same source as the match detail view's Team
    Totals table).

    Returns (for_df, against_df), each with columns [Team, Corners]:
      - for_df:     total corners taken BY each team
      - against_df: total corners faced (i.e. taken by the opponent)
    """
    valid_ids = _match_ids_for_competition(db, competition, season)

    matches = fetch_matches(db)
    if matches.empty:
        empty = pd.DataFrame(columns=["Team", "Corners"])
        return empty, empty.copy()

    match_lookup = {}
    for _, row in matches.iterrows():
        match_lookup[str(row["match_id"])] = (row["home_team"], row["away_team"])

    for_totals = {}    # team -> total corners taken
    against_totals = {}  # team -> total corners faced

    cur = db.execute("SELECT match_id, team, extra_json FROM team_match_stats")
    for match_id, team, extra_json in cur.fetchall():
        mid = str(match_id)
        if valid_ids is not None and mid not in valid_ids:
            continue
        extra = json.loads(extra_json) if extra_json else {}
        fm = extra.get("fm_totals")
        if not fm:
            continue
        corners_val = fm.get("Corners")
        if corners_val is None:
            continue
        try:
            corners = int(float(corners_val))
        except (TypeError, ValueError):
            continue

        for_totals[team] = for_totals.get(team, 0) + corners

        # Attribute to opponent for the 'against' table
        home, away = match_lookup.get(mid, (None, None))
        if team == home and away:
            against_totals[away] = against_totals.get(away, 0) + corners
        elif team == away and home:
            against_totals[home] = against_totals.get(home, 0) + corners

    for_df = pd.DataFrame([
        {"Team": t, "Corners": c} for t, c in for_totals.items()
    ]) if for_totals else pd.DataFrame(columns=["Team", "Corners"])

    against_df = pd.DataFrame([
        {"Team": t, "Corners": c} for t, c in against_totals.items()
    ]) if against_totals else pd.DataFrame(columns=["Team", "Corners"])

    return for_df, against_df


def fetch_passes(db: DB, match_id=None, passer=None, receiver=None, completed_only=False,
                  team=None, minute_min=None, minute_max=None) -> pd.DataFrame:
    """
    Passes for one match (pass a match_id), or across EVERY published match
    (leave match_id=None) for a season-long Pass Map/Passes Received map -
    optionally filtered down to one passer (Pass Map) or one receiver
    (Passes Received map), and optionally to one team (mostly useful
    alongside match_id=None, since a player who's transferred mid-season
    would otherwise mix passes from two different teams into one map).
    Column names come back as end_x/end_y (the DB's column names) rather
    than endX/endY (whoscored_report.py's own dataframe convention) -
    dashboard_app.py renames them back before handing the result to
    pitch_viz.plot_pass_map(), which expects the endX/endY spelling.

    minute_min/minute_max: optional inclusive range on the passes table's
    own plain 'minute' column - unlike fetch_shots()'s effective-minute
    combo, passes have no separate stoppage-time field to add in (WhoScored's
    own clock already folds stoppage time into 'minute' directly). None
    (the default) for either bound leaves that side unrestricted, same "no
    filter" convention as fetch_shots().
    """
    sql = "SELECT * FROM passes WHERE 1=1"
    params = []
    if match_id is not None:
        sql += " AND match_id = ?"
        params.append(str(match_id))
    if team is not None:
        sql += " AND team = ?"
        params.append(team)
    if passer is not None:
        sql += " AND passer = ?"
        params.append(passer)
    if receiver is not None:
        sql += " AND receiver = ?"
        params.append(receiver)
    if completed_only:
        sql += " AND completed = 1"
    if minute_min is not None:
        sql += " AND minute >= ?"
        params.append(minute_min)
    if minute_max is not None:
        sql += " AND minute <= ?"
        params.append(minute_max)
    cur = db.execute(sql, tuple(params))
    cols = [d[0] for d in cur.description]
    df = pd.DataFrame(cur.fetchall(), columns=cols)
    if not df.empty:
        df["completed"] = df["completed"].astype(bool)
        df["is_progressive"] = df["is_progressive"].astype(bool)
        df["is_key_pass"] = df["is_key_pass"].astype(bool)
        # Some passes saved before upsert_passes() sanitized this have the
        # literal string 'NaN' stored in receiver (Postgres's own text
        # rendering of a stray float NaN from _pass_receiver_map()'s
        # next-event heuristic finding no receiver - see upsert_passes()'s
        # comment) rather than a real NULL. dashboard_app.py's player
        # dropdowns already .dropna() this column, so turning it into a
        # real null here is enough to make it disappear as a "player".
        df["receiver"] = df["receiver"].replace({"NaN": None, "nan": None, "": None})
    return df


def fetch_carries(db: DB, match_id=None, player=None, team=None,
                   minute_min=None, minute_max=None) -> pd.DataFrame:
    """
    Carries for one match (pass a match_id), or across every published match
    (leave match_id=None) for a season-long Carries Map - optionally filtered
    to one player and/or one team. Column names come back as end_x/end_y (the
    DB's column names) - callers rename to endX/endY before handing off to
    pitch_viz.plot_carry_map().
    """
    sql = "SELECT * FROM carries WHERE 1=1"
    params = []
    if match_id is not None:
        sql += " AND match_id = ?"
        params.append(str(match_id))
    if team is not None:
        sql += " AND team = ?"
        params.append(team)
    if player is not None:
        sql += " AND player = ?"
        params.append(player)
    if minute_min is not None:
        sql += " AND cumulative_mins >= ?"
        params.append(minute_min)
    if minute_max is not None:
        sql += " AND cumulative_mins <= ?"
        params.append(minute_max)
    cur = db.execute(sql, tuple(params))
    cols = [d[0] for d in cur.description]
    df = pd.DataFrame(cur.fetchall(), columns=cols)
    if not df.empty:
        df["is_progressive"] = df["is_progressive"].astype(bool)
        df["into_final_third"] = df["into_final_third"].astype(bool)
        df["into_box"] = df["into_box"].astype(bool)
    return df


def fetch_team_passing_pairs(db: DB, team, match_id=None, competition=None,
                              minute_min=None, minute_max=None, match_ids=None) -> pd.DataFrame:
    """
    Passing Pairs tab: every distinct passer -> receiver combination
    (completed passes only) for one team, either for a single match
    (match_id given) or summed across every one of that team's saved
    matches (match_id=None, optionally scoped to one competition first via
    _match_ids_for_competition() - the same filter the League Overview/Team
    Page tables already use). Reuses fetch_passes() - the Pass Map/Passes
    Received tabs' own source, same 'passes' table - rather than a
    dedicated pairs table: this is exactly the same completed-passes/
    receiver-not-null rule whoscored_report.compute_passing_pairs() applies
    at scrape time, just re-aggregated from the saved per-event rows so a
    season total doesn't need re-parsing raw match events. Returns
    ['passer', 'receiver', 'count'], sorted by count descending. Empty
    DataFrame (right columns, no rows) if this team has no saved pass data
    for the given scope.

    minute_min/minute_max: same optional range as fetch_passes() - passed
    straight through, so a match's own Pass Pairs tab can be scoped to a
    slider range exactly like Pass Map/Passes Received/Touch Map.
    """
    cols = ["passer", "receiver", "count"]
    passes = fetch_passes(db, match_id=match_id, team=team, completed_only=True,
                           minute_min=minute_min, minute_max=minute_max)
    if passes.empty:
        return pd.DataFrame(columns=cols)
    if match_id is None and competition is not None:
        keep_ids = _match_ids_for_competition(db, competition)
        passes = passes[passes["match_id"].astype(str).isin(keep_ids)]
    # match_ids: optional extra scope (e.g. one season, from the Team Page).
    if match_id is None and match_ids is not None:
        passes = passes[passes["match_id"].astype(str).isin({str(m) for m in match_ids})]
    passes = passes.dropna(subset=["receiver"])
    if passes.empty:
        return pd.DataFrame(columns=cols)
    out = (passes.groupby(["passer", "receiver"]).size()
           .reset_index(name="count")
           .sort_values("count", ascending=False)
           .reset_index(drop=True))
    return out[cols]


def fetch_touches(db: DB, match_id=None, player=None, team=None,
                   minute_min=None, minute_max=None) -> pd.DataFrame:
    """
    Touches for one match (pass a match_id), or across EVERY published match
    (leave match_id=None) for a season-long touch heat map - optionally
    filtered to one player and/or one team (same transfer-mid-season
    reasoning as fetch_passes()'s team filter).

    minute_min/minute_max: same optional plain-'minute' range as
    fetch_passes() (touches have no separate stoppage-time field either) -
    None for either bound leaves that side unrestricted.
    """
    sql = "SELECT * FROM touches WHERE 1=1"
    params = []
    if match_id is not None:
        sql += " AND match_id = ?"
        params.append(str(match_id))
    if team is not None:
        sql += " AND team = ?"
        params.append(team)
    if player is not None:
        sql += " AND player = ?"
        params.append(player)
    if minute_min is not None:
        sql += " AND minute >= ?"
        params.append(minute_min)
    if minute_max is not None:
        sql += " AND minute <= ?"
        params.append(minute_max)
    cur = db.execute(sql, tuple(params))
    cols = [d[0] for d in cur.description]
    return pd.DataFrame(cur.fetchall(), columns=cols)


# ============================================================
# Season-cumulative TEAM totals (dashboard_app.py's default "Team Totals" tab)
# ============================================================
def fetch_league_table(db: DB, competition=None, season=None,
                       start_date=None, end_date=None) -> pd.DataFrame:
    """
    Season standings: one row per team, with the standard league table
    columns (Played, W, D, L, GF, GA, GD, Points) plus this project's own
    xG/xGA/xGD, all built from team_match_stats' 'fm_totals' (Goals, Total
    xG) - the same source fetch_fixtures() already reads Score/xG from, so
    it inherits that function's team-name reconciliation (see
    build_db_stats()'s docstring in batch_lib.py) automatically, since
    matches.home_team/away_team and team_match_stats' team keys are already
    one consistent (WhoScored's) name per team.

    competition: optional matches.competition filter (see the League
    Overview tab's league dropdown) - None (the default) includes every
    saved match regardless of competition, same as before this parameter
    existed.

    season: optional season-label filter (see _season_label()/the League
    Overview tab's season dropdown) - None (the default) includes every
    saved match regardless of season. Without this, a match saved from a
    different season entirely (e.g. one added years before this project's
    current data) would get counted into the CURRENT season's standings,
    which is exactly the bug this parameter fixes - a league table is
    meant to be one season's worth of results, not every match ever saved.

    A match missing Goals for EITHER side (neither fm_totals nor ws_totals
    has it, or a genuinely unresolved team-name mismatch) is skipped
    entirely rather than counted as a 0-0 draw or a partial result - an
    incomplete match should reduce both teams' Played count implicitly (by
    not counting it), not silently corrupt their record. xG/xGA/xGD are
    None for teams whose matches have no FotMob data (pre-2020-21 seasons
    with WhoScored data only).

    Sorted by Points, then Goal Difference, then Goals For, all descending -
    the standard football league table tiebreaker order.
    """
    cols = ["Team", "Played", "W", "D", "L", "GF", "GA", "GD", "Points", "xG", "xGA", "xGD"]
    matches = fetch_matches(db)
    if matches.empty:
        return pd.DataFrame(columns=cols)
    if competition is not None:
        matches = matches[matches["competition"] == competition]
        if matches.empty:
            return pd.DataFrame(columns=cols)
    if season is not None:
        matches = matches[matches["match_date"].apply(_season_label) == season]
        if matches.empty:
            return pd.DataFrame(columns=cols)
    # start_date/end_date: optional inclusive date range (date objects or
    # 'YYYY-MM-DD' strings) - the League Overview's Form Table.
    if start_date is not None or end_date is not None:
        day = matches["match_date"].astype(str).str[:10]
        if start_date is not None:
            matches = matches[day >= str(start_date)[:10]]
            day = day[matches.index]
        if end_date is not None:
            matches = matches[day <= str(end_date)[:10]]
        if matches.empty:
            return pd.DataFrame(columns=cols)

    extras_by_match = _load_team_extras(db)

    stats = {}

    def _team_row(team):
        return stats.setdefault(team, {"Played": 0, "W": 0, "D": 0, "L": 0,
                                        "GF": 0, "GA": 0, "xG": 0.0, "xGA": 0.0, "xGN": 0})

    for _, m in matches.iterrows():
        match_extras = extras_by_match.get(m["match_id"], {})
        home_merged = _team_match_totals(match_extras.get(m["home_team"], {}))
        away_merged = _team_match_totals(match_extras.get(m["away_team"], {}))
        home_goals, away_goals = home_merged["Goals"], away_merged["Goals"]
        if home_goals is None or away_goals is None:
            continue  # incomplete data for this match - don't guess, just skip it

        home_row = _team_row(m["home_team"])
        away_row = _team_row(m["away_team"])
        home_row["Played"] += 1
        away_row["Played"] += 1
        home_row["GF"] += home_goals
        home_row["GA"] += away_goals
        away_row["GF"] += away_goals
        away_row["GA"] += home_goals
        home_xg = home_merged["Total xG"]
        away_xg = away_merged["Total xG"]
        home_row["xG"] += home_xg or 0.0
        home_row["xGA"] += away_xg or 0.0
        away_row["xG"] += away_xg or 0.0
        away_row["xGA"] += home_xg or 0.0
        if home_xg is not None:
            home_row["xGN"] += 1
        if away_xg is not None:
            away_row["xGN"] += 1

        if home_goals > away_goals:
            home_row["W"] += 1
            away_row["L"] += 1
        elif home_goals < away_goals:
            away_row["W"] += 1
            home_row["L"] += 1
        else:
            home_row["D"] += 1
            away_row["D"] += 1

    records = []
    for team, s in stats.items():
        gd = s["GF"] - s["GA"]
        points = s["W"] * 3 + s["D"]
        has_xg = s["xGN"] > 0
        records.append({
            "Team": team, "Played": s["Played"], "W": s["W"], "D": s["D"], "L": s["L"],
            "GF": s["GF"], "GA": s["GA"], "GD": gd, "Points": points,
            "xG": round(s["xG"], 2) if has_xg else None,
            "xGA": round(s["xGA"], 2) if has_xg else None,
            "xGD": round(s["xG"] - s["xGA"], 2) if has_xg else None,
        })
    df = pd.DataFrame(records, columns=cols)
    return df.sort_values(["Points", "GD", "GF"], ascending=False).reset_index(drop=True)


def ordinal(n):
    """1 -> '1st', 2 -> '2nd', 3 -> '3rd', 4 -> '4th', 11/12/13 -> '11th'/
    '12th'/'13th' (the standard English-ordinal exception for the teens),
    21 -> '21st', etc. Returns '-' for None (a rank that couldn't be
    computed - see fetch_team_page_stats()'s docstring)."""
    if n is None:
        return "-"
    n = int(n)
    if 11 <= (n % 100) <= 13:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def fetch_available_seasons(db: DB, team=None) -> list:
    """
    Every season label (see _season_label()) with at least one saved match,
    most recent first - backs the Team Page's season dropdown, the League
    Overview tab's season dropdown, and the Player Stats tab's season
    dropdown.

    Any season in _HIDDEN_SEASONS is left out of this list UNLESS team is
    some spelling of Manchester United (see _is_man_utd()) - per request,
    those seasons should only ever be visible/selectable on the Man Utd
    Team Page, nowhere else. team is None (the default) for every caller
    except _render_team_page() (which passes whichever team's page is
    being viewed), so League Overview/Player Stats - which have no single
    "current team" to check - always get the hidden-seasons-excluded list,
    and every OTHER team's own Team Page does too (only a Man Utd page
    passes a team that makes _is_man_utd() true).
    """
    matches = fetch_matches(db)
    if matches.empty:
        return []
    seasons = matches["match_date"].apply(_season_label).dropna().unique().tolist()
    if not _is_man_utd(team):
        seasons = [s for s in seasons if s not in _HIDDEN_SEASONS]
    return sorted(seasons, reverse=True)


def fetch_available_competitions(db: DB) -> list:
    """
    Every distinct matches.competition value with at least one saved match,
    alphabetically - backs the League Overview tab's league dropdown (see
    dashboard_app.py). Just one entry today ('Premier League' - the free-
    text value the 'Save to Database' form defaults to), but the dropdown
    and every season-cumulative fetch function it feeds (fetch_league_
    table(), fetch_season_shot_totals(), etc. - all take an optional
    competition= filter now) are wired up so a second competition needs no
    further code changes later, just matches saved under a different
    Competition value.
    """
    matches = fetch_matches(db)
    if matches.empty:
        return []
    return sorted(matches["competition"].dropna().unique().tolist())


def _match_ids_for_competition(db: DB, competition, season=None) -> set:
    """
    The set of match_id strings belonging to one matches.competition value
    (exact string match) AND/OR one season label (see _season_label()) -
    shared plumbing for scoping any season-cumulative fetch function
    (League Table, Team Stats' category tables) to one league and/or one
    season via the League Overview tab's dropdowns. Returns None (meaning
    "no filter, include every match") only when BOTH competition and
    season are None - every caller below treats that as leave-everything-
    in, so the original all-matches behavior is preserved exactly for any
    caller that doesn't pass season (added after competition already
    existed here - a match from an entirely different season, e.g. one
    added years before this project's current data, would otherwise get
    silently counted into whatever's currently on screen, which is exactly
    the bug this season= parameter fixes).
    """
    if competition is None and season is None:
        return None
    matches = fetch_matches(db)
    if matches.empty:
        return set()
    scoped = matches
    if competition is not None:
        scoped = scoped[scoped["competition"] == competition]
    if season is not None:
        scoped = scoped[scoped["match_date"].apply(_season_label) == season]
    return set(scoped["match_id"].astype(str))


def fetch_teams_for_competition(db: DB, competition=None) -> list:
    """
    Every team (home or away side) with at least one saved match in this
    competition, alphabetically - backs the Pass Pairs/Shot Pairs tabs'
    League -> Team dropdown cascade. competition=None returns every team
    with any saved match at all, same all-inclusive convention as
    _match_ids_for_competition(None).
    """
    matches = fetch_matches(db)
    if matches.empty:
        return []
    if competition is not None:
        matches = matches[matches["competition"] == competition]
    teams = set(matches["home_team"].dropna()) | set(matches["away_team"].dropna())
    return sorted(teams)


def fetch_team_matches_for_competition(db: DB, team, competition=None) -> pd.DataFrame:
    """
    Every saved match (match_id, home_team, away_team, match_date, ...)
    involving this team in this competition, sorted chronologically -
    backs the Pass Pairs/Shot Pairs tabs' own match dropdown (the "all that
    player's matches" picker), alongside a separate "Full Season" option
    the dashboard adds itself. Not season-scoped on top of competition -
    this project only has one season of saved data so far (see fetch_
    available_seasons()'s docstring), so competition alone is enough to
    disambiguate; a second season would need this to grow a season=
    parameter the same way fetch_team_match_log() already has one.
    """
    matches = fetch_matches(db)
    if matches.empty:
        return matches
    if competition is not None:
        matches = matches[matches["competition"] == competition]
    matches = matches[(matches["home_team"] == team) | (matches["away_team"] == team)]
    return matches.sort_values("match_date").reset_index(drop=True)


def _build_team_season_table(db: DB, season, competition) -> pd.DataFrame:
    """
    One row per team playing in this exact (season, competition) - the
    superset of stats the Team Page needs to show ONE of these teams plus
    rank it against the rest: overall/home/away W-D-L-Points, goals for/
    against, and the 5 headline subheading stats (Avg Possession, Shots,
    xG, Shots Against, xGA - all as per-game averages). Same skip-if-
    incomplete convention as fetch_league_table() (a match missing either
    side's fm_totals.Goals is left out entirely, rather than guessed at).

    Scoped to one competition (not just one season) because a team can play
    in more than one competition (league + cup) in the same season - mixing
    those into one table would rank a team against opponents it isn't
    really competing against for the league table's own purposes. See
    fetch_team_page_stats() for how a team's own primary competition this
    season is chosen.
    """
    cols = ["Team", "Played", "W", "D", "L", "GF", "GA", "GD", "Points", "PPG",
            "GF_PG", "GA_PG", "HPlayed", "HW", "HD", "HL", "HPoints",
            "APlayed", "AW", "AD", "AL", "APoints",
            "Possession", "Shots_PG", "ShotsA_PG", "xG_PG", "xGA_PG"]
    matches = fetch_matches(db)
    if matches.empty:
        return pd.DataFrame(columns=cols)
    matches = matches.copy()
    matches["season"] = matches["match_date"].apply(_season_label)
    scoped = matches[(matches["season"] == season) & (matches["competition"] == competition)]
    if scoped.empty:
        return pd.DataFrame(columns=cols)

    extras_by_match = _load_team_extras(db)

    stats = {}

    def _row(team):
        return stats.setdefault(team, {
            "Played": 0, "W": 0, "D": 0, "L": 0, "GF": 0, "GA": 0,
            "HPlayed": 0, "HW": 0, "HD": 0, "HL": 0,
            "APlayed": 0, "AW": 0, "AD": 0, "AL": 0,
            "xG": 0.0, "xGA": 0.0, "xGN": 0, "Shots": 0, "ShotsA": 0,
            "PossessionSum": 0.0, "PossessionN": 0,
        })

    for _, m in scoped.iterrows():
        match_extras = extras_by_match.get(m["match_id"], {})
        home_merged = _team_match_totals(match_extras.get(m["home_team"], {}))
        away_merged = _team_match_totals(match_extras.get(m["away_team"], {}))
        home_goals, away_goals = home_merged["Goals"], away_merged["Goals"]
        if home_goals is None or away_goals is None:
            continue  # incomplete data for this match - don't guess, just skip it

        home_row, away_row = _row(m["home_team"]), _row(m["away_team"])
        home_row["Played"] += 1
        away_row["Played"] += 1
        home_row["HPlayed"] += 1
        away_row["APlayed"] += 1
        home_row["GF"] += home_goals
        home_row["GA"] += away_goals
        away_row["GF"] += away_goals
        away_row["GA"] += home_goals
        home_xg = home_merged["Total xG"]
        away_xg = away_merged["Total xG"]
        home_row["xG"] += home_xg or 0.0
        home_row["xGA"] += away_xg or 0.0
        away_row["xG"] += away_xg or 0.0
        away_row["xGA"] += home_xg or 0.0
        if home_xg is not None:
            home_row["xGN"] += 1
        if away_xg is not None:
            away_row["xGN"] += 1
        home_row["Shots"] += home_merged["Shots"] or 0
        home_row["ShotsA"] += away_merged["Shots"] or 0
        away_row["Shots"] += away_merged["Shots"] or 0
        away_row["ShotsA"] += home_merged["Shots"] or 0

        home_poss, away_poss = home_merged["Ball possession"], away_merged["Ball possession"]
        if home_poss is not None:
            home_row["PossessionSum"] += float(home_poss)
            home_row["PossessionN"] += 1
        if away_poss is not None:
            away_row["PossessionSum"] += float(away_poss)
            away_row["PossessionN"] += 1

        if home_goals > away_goals:
            home_row["W"] += 1
            home_row["HW"] += 1
            away_row["L"] += 1
            away_row["AL"] += 1
        elif home_goals < away_goals:
            away_row["W"] += 1
            away_row["AW"] += 1
            home_row["L"] += 1
            home_row["HL"] += 1
        else:
            home_row["D"] += 1
            home_row["HD"] += 1
            away_row["D"] += 1
            away_row["AD"] += 1

    records = []
    for team, s in stats.items():
        played = s["Played"] or 0
        points = s["W"] * 3 + s["D"]
        records.append({
            "Team": team, "Played": played, "W": s["W"], "D": s["D"], "L": s["L"],
            "GF": s["GF"], "GA": s["GA"], "GD": s["GF"] - s["GA"], "Points": points,
            "PPG": round(points / played, 2) if played else 0.0,
            "GF_PG": round(s["GF"] / played, 2) if played else 0.0,
            "GA_PG": round(s["GA"] / played, 2) if played else 0.0,
            "HPlayed": s["HPlayed"], "HW": s["HW"], "HD": s["HD"], "HL": s["HL"],
            "HPoints": s["HW"] * 3 + s["HD"],
            "APlayed": s["APlayed"], "AW": s["AW"], "AD": s["AD"], "AL": s["AL"],
            "APoints": s["AW"] * 3 + s["AD"],
            "Possession": (round(s["PossessionSum"] / s["PossessionN"], 1)
                            if s["PossessionN"] else None),
            "Shots_PG": round(s["Shots"] / played, 2) if played else 0.0,
            "ShotsA_PG": round(s["ShotsA"] / played, 2) if played else 0.0,
            "xG_PG": round(s["xG"] / played, 2) if played and s["xGN"] else None,
            "xGA_PG": round(s["xGA"] / played, 2) if played and s["xGN"] else None,
        })
    return pd.DataFrame(records, columns=cols)


def fetch_team_page_stats(db: DB, team, season=None) -> dict:
    """
    Everything the Team Page needs for one team/season: overall/home/away
    record + points, goals for/against (with per-game rates), league rank,
    and the 5 headline stats (Avg Possession, Shots, xG, Shots Against,
    xGA - all per-game) each with this team's rank among every OTHER team
    in the same competition this season (Possession/Shots/xG ranked highest-
    first, Shots Against/xGA ranked lowest-first - allowing fewer shots/xG
    against is the good direction there).

    season defaults to this team's own most recent season if not given.
    This team's "competition" for ranking purposes is whichever competition
    value is most common across its matches this season (the main league,
    for a team that's also played the odd cup match this season) - see
    _build_team_season_table()'s docstring for why ranking needs to be
    scoped to one competition, not just one season.

    Returns None if this team has no saved matches at all for the resolved
    season (an unknown team, or a season with no data yet). A rank that
    couldn't be computed (this team has no value for that stat at all - an
    old-enough gap in saved data) comes back as None in the '..._rank'
    fields - callers should show '-' rather than a fabricated rank.
    """
    matches = fetch_matches(db)
    if matches.empty:
        return None
    matches = matches.copy()
    matches["season"] = matches["match_date"].apply(_season_label)
    team_matches = matches[(matches["home_team"] == team) | (matches["away_team"] == team)]
    if team_matches.empty:
        return None

    if season is None:
        available = sorted(team_matches["season"].dropna().unique(), reverse=True)
        if not available:
            return None
        season = available[0]
    team_matches = team_matches[team_matches["season"] == season]
    if team_matches.empty:
        return None

    competition_counts = team_matches["competition"].dropna()
    if competition_counts.empty:
        return None
    competition = competition_counts.mode().iloc[0]

    table = _build_team_season_table(db, season, competition)
    if table.empty or team not in table["Team"].values:
        return None

    table = table.sort_values(["Points", "GD", "GF"], ascending=False).reset_index(drop=True)
    league_rank = int(table.index[table["Team"] == team][0]) + 1
    row = table[table["Team"] == team].iloc[0]

    def _rank_of(col, ascending):
        if pd.isna(row[col]):
            return None
        ranked = table[col].rank(method="min", ascending=ascending)
        return int(ranked[table["Team"] == team].iloc[0])

    return {
        "season": season,
        "team": team,
        "competition": competition,
        "n_teams": len(table),
        "played": int(row["Played"]), "w": int(row["W"]), "d": int(row["D"]), "l": int(row["L"]),
        "points": int(row["Points"]), "ppg": row["PPG"], "league_rank": league_rank,
        "home": {"played": int(row["HPlayed"]), "w": int(row["HW"]), "d": int(row["HD"]),
                 "l": int(row["HL"]), "points": int(row["HPoints"])},
        "away": {"played": int(row["APlayed"]), "w": int(row["AW"]), "d": int(row["AD"]),
                 "l": int(row["AL"]), "points": int(row["APoints"])},
        "goals_for": int(row["GF"]), "goals_for_pg": row["GF_PG"],
        "goals_against": int(row["GA"]), "goals_against_pg": row["GA_PG"],
        "possession": row["Possession"], "possession_rank": _rank_of("Possession", ascending=False),
        "shots_pg": row["Shots_PG"], "shots_rank": _rank_of("Shots_PG", ascending=False),
        "xg_pg": row["xG_PG"], "xg_rank": _rank_of("xG_PG", ascending=False),
        "shots_against_pg": row["ShotsA_PG"],
        "shots_against_rank": _rank_of("ShotsA_PG", ascending=True),
        "xga_pg": row["xGA_PG"], "xga_rank": _rank_of("xGA_PG", ascending=True),
    }


# Yellow/Red Cards - their own 'fm_cards' namespace (fotmob_report.
# extract_player_cards(), read from matchFacts.events rather than
# playerStats like every _SCORING_STATS_COLUMNS field) - kept as a separate
# list rather than folded into _SCORING_STATS_COLUMNS since that constant
# also backs the per-match Scoring Stats category table on the match detail
# view (fetch_player_scoring_stats()), which was NOT asked to grow these
# columns - only this season-cumulative Team Page table was.
_CARD_COLUMNS = ["Yellow Cards", "Red Cards"]

# The 6 stats fetch_team_season_scoring_stats() also shows as a Per-90 rate,
# in the exact order requested. Each name here must be a key already
# present in that function's per-player totals dict (i.e. in
# _SCORING_STATS_COLUMNS) - "SCA" is the only one of these NOT sourced from
# 'fm_scoring' itself (it's summed in alongside the fm_scoring columns from
# 'ws_passing' instead - see _fetch_player_namespaces()'s docstring), which
# still works fine since the totals dict doesn't care which namespace a
# number originally came from.
_PER90_STATS = ["Goals", "Assists", "NPxG", "xA", "SCA"]


def _per90(stat_total, minutes_total):
    """
    (stat / Minutes Played) * 90, rounded to 2 decimals - the standard
    "rate as if they'd played a full 90" normalization. Returns '-' (same
    convention as this table's own Age column) rather than dividing by
    zero for a player with 0 total minutes (an unused substitute who's
    only ever been an unused sub) - a per-90 RATE is genuinely undefined
    there, not zero.
    """
    if not minutes_total or minutes_total <= 0:
        return "-"
    return round(stat_total / minutes_total * 90, 2)


def fetch_team_competitions(db: DB, team, season) -> list:
    """
    Every distinct matches.competition value this team has at least one
    saved match in for this season, sorted alphabetically - e.g.
    ['Premier League'] today, or ['Champions League', 'Premier League']
    once this team's first Champions League match gets saved.

    Powers the Team Page's Competition dropdown (see dashboard_app.
    _render_team_page()): that dropdown only appears at all when this
    returns more than one value - a team with just the one competition (the
    normal case today) shows every table scoped to it with no dropdown to
    choose from in the first place, so there's nothing to switch between.
    When the dropdown IS shown, 'Premier League' is preferred as the
    default selection if present, per request - this function itself makes
    no such preference, it's purely "what's available", ordering aside.

    Returns an empty list (not an error) for a team with no saved matches
    at all this season - callers should treat that the same as "only one
    (unknown) competition", i.e. no dropdown, no explicit filter.
    """
    matches = fetch_matches(db)
    if matches.empty:
        return []
    matches = matches.copy()
    matches["season"] = matches["match_date"].apply(_season_label)
    team_matches = matches[
        ((matches["home_team"] == team) | (matches["away_team"] == team))
        & (matches["season"] == season)
    ]
    return sorted(team_matches["competition"].dropna().unique().tolist())


def fetch_team_season_scoring_stats(db: DB, team, season, competition=None) -> pd.DataFrame:
    """
    Season-cumulative version of the match report's own Scoring Stats
    category table (see fetch_player_scoring_stats()) for the Team Page:
    every player who's appeared for this team in this season, with their
    Goals/Assists/Shots/SCA/NPxG/PS-xG/xA/PK/PK Attempted/Sprints/Minutes
    (FotMob's own 'Minutes Played', relabeled 'Minutes' here per request)
    SUMMED across every one of this team's matches this season, rather than
    shown for just one match - plus three columns the match report doesn't
    have at all: Age, Appearances, Starts (in that order, right after
    Player - Age specifically per request; Appearances/Starts because they
    only make sense season-wide, not per-match). Column labels otherwise
    match the match report's own exactly (no 'Total ...' relabeling) even
    though every number here is a season sum. Only counts what this player
    did while playing for THIS team - a mid-season transfer's stats at
    their previous club aren't included.

    Also carries a 'Position' column (GK/DEF/MID/FWD), inserted right
    after 'Player' - same season-wide mode-of-per-match-readings treatment
    as _fetch_team_season_category_table()'s own Position column (see
    _season_mode_position()); '-' for the Team Total row and for any
    player with no fm_position reading at all this season.

    Three column GROUPS, per request - purely a display concern (this
    function just returns one flat DataFrame; dashboard_app._render_
    grouped_stats_table() is what actually draws the merged group-header
    row above them):
      - Playing Time: Appearances, Starts, Minutes.
      - Totals: Goals through Red Cards (everything summed as a plain
        running total across the season - Yellow Cards/Red Cards summed
        the exact same simple way as Goals/Shots/etc, just from a
        different source namespace - see _CARD_COLUMNS above).
      - Per 90: Goals/Assists/Shots/NPxG/xA/SCA, each recomputed as
        (season total / season Minutes) * 90 - see _per90() above. These
        columns intentionally reuse the SAME display labels as their
        Totals-block counterparts (e.g. two separate "Goals" columns) -
        standard practice on stats sites (FBref etc.) for a totals-vs-per90
        pair, and disambiguated by which group header they sit under
        rather than by the column label itself. Internally these are kept
        as distinctly-named columns ('Goals (Per 90)', etc.) since a plain
        DataFrame/dict can't hold two columns with the identical name -
        dashboard_app._render_grouped_stats_table() strips the ' (Per 90)'
        suffix back off before display.

    Age is fundamentally different from every summed column here - FotMob
    only ever reports "this player's age AS OF this match's date", never a
    real birthdate (see fotmob_report.extract_player_age_and_start()), so
    it can't be summed/averaged the way Goals or Minutes can, and it WOULD
    silently increment mid-season if simply re-read from each new match
    (a real birthday can fall between two of this team's matches). Per
    request that this column "shouldn't change during the season", this
    uses whichever of this team's saved matches is EARLIEST in the season
    for a given player and freezes that reading for the rest of the season,
    regardless of how many later matches get saved afterward - the first
    real match of a season and "the first day of the season" are close
    enough in practice that this is normally exact, and it's guaranteed
    stable either way. Appearances counts matches with Minutes Played > 0
    (the standard definition - being an unused substitute doesn't count);
    Starts counts matches FotMob's own lineup marked this player as part of
    the starting XI (fm_lineup's 'Started' flag) regardless of how long
    they were on the pitch. 'Team Total' sums Appearances/Starts/every
    other Totals-block column the same way the match report's own Team
    Total row does; Age has no sensible team total, so it shows '-' there,
    same as every individual player row with no Age reading at all. The
    Team Total row's OWN Per-90 figures are recomputed from the team's
    SUMMED totals (its own summed Goals / its own summed Minutes * 90),
    never by averaging each player's individual per-90 rate - same
    "recompute the rate from summed raw counts, don't average rates"
    principle as fetch_season_passing_totals()'s Pass Completion %, which
    avoids wrongly weighting a 5-minute cameo's rate the same as a full 90.

    A match missing 'fm_scoring'/'ws_passing'/'fm_lineup'/'fm_cards'
    entirely (an older save from before those namespaces existed) simply
    doesn't contribute to that player's numbers for that match - there's no
    clean per-cell way to flag "an early match's data is missing from this
    total" the way a single match's '-' convention works, so every summed
    number here is always a real (if potentially undercounted for very old
    data) total, never '-'. (Yellow Cards/Red Cards specifically default to
    0 for a match with no fm_cards namespace, exactly like a match where a
    player genuinely wasn't carded - there's no way to tell those two cases
    apart from this data alone.)

    Sorted by Minutes, descending (most-used players first). Returns an
    empty DataFrame if this team has no matches saved for this season.

    competition: optional matches.competition filter - e.g. 'Premier
    League' vs 'Champions League', see fetch_team_competitions()/the Team
    Page's own Competition dropdown. None (the default) includes every
    competition's matches together, same as before this parameter existed;
    dashboard_app._render_team_page() always passes an explicit value now,
    so two competitions' numbers never silently mix into one total.
    """
    sum_cols = _SCORING_STATS_COLUMNS + _CARD_COLUMNS  # internal accumulation keeps the source "Minutes Played" name
    # PS-xG and Shots (Per 90) moved to the new Shooting table - excluded
    # from General Stats' output columns but still accumulated internally
    # (sum_cols) since the data comes from the same fm_scoring namespace.
    _GENERAL_STATS_EXCLUDE = {"PS-xG"}
    out_cols = (
        ["Player", "Position", "Age", "Appearances", "Starts"]
        + ["Minutes" if c == "Minutes Played" else c for c in sum_cols if c not in _GENERAL_STATS_EXCLUDE]
        + [f"{stat} (Per 90)" for stat in _PER90_STATS]
    )

    matches = fetch_matches(db)
    if matches.empty:
        return pd.DataFrame(columns=out_cols)
    matches = matches.copy()
    matches["season"] = matches["match_date"].apply(_season_label)
    team_matches = matches[
        ((matches["home_team"] == team) | (matches["away_team"] == team))
        & (matches["season"] == season)
    ]
    if competition is not None:
        team_matches = team_matches[team_matches["competition"] == competition]
    team_matches = team_matches.sort_values("match_date")  # chronological - "earliest match with an Age reading" needs this order
    if team_matches.empty:
        return pd.DataFrame(columns=out_cols)

    # ws_scoring (from compute_player_stats) uses different column names than
    # fm_scoring (from compute_player_scoring_stats) for penalties:
    _WS_SCORING_REMAP = {
        "Penalties Attempted": "PK Attempted",
        "Penalties Scored": "PK",
    }

    sums, appearances, starts, ages, positions = {}, {}, {}, {}, {}
    for match_id in team_matches["match_id"]:
        df = _fetch_player_namespaces(
            db, match_id, ["fm_scoring", "ws_passing", "fm_lineup", "fm_cards", "fm_position"]
        )
        # Fallback: if no fm_scoring data for this match (pre-2020-21
        # WhoScored-only), try ws_scoring for Minutes/Goals/Assists/Shots/PK
        has_fm_scoring = not df.empty and any(
            c in df.columns for c in ("Minutes Played", "Goals", "NPxG"))
        if not has_fm_scoring:
            ws_df = _fetch_player_namespaces(db, match_id, ["ws_scoring"])
            if not ws_df.empty:
                ws_df = ws_df.rename(columns=_WS_SCORING_REMAP)
                if df.empty:
                    df = ws_df
                else:
                    # df has ws_passing etc. but no scoring columns — add them
                    # by matching on Player within the same team
                    for _, wr_row in ws_df.iterrows():
                        mask = (df["Team"] == wr_row["Team"]) & (df["Player"] == wr_row["Player"])
                        if mask.any():
                            idx = df.index[mask][0]
                            for col in ws_df.columns:
                                if col not in ("Team", "Player") and col not in df.columns:
                                    df.loc[idx, col] = wr_row[col]
                                elif col not in ("Team", "Player") and pd.isna(df.loc[idx, col]):
                                    df.loc[idx, col] = wr_row[col]
                        else:
                            # Player exists in ws_scoring but not in ws_passing — add row
                            df = pd.concat([df, pd.DataFrame([wr_row])], ignore_index=True)
        if df.empty:
            continue
        sub = df[df["Team"] == team]
        if sub.empty:
            continue
        present_cols = [c for c in sum_cols if c in sub.columns]
        for _, r in sub.iterrows():
            player = r["Player"]
            row_totals = sums.setdefault(player, {c: 0.0 for c in sum_cols})
            for c in present_cols:
                v = pd.to_numeric(r[c], errors="coerce")
                row_totals[c] += 0.0 if pd.isna(v) else float(v)

            minutes = pd.to_numeric(r.get("Minutes Played"), errors="coerce")
            if pd.notna(minutes) and minutes > 0:
                appearances[player] = appearances.get(player, 0) + 1

            if r.get("Started") is True:
                starts[player] = starts.get(player, 0) + 1

            if player not in ages:
                age_val = r.get("Age")
                if pd.notna(age_val):
                    ages[player] = int(age_val)

            pos = r.get("Position")
            if pos:
                positions.setdefault(player, []).append(pos)

    if not sums:
        return pd.DataFrame(columns=out_cols)

    records = []
    for player, totals in sums.items():
        rec = {
            "Player": player,
            "Position": _season_mode_position(positions.get(player, [])),
            "Age": ages.get(player, "-"),
            "Appearances": appearances.get(player, 0),
            "Starts": starts.get(player, 0),
        }
        for c in sum_cols:
            v = totals[c]
            out_name = "Minutes" if c == "Minutes Played" else c
            rec[out_name] = round(v, 2) if c in _DECIMAL_STAT_COLUMNS else int(round(v))
        for stat in _PER90_STATS:
            rec[f"{stat} (Per 90)"] = _per90(totals[stat], totals["Minutes Played"])
        records.append(rec)

    out = (pd.DataFrame(records, columns=out_cols)
           .sort_values("Minutes", ascending=False)
           .reset_index(drop=True))

    team_total = {"Player": "Team Total", "Position": "-", "Age": "-"}
    for c in out_cols:
        if c in ("Player", "Position", "Age") or c.endswith("(Per 90)"):
            continue
        s = out[c].sum()
        team_total[c] = round(s, 2) if c in _DECIMAL_STAT_COLUMNS else int(round(s))
    for stat in _PER90_STATS:
        team_total[f"{stat} (Per 90)"] = _per90(team_total[stat], team_total["Minutes"])

    return pd.concat([out, pd.DataFrame([team_total], columns=out_cols)], ignore_index=True)


# The 8 stats fetch_team_season_plus_minus() shows, in the order requested
# (Goal Difference/xG Difference slotted in right after their own For/
# Against pair) - also the exact list it shows a Per 90 rate for.
_PLUS_MINUS_STATS = ["Goals For", "Goals Against", "Goal Difference", "Shots", "Shots Against",
                      "xG", "xG Against", "xG Difference"]
_PLUS_MINUS_DECIMAL_COLUMNS = {"xG", "xG Against", "xG Difference"}


# Duplicated from fotmob_report._LIVE_BALL_OUTCOMES/_combine_sequence_
# group() rather than imported - history_db.py must stay import-free of
# fotmob_report (which pulls in selenium/utils.driver and would break the
# Streamlit Cloud deploy, which has no scraping dependencies - see other
# duplicated constants in this module, e.g. _SITUATION_DISPLAY_MAP in
# dashboard_app.py, PITCH_LEN_M in pitch_viz.py, for the same pattern).
#
# A shot's Outcome that keeps the ball alive/in play, meaning whatever the
# SAME team shoots next in that same effective minute could genuinely be a
# follow-up/rebound off it. Used by _combine_sequence_group() below to
# decide where a same-minute "sequence" is allowed to continue versus
# where it must break (an Off Target/Goal/Own Goal outcome stops play, so
# the next same-minute shot - if any - starts an independent chain rather
# than wrongly combining with the one before it).
_LIVE_BALL_OUTCOMES = {"Saved", "Blocked", "Hit Post"}


def _combine_sequence_group(rows):
    """
    Duplicated from fotmob_report._combine_sequence_group() - see the
    module-level comment above for why this can't just be imported.

    rows: an iterable of (xg, outcome) tuples for one (team, effective
    minute) group, in the shots table's own natural order. Consecutive
    shots only combine into one probability - 1 minus the product of
    (1 - xg) across the chain - while the ball stays live (the earlier
    shot's own outcome is in _LIVE_BALL_OUTCOMES); an outcome outside that
    set breaks the chain, so the next shot (if any) starts a new,
    independent chain. Returns the group's total combined xg (float) -
    the sum of however many independent chains it contains.
    """
    total = 0.0
    chain = []
    for xg, outcome in rows:
        chain.append(xg)
        if outcome not in _LIVE_BALL_OUTCOMES:
            total += 1 - math.prod(1 - x for x in chain)
            chain = []
    if chain:
        total += 1 - math.prod(1 - x for x in chain)
    return total


def fetch_team_season_plus_minus(db: DB, team, season, competition=None) -> pd.DataFrame:
    """
    Season-cumulative version of the match report's own FM Plus/Minus
    table (fotmob_report.compute_plus_minus() - Goals For/Against, Shots/
    Against, xG/Against, each totaled ONLY across the minutes a player was
    actually on the pitch for, not the match's grand total - see that
    function's own docstring) for the Team Page's 'Playing Time' table.
    Every player who's appeared for this team this season, with each of
    compute_plus_minus()'s own numbers SUMMED across every match, plus two
    derived columns - Goal Difference (Goals For - Goals Against) and xG
    Difference (xG - xG Against) - and a Per 90 rate for every one of
    those 8 stats.

    Same '(stat / Minutes) * 90' formula, and '-' for a player with 0 total
    minutes, as fetch_team_season_scoring_stats()'s own Per 90 columns -
    see _per90() above; this reuses that exact same helper. UNLIKE that
    function, though, 'Team Total' here is NOT out[c].sum() across the
    player rows above - each player row already carries the WHOLE team's
    Shots/Goals/xG for whatever window they were on the pitch (that's the
    entire point of a plus/minus table), so naively summing every player's
    row would multiply the real season total by roughly however many
    players were on the pitch at once. Team Total is instead computed
    independently, straight from the shots table, using the exact same
    non-penalty + outcome-aware sequence-combined xG rule compute_plus_
    minus() applies per player window (see _combine_sequence_group() above
    for the full rule, duplicated here rather than imported - shots by the
    same team in the same effective minute only combine into one chain
    while the ball stays live, i.e. the earlier shot's own Outcome was
    Saved/Blocked/Hit Post; an Off Target/Goal/Own Goal outcome breaks the
    chain) - just over each WHOLE match instead of one player's slice of
    it, then summed across this team's matches this season. Its own
    'Minutes' is match-count × 90 (not summed player-minutes), so its Per
    90 figures come out as a "per game" rate rather than being divided by
    an inflated denominator to compensate.

    Goal Difference/xG Difference (both the per-player rows AND Team
    Total) are computed from each one's own Goals For/Against and xG/xG
    Against (sum-then-subtract) - mathematically identical to subtracting
    each match's own difference and then summing those (subtraction is
    linear), so there's exactly one 'true' season Goal Difference/xG
    Difference here, not an approximation of one.

    Two-row merged-header display (a 'Totals' group for every summed
    column, a 'Per 90' group for the 8 rate columns) is purely a display
    concern, same as fetch_team_season_scoring_stats() - this function
    just returns one flat DataFrame; dashboard_app._render_playing_time_
    table() is what actually draws the merged group-header row.

    Sorted by Minutes, descending, same convention as General Stats.
    Returns an empty DataFrame if this team has no matches saved for this
    season.

    competition: optional matches.competition filter - see
    fetch_team_season_scoring_stats()'s own docstring for the exact same
    convention (None includes every competition together).
    """
    sum_cols = ["Minutes Played", "Goals For", "Goals Against", "Shots", "Shots Against", "xG", "xG Against"]
    out_cols = (
        ["Player", "Minutes", "Goals For", "Goals Against", "Goal Difference",
         "Shots", "Shots Against", "xG", "xG Against", "xG Difference"]
        + [f"{stat} (Per 90)" for stat in _PLUS_MINUS_STATS]
    )

    matches = fetch_matches(db)
    if matches.empty:
        return pd.DataFrame(columns=out_cols)
    matches = matches.copy()
    matches["season"] = matches["match_date"].apply(_season_label)
    team_matches = matches[
        ((matches["home_team"] == team) | (matches["away_team"] == team))
        & (matches["season"] == season)
    ]
    if competition is not None:
        team_matches = team_matches[team_matches["competition"] == competition]
    if team_matches.empty:
        return pd.DataFrame(columns=out_cols)

    sums = {}
    for match_id in team_matches["match_id"]:
        df = _fetch_player_namespaces(db, match_id, ["fm_plus_minus"])
        if df.empty:
            continue
        sub = df[df["Team"] == team]
        if sub.empty:
            continue
        present_cols = [c for c in sum_cols if c in sub.columns]
        for _, r in sub.iterrows():
            player = r["Player"]
            row_totals = sums.setdefault(player, {c: 0.0 for c in sum_cols})
            for c in present_cols:
                v = pd.to_numeric(r[c], errors="coerce")
                row_totals[c] += 0.0 if pd.isna(v) else float(v)

    if not sums:
        return pd.DataFrame(columns=out_cols)

    records = []
    for player, totals in sums.items():
        minutes = totals["Minutes Played"]
        goal_diff = totals["Goals For"] - totals["Goals Against"]
        xg_diff = totals["xG"] - totals["xG Against"]
        rec = {
            "Player": player,
            "Minutes": int(round(minutes)),
            "Goals For": int(round(totals["Goals For"])),
            "Goals Against": int(round(totals["Goals Against"])),
            "Goal Difference": int(round(goal_diff)),
            "Shots": int(round(totals["Shots"])),
            "Shots Against": int(round(totals["Shots Against"])),
            "xG": round(totals["xG"], 2),
            "xG Against": round(totals["xG Against"], 2),
            "xG Difference": round(xg_diff, 2),
        }
        stat_values = {
            "Goals For": totals["Goals For"], "Goals Against": totals["Goals Against"],
            "Goal Difference": goal_diff, "Shots": totals["Shots"],
            "Shots Against": totals["Shots Against"], "xG": totals["xG"],
            "xG Against": totals["xG Against"], "xG Difference": xg_diff,
        }
        for stat in _PLUS_MINUS_STATS:
            rec[f"{stat} (Per 90)"] = _per90(stat_values[stat], minutes)
        records.append(rec)

    out = (pd.DataFrame(records, columns=out_cols)
           .sort_values("Minutes", ascending=False)
           .reset_index(drop=True))

    # Team Total is deliberately NOT out[c].sum() the way every other
    # Team-Total row in this module is computed - see this function's own
    # docstring for why: each player row above already carries the WHOLE
    # team's Shots/Goals/xG for whatever window they were on the pitch, so
    # a team that used only 11 players all game would have each of them
    # showing the SAME real match totals, and summing all 11 rows would
    # overstate the season total roughly 11x (confirmed bug: a team whose
    # real season total was 53 shots showed 583). Team Total is computed
    # independently here instead, straight from the shots table, using the
    # exact same non-penalty + outcome-aware sequence-combined xG rule
    # fotmob_report.compute_plus_minus() uses for each player's own window
    # (see _combine_sequence_group() above for the full rule) - just
    # applied to the WHOLE match rather than one player's slice of it,
    # then summed across every one of this team's matches this season.
    # 'Minutes' here is match-count * 90 (this season's total team playing
    # time), not summed player-minutes, so the Per 90 figures come out as
    # a sensible "per game" rate rather than being divided by an ~11x-
    # inflated denominator to match.
    team_minutes = len(team_matches) * 90
    goals_for = goals_against = shots_for = shots_against = 0
    xg_for = xg_against = 0.0

    shots = fetch_shots(db)
    if not shots.empty:
        shots = shots[shots["match_id"].isin(set(team_matches["match_id"].astype(str)))].copy()
        shots = shots[shots["situation"] != "Penalty"]
        shots["xg"] = pd.to_numeric(shots["xg"], errors="coerce").fillna(0.0)
        shots["minute"] = pd.to_numeric(shots["minute"], errors="coerce").fillna(0.0)
        shots["added_time"] = pd.to_numeric(shots["added_time"], errors="coerce").fillna(0.0)
        shots["_effective_minute"] = shots["minute"] + shots["added_time"]

        for _, m in team_matches.iterrows():
            if m["home_team"] == team:
                opponent = m["away_team"]
            elif m["away_team"] == team:
                opponent = m["home_team"]
            else:
                continue
            match_shots = shots[shots["match_id"] == str(m["match_id"])]
            own = match_shots[match_shots["team"] == team]
            opp = match_shots[match_shots["team"] == opponent]

            shots_for += len(own)
            shots_against += len(opp)
            goals_for += int((own["outcome"] == "Goal").sum())
            goals_against += int((opp["outcome"] == "Goal").sum())

            if not own.empty:
                xg_for += own.groupby("_effective_minute").apply(
                    lambda g: _combine_sequence_group(zip(g["xg"], g["outcome"])), include_groups=False
                ).sum()
            if not opp.empty:
                xg_against += opp.groupby("_effective_minute").apply(
                    lambda g: _combine_sequence_group(zip(g["xg"], g["outcome"])), include_groups=False
                ).sum()

    goal_diff = goals_for - goals_against
    xg_diff = xg_for - xg_against
    team_total = {
        "Player": "Team Total",
        "Minutes": team_minutes,
        "Goals For": int(round(goals_for)),
        "Goals Against": int(round(goals_against)),
        "Goal Difference": int(round(goal_diff)),
        "Shots": int(round(shots_for)),
        "Shots Against": int(round(shots_against)),
        "xG": round(xg_for, 2),
        "xG Against": round(xg_against, 2),
        "xG Difference": round(xg_diff, 2),
    }
    stat_values = {
        "Goals For": goals_for, "Goals Against": goals_against, "Goal Difference": goal_diff,
        "Shots": shots_for, "Shots Against": shots_against, "xG": xg_for, "xG Against": xg_against,
        "xG Difference": xg_diff,
    }
    for stat in _PLUS_MINUS_STATS:
        team_total[f"{stat} (Per 90)"] = _per90(stat_values[stat], team_minutes)

    return pd.concat([out, pd.DataFrame([team_total], columns=out_cols)], ignore_index=True)


def _season_mode_position(positions: list) -> str:
    """
    Most-common broad Position (GK/DEF/MID/FWD) across every match a
    player's fm_position reading was seen in this season - used by
    _fetch_team_season_category_table() and fetch_team_season_scoring_
    stats() below to reduce a whole season's worth of per-match Position
    readings down to one label per player. A player's usualPosition is a
    static FotMob attribute that only very rarely differs match to match
    (a squad player deployed slightly differently isn't reflected here at
    all - see extract_player_positions()'s own docstring), so mode (not
    "most recent" or "first seen") is the least surprising tie-breaker for
    the rare case it does vary. Returns '-' for a player with no fm_position
    reading in any match this season (an older match saved before that
    namespace existed, or every match this player featured in lacked it).
    """
    if not positions:
        return "-"
    return Counter(positions).most_common(1)[0][0]


def _fetch_team_season_category_table(db: DB, team, season, namespaces: list, columns: list,
                                        competition=None) -> pd.DataFrame:
    """
    Season-cumulative version of _player_category_table() above (the match
    detail view's per-match Player Stats category tables): every player
    who's appeared for TEAM in SEASON, with each of `columns` SUMMED across
    every one of the team's saved matches this season rather than shown for
    just one match, plus a 'Team Total' row at the bottom summing every
    column the same way. Backs the Team Page's season Possession/Passing/
    Defensive Actions/Defensive Action Locations tables - see
    fetch_team_season_possession()/fetch_team_season_passing()/
    fetch_team_season_defensive_actions()/fetch_team_season_defensive_
    locations() below for which namespace/columns each one uses (the exact
    same ones their per-match fetch_player_*() counterpart already reads).

    Unlike fetch_team_season_scoring_stats() (which this deliberately
    doesn't share code with, despite the similar shape), there's no Age/
    Appearances/Starts/Per-90/card-count special-casing here - every column
    across these 4 categories is a plain running count, so this stays a
    much simpler "sum everything, sort by the first column" helper. Sorted
    descending by whichever column is FIRST in `columns` (each category's
    own natural "most involved player first" metric - Total Touches for
    Possession, Passes Completed for Passing, etc.) rather than one shared
    sort key like Minutes, since these 4 tables don't all share a column.

    A match missing one of `namespaces` entirely (an older save from before
    that namespace existed) simply doesn't contribute to that player's
    numbers for that match - same reasoning as fetch_team_season_scoring_
    stats()'s own docstring on why summed season totals can't cleanly show
    '-' for "some underlying match's data is missing" the way a single
    match's _player_category_table() can. Returns an empty DataFrame if
    this team has no matches saved for this season.

    competition: optional matches.competition filter - see
    fetch_team_season_scoring_stats()'s own docstring for the exact same
    convention (None includes every competition together).

    Also carries a 'Position' column (GK/DEF/MID/FWD), inserted right
    after 'Player' - the season-wide mode of that player's per-match
    fm_position readings (see _season_mode_position()), '-' for the Team
    Total row and for any player with no reading at all this season.
    """
    out_cols = ["Player", "Position"] + columns

    matches = fetch_matches(db)
    if matches.empty:
        return pd.DataFrame(columns=out_cols)
    matches = matches.copy()
    matches["season"] = matches["match_date"].apply(_season_label)
    team_matches = matches[
        ((matches["home_team"] == team) | (matches["away_team"] == team))
        & (matches["season"] == season)
    ]
    if competition is not None:
        team_matches = team_matches[team_matches["competition"] == competition]
    if team_matches.empty:
        return pd.DataFrame(columns=out_cols)
    # Chronological order - purely so _season_mode_position()'s tie-break
    # (first-seen wins among equally-common labels) lands on the SAME
    # reading fetch_team_season_scoring_stats() would pick for the same
    # player/season, same reasoning as that function's own "earliest match"
    # ordering for Age; the sums themselves are order-independent.
    team_matches = team_matches.sort_values("match_date")

    sums, positions = {}, {}
    for match_id in team_matches["match_id"]:
        df = _fetch_player_namespaces(db, match_id, namespaces + ["fm_position"])
        if df.empty:
            continue
        sub = df[df["Team"] == team]
        if sub.empty:
            continue
        present_cols = [c for c in columns if c in sub.columns]
        for _, r in sub.iterrows():
            player = r["Player"]
            row_totals = sums.setdefault(player, {c: 0.0 for c in columns})
            for c in present_cols:
                v = pd.to_numeric(r[c], errors="coerce")
                row_totals[c] += 0.0 if pd.isna(v) else float(v)
            pos = r.get("Position")
            if pos:
                positions.setdefault(player, []).append(pos)

    if not sums:
        return pd.DataFrame(columns=out_cols)

    records = []
    for player, totals in sums.items():
        rec = {"Player": player, "Position": _season_mode_position(positions.get(player, []))}
        for c in columns:
            # Every column here used to be a plain running count (safe to
            # force to int), but xG Buildup (see _PASSING_COLUMNS) is a
            # decimal - same _DECIMAL_STAT_COLUMNS list the per-match
            # _player_category_table() already uses to decide this.
            rec[c] = round(totals[c], 2) if c in _DECIMAL_STAT_COLUMNS else int(round(totals[c]))
        records.append(rec)

    out = (pd.DataFrame(records, columns=out_cols)
           .sort_values(columns[0], ascending=False)
           .reset_index(drop=True))

    team_total = {"Player": "Team Total", "Position": "-"}
    for c in columns:
        team_total[c] = round(out[c].sum(), 2) if c in _DECIMAL_STAT_COLUMNS else int(round(out[c].sum()))

    return pd.concat([out, pd.DataFrame([team_total], columns=out_cols)], ignore_index=True)


def fetch_team_season_possession(db: DB, team, season, competition=None) -> pd.DataFrame:
    """Season-cumulative version of fetch_player_possession() for the Team Page."""
    return _fetch_team_season_category_table(
        db, team, season, ["ws_touches"], _POSSESSION_COLUMNS, competition=competition
    )


def fetch_team_season_passing(db: DB, team, season, competition=None) -> pd.DataFrame:
    """Season-cumulative version of fetch_player_passing() for the Team Page."""
    return _fetch_team_season_category_table(
        db, team, season, ["ws_passing", "fm_line_breaking_passes"], _PASSING_COLUMNS,
        competition=competition
    )


def fetch_team_season_defensive_actions(db: DB, team, season, competition=None) -> pd.DataFrame:
    """Season-cumulative version of fetch_player_defensive_actions() for the Team Page."""
    return _fetch_team_season_category_table(
        db, team, season, ["ws_defensive"], _DEFENSIVE_ACTIONS_COLUMNS, competition=competition
    )


def fetch_team_season_defensive_locations(db: DB, team, season, competition=None) -> pd.DataFrame:
    """Season-cumulative version of fetch_player_defensive_locations() for the Team Page."""
    return _fetch_team_season_category_table(
        db, team, season, ["ws_defensive_locations"], _DEFENSIVE_LOCATIONS_COLUMNS,
        competition=competition
    )


def fetch_team_season_shooting(db: DB, team, season, competition=None) -> pd.DataFrame:
    """
    Season-cumulative Shooting table for the Team Page.

    Columns:
      Player, Position, Shots, Goals (non-penalty), NPxG, NPxG (Per 90),
      PS-xG, Shots (Per 90), xG/Shot, Conversion, G-NPxG,
      Right Foot, Left Foot, Header

    Data is drawn from two sources:
      1. fm_scoring namespace (player_match_stats): Shots, Goals, NPxG,
         PS-xG, PK, Minutes Played
      2. shots table: body_part counts per player (Right Foot, Left Foot,
         Head) across all the team's matches this season

    Derived columns:
      - Goals (non-penalty) = Goals - PK
      - NPxG (Per 90)      = (NPxG / Minutes Played) * 90
      - Shots (Per 90)      = (Shots / Minutes Played) * 90
      - xG/Shot             = NPxG / Shots  (or 0.00 if Shots == 0)
      - Conversion          = Goals / Shots (or 0.0% if Shots == 0)
      - G-NPxG              = (Goals - PK) - NPxG

    Returns an empty DataFrame if no data exists. Includes a 'Team Total'
    row appended at the bottom, same convention as the category tables.
    """
    _SHOOTING_FM_COLS = ["Minutes Played", "Goals", "Shots", "NPxG", "PS-xG", "PK"]
    out_cols = [
        "Player", "Position",
        "Shots", "NP Goals", "NPxG", "NPxG (Per 90)", "PS-xG",
        "Shots (Per 90)", "xG/Shot", "Conversion", "G-NPxG",
        "Right Foot", "Left Foot", "Header",
    ]

    matches = fetch_matches(db)
    if matches.empty:
        return pd.DataFrame(columns=out_cols)
    matches = matches.copy()
    matches["season"] = matches["match_date"].apply(_season_label)
    team_matches = matches[
        ((matches["home_team"] == team) | (matches["away_team"] == team))
        & (matches["season"] == season)
    ]
    if competition is not None:
        team_matches = team_matches[team_matches["competition"] == competition]
    team_matches = team_matches.sort_values("match_date")
    if team_matches.empty:
        return pd.DataFrame(columns=out_cols)

    match_ids = list(team_matches["match_id"])

    # --- 1. Accumulate fm_scoring stats per player ---
    sums, positions = {}, {}
    for match_id in match_ids:
        df = _fetch_player_namespaces(db, match_id, ["fm_scoring", "fm_position"])
        if df.empty:
            continue
        sub = df[df["Team"] == team]
        if sub.empty:
            continue
        present = [c for c in _SHOOTING_FM_COLS if c in sub.columns]
        for _, r in sub.iterrows():
            player = r["Player"]
            row_totals = sums.setdefault(player, {c: 0.0 for c in _SHOOTING_FM_COLS})
            for c in present:
                v = pd.to_numeric(r[c], errors="coerce")
                row_totals[c] += 0.0 if pd.isna(v) else float(v)
            pos = r.get("Position")
            if pos:
                positions.setdefault(player, []).append(pos)

    # --- 2. Accumulate body-part shot counts from the shots table ---
    body_counts = {}  # player -> {Right Foot: n, Left Foot: n, Header: n}
    _BODY_MAP = {"Right Foot": "Right Foot", "Left Foot": "Left Foot", "Head": "Header"}
    for match_id in match_ids:
        shots_df = fetch_shots(db, match_id=match_id, team=team)
        if shots_df.empty:
            continue
        for _, s in shots_df.iterrows():
            player = s["player"]
            if not player:
                continue
            pc = body_counts.setdefault(player, {"Right Foot": 0, "Left Foot": 0, "Header": 0})
            mapped = _BODY_MAP.get(s.get("body_part", ""))
            if mapped:
                pc[mapped] += 1

    if not sums:
        return pd.DataFrame(columns=out_cols)

    # --- 3. Build per-player records with derived columns ---
    records = []
    for player, t in sums.items():
        goals_np = int(round(t["Goals"] - t["PK"]))
        shots = int(round(t["Shots"]))
        npxg = round(t["NPxG"], 2)
        ps_xg = round(t["PS-xG"], 2)
        minutes = t["Minutes Played"]
        bc = body_counts.get(player, {"Right Foot": 0, "Left Foot": 0, "Header": 0})

        rec = {
            "Player": player,
            "Position": _season_mode_position(positions.get(player, [])),
            "Shots": shots,
            "NP Goals": goals_np,
            "NPxG": npxg,
            "NPxG (Per 90)": _per90(t["NPxG"], minutes),
            "PS-xG": ps_xg,
            "Shots (Per 90)": _per90(t["Shots"], minutes),
            "xG/Shot": round(npxg / shots, 2) if shots else 0.00,
            "Conversion": round(goals_np / shots * 100, 1) if shots else 0.0,
            "G-NPxG": round(goals_np - npxg, 2),
            "Right Foot": bc["Right Foot"],
            "Left Foot": bc["Left Foot"],
            "Header": bc["Header"],
        }
        records.append(rec)

    out = (pd.DataFrame(records, columns=out_cols)
           .sort_values("Shots", ascending=False)
           .reset_index(drop=True))

    # --- 4. Team Total row ---
    team_total = {"Player": "Team Total", "Position": "-"}
    _DECIMAL_SHOOTING = {"NPxG", "PS-xG", "G-NPxG", "xG/Shot"}
    for c in out_cols:
        if c in ("Player", "Position"):
            continue
        if c in ("NPxG (Per 90)", "Shots (Per 90)", "xG/Shot", "Conversion"):
            continue  # recomputed below
        s = out[c].sum()
        team_total[c] = round(s, 2) if c in _DECIMAL_SHOOTING else int(round(s))
    total_shots = team_total["Shots"]
    total_goals = team_total["NP Goals"]
    total_npxg = team_total["NPxG"]
    total_minutes = sum(t["Minutes Played"] for t in sums.values())
    team_total["NPxG (Per 90)"] = _per90(sum(t["NPxG"] for t in sums.values()), total_minutes)
    team_total["Shots (Per 90)"] = _per90(sum(t["Shots"] for t in sums.values()), total_minutes)
    team_total["xG/Shot"] = round(total_npxg / total_shots, 2) if total_shots else 0.00
    team_total["Conversion"] = round(total_goals / total_shots * 100, 1) if total_shots else 0.0

    return pd.concat([out, pd.DataFrame([team_total], columns=out_cols)], ignore_index=True)


def fetch_team_match_counts(db: DB, season, competition=None) -> dict:
    """
    {team: number of matches played in this season+competition scope} -
    used by the league-wide Player Stats tab (see fetch_league_season_
    scoring_stats() and friends below) to know each team's own "available
    minutes" this season (matches * 90) for its Per 90 toggle's minimum-
    minutes-played filter - a player who's only featured in a handful of a
    busy season's matches shouldn't get a per-90 rate calculated off a tiny
    sample, and "35% of MY OWN CLUB's matches" is a fairer bar than a flat
    minutes number, since not every club has played the same number of
    games at any given point in a season. Every team that's played at
    least one match in this scope is a key - a team with zero simply
    doesn't appear, rather than showing up with a count of 0.
    """
    matches = fetch_matches(db)
    if matches.empty:
        return {}
    matches = matches.copy()
    matches["season"] = matches["match_date"].apply(_season_label)
    scoped = matches[matches["season"] == season]
    if competition is not None:
        scoped = scoped[scoped["competition"] == competition]
    if scoped.empty:
        return {}
    counts = {}
    for _, m in scoped.iterrows():
        counts[m["home_team"]] = counts.get(m["home_team"], 0) + 1
        counts[m["away_team"]] = counts.get(m["away_team"], 0) + 1
    return counts


def _fetch_league_season_table(db: DB, season, competition, per_team_fetcher, sort_col) -> pd.DataFrame:
    """
    Shared plumbing for the Player Stats tab's 5 league-wide leaderboards -
    calls `per_team_fetcher(db, team, season, competition=competition)`
    (one of the fetch_team_season_*() functions above) once for every team
    that's played at least one match in this (season, competition) scope,
    drops each team's own 'Team Total' row (not meaningful once every
    team's players are mixed into one cross-team table), tags every
    remaining row with a 'Team' column (inserted right after 'Player' -
    or right after 'Position' when the per-team fetcher already carries
    one, so a player's own club is always visible next to their name and
    Position stays the very first thing after the name itself), and
    concatenates the lot into one DataFrame sorted by `sort_col`
    descending - the same "most involved player first" column each
    per-team function already sorts by on its own (Minutes for General
    Stats, Total Touches for Possession, etc.), just re-applied across the
    combined table since concatenation alone would leave it grouped team-
    by-team instead of one real leaderboard. Returns a genuinely empty
    DataFrame (no columns) if no team in this scope has any saved data -
    every caller already only checks .empty, never a specific column, in
    that case.
    """
    teams = sorted(fetch_team_match_counts(db, season, competition).keys())
    frames = []
    for team in teams:
        df = per_team_fetcher(db, team, season, competition=competition)
        if df.empty:
            continue
        df = df[df["Player"] != "Team Total"].copy()
        if df.empty:
            continue
        # Right after 'Position' when present (every fetch_team_season_*()
        # function now carries one - see _season_mode_position()), else
        # right after 'Player' - keeps the column order 'Player, Position,
        # Team, ...' rather than letting Team land in between Player and
        # Position.
        insert_at = 2 if "Position" in df.columns else 1
        df.insert(insert_at, "Team", team)
        frames.append(df)
    if not frames:
        return pd.DataFrame()
    out = pd.concat(frames, ignore_index=True)
    if sort_col in out.columns:
        out = out.sort_values(sort_col, ascending=False).reset_index(drop=True)
    return out


def fetch_league_season_scoring_stats(db: DB, season, competition=None) -> pd.DataFrame:
    """
    League-wide General Stats leaderboard - see _fetch_league_season_table()'s own docstring.

    Sorted by Goals descending, per request (rather than Minutes, the
    default "most involved player first" sort every other league-wide
    table still uses) - this is the one leaderboard where "who's the most
    productive scorer" is the more useful default view than "who's played
    the most".

    Also carries a derived 'G-PK' column (non-penalty goals - Goals minus
    PK, i.e. penalties actually SCORED, not PK Attempted), inserted right
    after Assists, per request - same derived-column idea as fetch_player_
    scoring_stats()'s own G-PK (see _insert_g_pk_column()), just computed
    directly here rather than reusing that helper: _insert_g_pk_column()
    exists to handle a single match's own '-' placeholder (an older match
    missing the 'fm_scoring' namespace entirely), which never happens here
    - every row past _fetch_league_season_table() already carries a real
    per-player season SUM (0 if this player never scored/took a penalty,
    never a missing-namespace '-'), so a plain Goals - PK subtraction is
    always safe. G-PK deliberately isn't added to _PLAYER_STATS_GENERAL_
    PER90_COLS (dashboard_app.py) - same "plain counts, not a per-90 rate"
    treatment already given to PK/PK Attempted/Sprints/Yellow Cards/Red
    Cards on this exact table.
    """
    df = _fetch_league_season_table(db, season, competition, fetch_team_season_scoring_stats, "Goals")
    if df.empty or "Goals" not in df.columns or "PK" not in df.columns:
        return df
    df = df.copy()
    df.insert(df.columns.get_loc("Assists") + 1, "G-PK", df["Goals"] - df["PK"])
    return df


def fetch_league_season_possession(db: DB, season, competition=None) -> pd.DataFrame:
    """League-wide Possession leaderboard - see _fetch_league_season_table()'s own docstring."""
    return _fetch_league_season_table(
        db, season, competition, fetch_team_season_possession, _POSSESSION_COLUMNS[0]
    )


def fetch_league_season_passing(db: DB, season, competition=None) -> pd.DataFrame:
    """League-wide Passing leaderboard - see _fetch_league_season_table()'s own docstring."""
    return _fetch_league_season_table(
        db, season, competition, fetch_team_season_passing, _PASSING_COLUMNS[0]
    )


def fetch_league_season_defensive_actions(db: DB, season, competition=None) -> pd.DataFrame:
    """League-wide Defensive Actions leaderboard - see _fetch_league_season_table()'s own docstring."""
    return _fetch_league_season_table(
        db, season, competition, fetch_team_season_defensive_actions, _DEFENSIVE_ACTIONS_COLUMNS[0]
    )


def fetch_league_season_defensive_locations(db: DB, season, competition=None) -> pd.DataFrame:
    """League-wide Defensive Action Locations leaderboard - see _fetch_league_season_table()'s own docstring."""
    return _fetch_league_season_table(
        db, season, competition, fetch_team_season_defensive_locations, _DEFENSIVE_LOCATIONS_COLUMNS[0]
    )


def fetch_league_season_shooting(db: DB, season, competition=None) -> pd.DataFrame:
    """League-wide Shooting leaderboard - see _fetch_league_season_table()'s own docstring."""
    return _fetch_league_season_table(
        db, season, competition, fetch_team_season_shooting, "Shots"
    )


def fetch_season_passing_totals(db: DB, competition=None, season=None) -> pd.DataFrame:
    """
    Season-cumulative passing totals per team, summed across every player
    and match - the team-level rollup of the WhoScored Passing tab
    (compute_passing()'s per-player stats, saved per player_match_stats row
    under the 'ws_passing' key). Every underlying column there is a plain
    count (confirmed: no rate/percentage column exists in compute_passing()
    itself), so summing across players and matches is exact - Pass
    Completion % and Cross Completion % are recomputed here from the
    SUMMED raw counts (SUM(Completed)/SUM(Attempted)*100) rather than
    averaging each match's own percentage, since a flat average would
    wrongly weight a 10-attempt match the same as a 500-attempt match.

    competition: optional matches.competition filter (see the League
    Overview tab's league dropdown) - None (the default) includes every
    saved match regardless of competition.

    season: optional season-label filter (see _season_label()/the League
    Overview tab's season dropdown) - None (the default) includes every
    saved match regardless of season.
    """
    cols = ["Team", "Passes Completed", "Passes Attempted", "Pass Completion %",
            "Passes Forward", "Headed", "Crosses Attempted", "Crosses Completed",
            "Cross Completion %", "Passes into Final 1/3", "Passes into the Box",
            "Progressive Passes", "Shot Assists", "SCA"]
    valid_ids = _match_ids_for_competition(db, competition, season)
    cur = db.execute("SELECT match_id, team, extra_json FROM player_match_stats")
    sums = {}
    for match_id, team, extra_json in cur.fetchall():
        if valid_ids is not None and str(match_id) not in valid_ids:
            continue
        extra = json.loads(extra_json) if extra_json else {}
        passing = extra.get("ws_passing")
        if not passing:
            continue
        agg = sums.setdefault(team, {})
        for k, v in passing.items():
            if isinstance(v, (int, float)):
                agg[k] = agg.get(k, 0) + v

    if not sums:
        return pd.DataFrame(columns=cols)

    records = []
    for team, agg in sums.items():
        completed = agg.get("Passes Completed", 0)
        attempted = agg.get("Passes Attempted", 0)
        crosses_c = agg.get("Crosses Completed", 0)
        crosses_a = agg.get("Crosses Attempted", 0)
        records.append({
            "Team": team,
            "Passes Completed": completed,
            "Passes Attempted": attempted,
            "Pass Completion %": round(completed / attempted * 100, 1) if attempted else 0.0,
            "Passes Forward": agg.get("Passes Forward", 0),
            "Headed": agg.get("Headed", 0),
            "Crosses Attempted": crosses_a,
            "Crosses Completed": crosses_c,
            "Cross Completion %": round(crosses_c / crosses_a * 100, 1) if crosses_a else 0.0,
            "Passes into Final 1/3": agg.get("Passes into Final 1/3", 0),
            "Passes into the Box": agg.get("Passes into the Box", 0),
            "Progressive Passes": agg.get("Progressive Passes", 0),
            "Shot Assists": agg.get("Shot Assists", 0),
            "SCA": agg.get("SCA", 0),
        })
    return pd.DataFrame(records, columns=cols).sort_values(
        "Passes Attempted", ascending=False).reset_index(drop=True)


def fetch_season_passing_against_totals(db: DB, competition=None, season=None) -> pd.DataFrame:
    """
    'Against' version of the Passing table: for each team, accumulate
    the OPPONENT's passing stats from every match.
    """
    cols = ["Team", "Passes Completed", "Passes Attempted", "Pass Completion %",
            "Passes Forward", "Headed", "Crosses Attempted", "Crosses Completed",
            "Cross Completion %", "Passes into Final 1/3", "Passes into the Box",
            "Progressive Passes", "Shot Assists", "SCA"]
    valid_ids = _match_ids_for_competition(db, competition, season)

    # Group player_match_stats by (match_id, team)
    match_team_passing = {}  # match_id -> {team: {stat: sum}}
    cur = db.execute("SELECT match_id, team, extra_json FROM player_match_stats")
    for match_id, team, extra_json in cur.fetchall():
        if valid_ids is not None and str(match_id) not in valid_ids:
            continue
        extra = json.loads(extra_json) if extra_json else {}
        passing = extra.get("ws_passing")
        if not passing:
            continue
        agg = match_team_passing.setdefault(match_id, {}).setdefault(team, {})
        for k, v in passing.items():
            if isinstance(v, (int, float)):
                agg[k] = agg.get(k, 0) + v

    # For each match, assign opponent's stats to each team
    sums = {}
    for match_id, teams in match_team_passing.items():
        team_list = list(teams.keys())
        if len(team_list) != 2:
            continue
        for i, team in enumerate(team_list):
            opponent = team_list[1 - i]
            opp_passing = teams.get(opponent, {})
            agg = sums.setdefault(team, {})
            for k, v in opp_passing.items():
                if isinstance(v, (int, float)):
                    agg[k] = agg.get(k, 0) + v

    if not sums:
        return pd.DataFrame(columns=cols)

    records = []
    for team, agg in sums.items():
        completed = agg.get("Passes Completed", 0)
        attempted = agg.get("Passes Attempted", 0)
        crosses_c = agg.get("Crosses Completed", 0)
        crosses_a = agg.get("Crosses Attempted", 0)
        records.append({
            "Team": team,
            "Passes Completed": completed,
            "Passes Attempted": attempted,
            "Pass Completion %": round(completed / attempted * 100, 1) if attempted else 0.0,
            "Passes Forward": agg.get("Passes Forward", 0),
            "Headed": agg.get("Headed", 0),
            "Crosses Attempted": crosses_a,
            "Crosses Completed": crosses_c,
            "Cross Completion %": round(crosses_c / crosses_a * 100, 1) if crosses_a else 0.0,
            "Passes into Final 1/3": agg.get("Passes into Final 1/3", 0),
            "Passes into the Box": agg.get("Passes into the Box", 0),
            "Progressive Passes": agg.get("Progressive Passes", 0),
            "Shot Assists": agg.get("Shot Assists", 0),
            "SCA": agg.get("SCA", 0),
        })
    return pd.DataFrame(records, columns=cols).sort_values(
        "Passes Attempted", ascending=False).reset_index(drop=True)


def fetch_season_defensive_totals(db: DB, competition=None, season=None) -> pd.DataFrame:
    """
    Season-cumulative defensive totals per team, summed across every player
    and match - the team-level rollup of the WhoScored Defensive Actions
    tab (compute_defensive_actions()'s per-player stats, saved under the
    'ws_defensive' key). All four columns there are plain counts (no
    rates), so summing is exact.

    competition: optional matches.competition filter (see the League
    Overview tab's league dropdown) - None (the default) includes every
    saved match regardless of competition.

    season: optional season-label filter (see _season_label()/the League
    Overview tab's season dropdown) - None (the default) includes every
    saved match regardless of season.
    """
    cols = ["Team", "Tackles", "Interceptions", "Passes Blocked", "Shots Blocked"]
    valid_ids = _match_ids_for_competition(db, competition, season)
    cur = db.execute("SELECT match_id, team, extra_json FROM player_match_stats")
    sums = {}
    for match_id, team, extra_json in cur.fetchall():
        if valid_ids is not None and str(match_id) not in valid_ids:
            continue
        extra = json.loads(extra_json) if extra_json else {}
        defensive = extra.get("ws_defensive")
        if not defensive:
            continue
        agg = sums.setdefault(team, {})
        for k, v in defensive.items():
            if isinstance(v, (int, float)):
                agg[k] = agg.get(k, 0) + v

    if not sums:
        return pd.DataFrame(columns=cols)

    records = [{
        "Team": team,
        "Tackles": agg.get("Tackles", 0),
        "Interceptions": agg.get("Interceptions", 0),
        "Passes Blocked": agg.get("Passes Blocked", 0),
        "Shots Blocked": agg.get("Shots Blocked", 0),
    } for team, agg in sums.items()]
    return pd.DataFrame(records, columns=cols).sort_values(
        "Tackles", ascending=False).reset_index(drop=True)


def fetch_season_defensive_location_totals(db: DB, competition=None, season=None) -> pd.DataFrame:
    """
    Season-cumulative defensive-action-by-pitch-third totals per team,
    summed across every player and match - the team-level rollup of the
    WhoScored Defensive Action Location tab (compute_defensive_action_
    location()'s per-player stats, saved under the 'ws_defensive_locations'
    key). All twelve columns are plain counts, so summing is exact.

    competition: optional matches.competition filter (see the League
    Overview tab's league dropdown) - None (the default) includes every
    saved match regardless of competition.

    season: optional season-label filter (see _season_label()/the League
    Overview tab's season dropdown) - None (the default) includes every
    saved match regardless of season.

    This namespace was only added partway through this project, so a match
    saved before then contributes nothing here even if it has other
    defensive stats - re-save it in the combined report app to backfill.
    """
    cols = ["Team"] + _DEFENSIVE_LOCATIONS_COLUMNS
    valid_ids = _match_ids_for_competition(db, competition, season)
    cur = db.execute("SELECT match_id, team, extra_json FROM player_match_stats")
    sums = {}
    for match_id, team, extra_json in cur.fetchall():
        if valid_ids is not None and str(match_id) not in valid_ids:
            continue
        extra = json.loads(extra_json) if extra_json else {}
        locations = extra.get("ws_defensive_locations")
        if not locations:
            continue
        agg = sums.setdefault(team, {})
        for k, v in locations.items():
            if isinstance(v, (int, float)):
                agg[k] = agg.get(k, 0) + v

    if not sums:
        return pd.DataFrame(columns=cols)

    records = [
        {"Team": team, **{c: agg.get(c, 0) for c in _DEFENSIVE_LOCATIONS_COLUMNS}}
        for team, agg in sums.items()
    ]
    return pd.DataFrame(records, columns=cols).sort_values(
        "Team").reset_index(drop=True)


def fetch_season_team_style_totals(db: DB, competition=None, season=None) -> pd.DataFrame:
    """
    Season-cumulative version of the match report's Team Style table (see
    _ADVANCED_STATS_TABLES's 'Team Style' entry and fetch_advanced_stats_
    tables()) - one row per team, sourced from team_match_stats.extra_
    json's 'ws_totals' namespace (whoscored_report.compute_totals()'s
    output; the same source the single-match Advanced Stats tab reads).

    Field Tilt %/PPDA/Passes per Sequence/Def Line Height are all rate-like
    numbers that don't make sense summed across matches, so by request each
    is shown as a plain average across this team's matches - e.g. a team
    with Field Tilt of 70.4%/51.3%/65.5% across three matches shows 62.4%
    ((70.4+51.3+65.5)/3, rounded to 1 decimal place same as the match-level
    table's own formatting). Each of the four stats tracks its own count of
    matches with a real (non-missing) value and divides by THAT count, not
    a shared "games played" figure - a match missing one specific stat
    (an older save, or PPDA/Def Line Height genuinely absent for a match
    with zero qualifying events) is skipped for that stat's own average
    only, rather than counted as a 0 that would drag the average down, or
    conflated with a different stat's own availability.

    10+ Pass Sequences is a counting stat, not a rate, so by request it
    gets TWO columns instead of one average: a season TOTAL (summed, same
    treatment as every other counting stat elsewhere in this dropdown) and
    a Per Game rate (that total divided by however many of this team's
    matches have a 10+ Pass Sequences value saved at all).

    Total Number of Sprints and Line Breaking Passes are also counting
    stats, not rates, so - like 10+ Pass Sequences (Total) - they're summed
    across every one of this team's matches rather than averaged:
      - Total Number of Sprints is read directly from team_match_stats.
        extra_json's 'fm_totals' namespace ('Number of sprints' -
        FotMob's own already-team-level figure, the same source the match
        report's own Physical advanced-stats table uses; see
        _ADVANCED_STATS_TABLES above). FotMob already publishes this as a
        team total, so no per-player aggregation is needed.
      - Line Breaking Passes has no such team-level FotMob figure -
        fm_totals never carries it, it's only ever published per player
        (player_match_stats.extra_json's 'fm_line_breaking_passes'
        namespace, saved by batch_lib.build_db_stats() from the match
        report's Shot Breakdown 'By Player' table). So this sums every
        one of this team's players' own 'Line Breaking Passes' value for
        each match instead, arriving at the same team-match total a
        per-player sum on the match report's own Passing tab would give.
        A match with neither namespace saved for a team simply doesn't
        contribute to either total (same "can't distinguish missing from
        zero" limitation already noted above for the other fields).

    competition: optional matches.competition filter (see the League
    Overview tab's league dropdown) - None (the default) includes every
    saved match regardless of competition.

    season: optional season-label filter (see _season_label()/the League
    Overview tab's season dropdown) - None (the default) includes every
    saved match regardless of season.
    """
    cols = ["Team", "Field Tilt %", "PPDA", "10+ Pass Sequences (Total)",
            "10+ Pass Sequences (Per Game)", "Passes per Sequence", "Deep Completions",
            "Def Line Height (m)", "Total Number of Sprints", "Line Breaking Passes"]
    valid_ids = _match_ids_for_competition(db, competition, season)
    stats = {}

    def _row(team):
        return stats.setdefault(team, {
            "field_tilt_sum": 0.0, "field_tilt_n": 0,
            "ppda_sum": 0.0, "ppda_n": 0,
            "seq_total": 0, "seq_n": 0,
            "passes_per_seq_sum": 0.0, "passes_per_seq_n": 0,
            "deep_completions_total": 0,
            "def_line_sum": 0.0, "def_line_n": 0,
            "sprints_total": 0,
            "lbp_total": 0,
        })

    cur = db.execute("SELECT match_id, team, extra_json FROM team_match_stats")
    for match_id, team, extra_json in cur.fetchall():
        if valid_ids is not None and str(match_id) not in valid_ids:
            continue
        extra = json.loads(extra_json) if extra_json else {}
        ws = extra.get("ws_totals")
        fm = extra.get("fm_totals")
        if not ws and not fm:
            continue
        row = _row(team)

        if ws:
            field_tilt = ws.get("Field Tilt %")
            if field_tilt is not None:
                row["field_tilt_sum"] += float(field_tilt)
                row["field_tilt_n"] += 1

            ppda = ws.get("PPDA")
            if ppda is not None:
                row["ppda_sum"] += float(ppda)
                row["ppda_n"] += 1

            seq = ws.get("10+ Pass Sequences")
            if seq is not None:
                row["seq_total"] += seq
                row["seq_n"] += 1

            pps = ws.get("Avg Passes per Sequence")
            if pps is not None:
                row["passes_per_seq_sum"] += float(pps)
                row["passes_per_seq_n"] += 1

            dc = ws.get("Deep Completions")
            if dc is not None:
                try:
                    row["deep_completions_total"] += int(round(float(dc)))
                except (TypeError, ValueError):
                    pass

            dlh = ws.get("Defensive Action Height (m)")
            if dlh is not None:
                row["def_line_sum"] += float(dlh)
                row["def_line_n"] += 1

        if fm:
            sprints = fm.get("Number of sprints")
            if sprints is not None:
                try:
                    row["sprints_total"] += int(round(float(sprints)))
                except (TypeError, ValueError):
                    pass

    # Line Breaking Passes: no team-level namespace exists for this one -
    # summed from every player's own player_match_stats row instead (see
    # docstring above).
    player_cur = db.execute("SELECT match_id, team, extra_json FROM player_match_stats")
    for match_id, team, extra_json in player_cur.fetchall():
        if valid_ids is not None and str(match_id) not in valid_ids:
            continue
        extra = json.loads(extra_json) if extra_json else {}
        lbp_ns = extra.get("fm_line_breaking_passes")
        if not lbp_ns:
            continue
        lbp = lbp_ns.get("Line Breaking Passes")
        if lbp is None:
            continue
        row = _row(team)
        try:
            row["lbp_total"] += int(round(float(lbp)))
        except (TypeError, ValueError):
            pass

    if not stats:
        return pd.DataFrame(columns=cols)

    records = []
    for team, row in stats.items():
        records.append({
            "Team": team,
            "Field Tilt %": round(row["field_tilt_sum"] / row["field_tilt_n"], 1) if row["field_tilt_n"] else 0.0,
            "PPDA": round(row["ppda_sum"] / row["ppda_n"], 2) if row["ppda_n"] else 0.0,
            "10+ Pass Sequences (Total)": row["seq_total"],
            "10+ Pass Sequences (Per Game)": round(row["seq_total"] / row["seq_n"], 2) if row["seq_n"] else 0.0,
            "Passes per Sequence": (
                round(row["passes_per_seq_sum"] / row["passes_per_seq_n"], 2) if row["passes_per_seq_n"] else 0.0
            ),
            "Deep Completions": row["deep_completions_total"],
            "Def Line Height (m)": round(row["def_line_sum"] / row["def_line_n"], 1) if row["def_line_n"] else 0.0,
            "Total Number of Sprints": row["sprints_total"],
            "Line Breaking Passes": row["lbp_total"],
        })
    return pd.DataFrame(records, columns=cols).sort_values("Team").reset_index(drop=True)


def fetch_season_team_style_against_totals(db: DB, competition=None, season=None) -> pd.DataFrame:
    """
    'Against' version of the Team Style table: for each team, accumulate
    the OPPONENT's stats from every match. E.g. a team's "10+ Pass Sequences"
    against is the sum of 10+ Pass Sequences their opponents achieved across
    all matches. Rate stats (Field Tilt, PPDA, Passes per Sequence, Def Line
    Height) are averaged from the opponent's values.
    """
    cols = ["Team", "Field Tilt %", "PPDA", "10+ Pass Sequences (Total)",
            "10+ Pass Sequences (Per Game)", "Passes per Sequence", "Deep Completions",
            "Def Line Height (m)", "Total Number of Sprints", "Line Breaking Passes"]
    valid_ids = _match_ids_for_competition(db, competition, season)

    # First pass: group all team_match_stats by match_id
    match_teams = {}  # match_id -> {team: ws_totals_dict}
    fm_by_match = {}  # match_id -> {team: fm_totals_dict}
    cur = db.execute("SELECT match_id, team, extra_json FROM team_match_stats")
    for match_id, team, extra_json in cur.fetchall():
        if valid_ids is not None and str(match_id) not in valid_ids:
            continue
        extra = json.loads(extra_json) if extra_json else {}
        ws = extra.get("ws_totals")
        fm = extra.get("fm_totals")
        if ws:
            match_teams.setdefault(match_id, {})[team] = ws
        if fm:
            fm_by_match.setdefault(match_id, {})[team] = fm

    # Line Breaking Passes by match+team (summed from player stats)
    lbp_by_match_team = {}
    player_cur = db.execute("SELECT match_id, team, extra_json FROM player_match_stats")
    for match_id, team, extra_json in player_cur.fetchall():
        if valid_ids is not None and str(match_id) not in valid_ids:
            continue
        extra = json.loads(extra_json) if extra_json else {}
        lbp_ns = extra.get("fm_line_breaking_passes")
        if not lbp_ns:
            continue
        lbp = lbp_ns.get("Line Breaking Passes")
        if lbp is None:
            continue
        key = (match_id, team)
        try:
            lbp_by_match_team[key] = lbp_by_match_team.get(key, 0) + int(round(float(lbp)))
        except (TypeError, ValueError):
            pass

    # Second pass: for each match, assign opponent's stats to each team
    stats = {}

    def _row(team):
        return stats.setdefault(team, {
            "field_tilt_sum": 0.0, "field_tilt_n": 0,
            "ppda_sum": 0.0, "ppda_n": 0,
            "seq_total": 0, "seq_n": 0,
            "passes_per_seq_sum": 0.0, "passes_per_seq_n": 0,
            "deep_completions_total": 0,
            "def_line_sum": 0.0, "def_line_n": 0,
            "sprints_total": 0,
            "lbp_total": 0,
        })

    for match_id, teams_ws in match_teams.items():
        team_list = list(teams_ws.keys())
        if len(team_list) != 2:
            continue
        for i, team in enumerate(team_list):
            opponent = team_list[1 - i]
            opp_ws = teams_ws.get(opponent, {})
            row = _row(team)

            field_tilt = opp_ws.get("Field Tilt %")
            if field_tilt is not None:
                row["field_tilt_sum"] += float(field_tilt)
                row["field_tilt_n"] += 1

            ppda = opp_ws.get("PPDA")
            if ppda is not None:
                row["ppda_sum"] += float(ppda)
                row["ppda_n"] += 1

            seq = opp_ws.get("10+ Pass Sequences")
            if seq is not None:
                row["seq_total"] += seq
                row["seq_n"] += 1

            pps = opp_ws.get("Avg Passes per Sequence")
            if pps is not None:
                row["passes_per_seq_sum"] += float(pps)
                row["passes_per_seq_n"] += 1

            dc = opp_ws.get("Deep Completions")
            if dc is not None:
                try:
                    row["deep_completions_total"] += int(round(float(dc)))
                except (TypeError, ValueError):
                    pass

            dlh = opp_ws.get("Defensive Action Height (m)")
            if dlh is not None:
                row["def_line_sum"] += float(dlh)
                row["def_line_n"] += 1

            # Sprints: from opponent's fm_totals
            opp_fm = fm_by_match.get(match_id, {}).get(opponent, {})
            sprints = opp_fm.get("Number of sprints")
            if sprints is not None:
                try:
                    row["sprints_total"] += int(round(float(sprints)))
                except (TypeError, ValueError):
                    pass

            # Line Breaking Passes: from opponent's player stats
            opp_lbp = lbp_by_match_team.get((match_id, opponent), 0)
            row["lbp_total"] += opp_lbp

    if not stats:
        return pd.DataFrame(columns=cols)

    records = []
    for team, row in stats.items():
        records.append({
            "Team": team,
            "Field Tilt %": round(row["field_tilt_sum"] / row["field_tilt_n"], 1) if row["field_tilt_n"] else 0.0,
            "PPDA": round(row["ppda_sum"] / row["ppda_n"], 2) if row["ppda_n"] else 0.0,
            "10+ Pass Sequences (Total)": row["seq_total"],
            "10+ Pass Sequences (Per Game)": round(row["seq_total"] / row["seq_n"], 2) if row["seq_n"] else 0.0,
            "Passes per Sequence": (
                round(row["passes_per_seq_sum"] / row["passes_per_seq_n"], 2) if row["passes_per_seq_n"] else 0.0
            ),
            "Deep Completions": row["deep_completions_total"],
            "Def Line Height (m)": round(row["def_line_sum"] / row["def_line_n"], 1) if row["def_line_n"] else 0.0,
            "Total Number of Sprints": row["sprints_total"],
            "Line Breaking Passes": row["lbp_total"],
        })
    return pd.DataFrame(records, columns=cols).sort_values("Team").reset_index(drop=True)


# Duplicated from whoscored_report.py's own third()/in_box() pitch-zone
# logic (same reasoning as pitch_viz.py duplicating PITCH_LEN_M/PITCH_WID_M
# rather than importing whoscored_report.py - see that file's own
# docstring: importing it here would pull in its top-level selenium/
# utils.driver dependencies, which this module has no other reason to
# need). Used by fetch_season_touches_totals() below to bucket the raw
# touches table's (x, y) coordinates into thirds/attacking-box the exact
# same way the WhoScored Touches tab does, so a season total here means the
# same thing it would mean on a single match's own Touches tab.
_PITCH_LEN_M = 105.0
_PITCH_WID_M = 68.0
_M_TO_YD = 1.09361
_OWN_THIRD_MAX = 33.3
_MIDDLE_THIRD_MAX = 66.6
_BOX_DEPTH_YD = 18
_BOX_WIDTH_YD = 44
_GOAL_X_YD = 100 / 100.0 * _PITCH_LEN_M * _M_TO_YD
_GOAL_Y_YD = 50 / 100.0 * _PITCH_WID_M * _M_TO_YD
_BOX_X_MIN = _GOAL_X_YD - _BOX_DEPTH_YD
_BOX_Y_MIN = _GOAL_Y_YD - _BOX_WIDTH_YD / 2
_BOX_Y_MAX = _GOAL_Y_YD + _BOX_WIDTH_YD / 2


def _pitch_third(x):
    if x < _OWN_THIRD_MAX:
        return "Own third"
    elif x < _MIDDLE_THIRD_MAX:
        return "Middle third"
    return "Final third"


def _in_attacking_box(x, y):
    x_yd = x / 100.0 * _PITCH_LEN_M * _M_TO_YD
    y_yd = y / 100.0 * _PITCH_WID_M * _M_TO_YD
    return _BOX_X_MIN <= x_yd and _BOX_Y_MIN <= y_yd <= _BOX_Y_MAX


def fetch_season_touches_totals(db: DB, competition=None, season=None) -> pd.DataFrame:
    """
    competition: optional matches.competition filter (see the League
    Overview tab's league dropdown) - None (the default) includes every
    saved match regardless of competition.

    season: optional season-label filter (see _season_label()/the League
    Overview tab's season dropdown) - None (the default) includes every
    saved match regardless of season.

    Season-cumulative touch totals per team, bucketed into pitch thirds and
    the attacking box, PLUS Progressive Carries/Carries into Final Third/
    Carries into Box/Passes Received/Progressive Passes Received - the full
    team-level slice of the WhoScored Touches tab.

    Two different sources are combined here:
      - Total Touches/Own/Middle/Final Third/Attacking Box (+ their %s) are
        rebuilt from the raw `touches` table's (x, y) coordinates, using the
        exact same thresholds WhoScored's own Touches tab uses (see
        _pitch_third()/_in_attacking_box() above). This works for EVERY
        match that has any touch data at all, since it only needs plain
        (x, y) coordinates.
      - Progressive Carries, Carries into Final Third, Carries into Box come
        from team_match_stats' 'ws_touches' key (compute_touches()'s own
        team_summary table, saved by build_db_stats() - see batch_lib.py).
        Passes Received/Progressive Passes Received come from
        player_match_stats' 'ws_touches' key (compute_touches()'s
        player_third table), summed across every player on a team. Both of
        these can only be computed from carry-detection/pass-event data
        that the raw touches table's plain (team, player, minute, second,
        x, y) rows don't capture on their own - they were added to the
        database more recently than the touches table itself, so a match
        saved BEFORE that addition simply contributes 0 to these five
        columns specifically (its Total Touches/thirds/box numbers are
        unaffected, since those come from the always-available raw touches
        table) - re-save an older match to backfill these five columns for
        it.
    """
    cols = ["Team", "Total Touches", "Own Third", "Middle Third", "Final Third", "Attacking Box",
            "Progressive Carries", "Carries into Final Third", "Carries into Box",
            "Passes Received", "Progressive Passes Received",
            "Own Third %", "Middle Third %", "Final Third %", "Attacking Box %",
            "xT Carry", "xT Received"]

    valid_ids = _match_ids_for_competition(db, competition, season)
    touches = fetch_touches(db)
    if touches.empty:
        return pd.DataFrame(columns=cols)
    if valid_ids is not None:
        touches = touches[touches["match_id"].astype(str).isin(valid_ids)]
        if touches.empty:
            return pd.DataFrame(columns=cols)

    touches = touches.copy()
    touches["_third"] = touches["x"].apply(_pitch_third)
    touches["_in_box"] = touches.apply(lambda r: _in_attacking_box(r["x"], r["y"]), axis=1)

    # team_match_stats' 'ws_touches' -> Progressive Carries/Carries into
    # Final Third/Carries into Box, summed across every match a team appears
    # in (0 for a match saved before this key existed).
    team_carry_totals = {}
    cur = db.execute("SELECT match_id, team, extra_json FROM team_match_stats")
    for match_id, team, extra_json in cur.fetchall():
        if valid_ids is not None and str(match_id) not in valid_ids:
            continue
        extra = json.loads(extra_json) if extra_json else {}
        ws_touches = extra.get("ws_touches")
        if not ws_touches:
            continue
        agg = team_carry_totals.setdefault(team, {"Progressive Carries": 0,
                                                    "Carries into Final Third": 0,
                                                    "Carries into Box": 0})
        for k in ("Progressive Carries", "Carries into Final Third", "Carries into Box"):
            v = ws_touches.get(k)
            if isinstance(v, (int, float)):
                agg[k] += v

    # player_match_stats' 'ws_touches' -> Passes Received/Progressive Passes
    # Received, summed across every player on a team across every match.
    player_received_totals = {}
    cur = db.execute("SELECT match_id, team, extra_json FROM player_match_stats")
    for match_id, team, extra_json in cur.fetchall():
        if valid_ids is not None and str(match_id) not in valid_ids:
            continue
        extra = json.loads(extra_json) if extra_json else {}
        ws_touches = extra.get("ws_touches")
        if not ws_touches:
            continue
        agg = player_received_totals.setdefault(team, {"Passes Received": 0,
                                                         "Progressive Passes Received": 0,
                                                         "xT Carry": 0.0,
                                                         "xT Received": 0.0})
        for k in ("Passes Received", "Progressive Passes Received", "xT Carry", "xT Received"):
            v = ws_touches.get(k)
            if isinstance(v, (int, float)):
                agg[k] += v

    records = []
    for team, g in touches.groupby("team"):
        total = len(g)
        own = int((g["_third"] == "Own third").sum())
        mid = int((g["_third"] == "Middle third").sum())
        final = int((g["_third"] == "Final third").sum())
        box = int(g["_in_box"].sum())
        carry_totals = team_carry_totals.get(team, {})
        received_totals = player_received_totals.get(team, {})
        records.append({
            "Team": team, "Total Touches": total,
            "Own Third": own, "Middle Third": mid, "Final Third": final, "Attacking Box": box,
            "Progressive Carries": carry_totals.get("Progressive Carries", 0),
            "Carries into Final Third": carry_totals.get("Carries into Final Third", 0),
            "Carries into Box": carry_totals.get("Carries into Box", 0),
            "Passes Received": received_totals.get("Passes Received", 0),
            "Progressive Passes Received": received_totals.get("Progressive Passes Received", 0),
            "Own Third %": round(own / total * 100, 1) if total else 0.0,
            "Middle Third %": round(mid / total * 100, 1) if total else 0.0,
            "Final Third %": round(final / total * 100, 1) if total else 0.0,
            "Attacking Box %": round(box / total * 100, 1) if total else 0.0,
            "xT Carry": round(received_totals.get("xT Carry", 0.0), 2),
            "xT Received": round(received_totals.get("xT Received", 0.0), 2),
        })
    return pd.DataFrame(records, columns=cols).sort_values(
        "Total Touches", ascending=False).reset_index(drop=True)


def fetch_season_touches_against_totals(db: DB, competition=None, season=None) -> pd.DataFrame:
    """
    'Against' version of the Touches table: for each team, accumulate
    the OPPONENT's touch stats from every match.
    """
    cols = ["Team", "Total Touches", "Own Third", "Middle Third", "Final Third", "Attacking Box",
            "Progressive Carries", "Carries into Final Third", "Carries into Box",
            "Passes Received", "Progressive Passes Received",
            "Own Third %", "Middle Third %", "Final Third %", "Attacking Box %",
            "xT Carry", "xT Received"]

    valid_ids = _match_ids_for_competition(db, competition, season)
    touches = fetch_touches(db)
    if touches.empty:
        return pd.DataFrame(columns=cols)
    if valid_ids is not None:
        touches = touches[touches["match_id"].astype(str).isin(valid_ids)]
        if touches.empty:
            return pd.DataFrame(columns=cols)

    touches = touches.copy()
    touches["_third"] = touches["x"].apply(_pitch_third)
    touches["_in_box"] = touches.apply(lambda r: _in_attacking_box(r["x"], r["y"]), axis=1)

    # Build opponent map from touches: match_id -> set of teams
    match_teams_map = {}
    for mid, team in touches[["match_id", "team"]].drop_duplicates().values:
        match_teams_map.setdefault(str(mid), set()).add(team)

    # Compute raw touch counts per (match_id, team)
    touch_by_match_team = {}
    for (mid, team), g in touches.groupby(["match_id", "team"]):
        total = len(g)
        own = int((g["_third"] == "Own third").sum())
        mid_t = int((g["_third"] == "Middle third").sum())
        final = int((g["_third"] == "Final third").sum())
        box = int(g["_in_box"].sum())
        touch_by_match_team[(str(mid), team)] = {
            "Total Touches": total, "Own Third": own, "Middle Third": mid_t,
            "Final Third": final, "Attacking Box": box,
        }

    # team_match_stats' 'ws_touches' by (match_id, team)
    carry_by_match_team = {}
    cur = db.execute("SELECT match_id, team, extra_json FROM team_match_stats")
    for match_id, team, extra_json in cur.fetchall():
        if valid_ids is not None and str(match_id) not in valid_ids:
            continue
        extra = json.loads(extra_json) if extra_json else {}
        ws_touches = extra.get("ws_touches")
        if not ws_touches:
            continue
        carry_by_match_team[(str(match_id), team)] = {
            k: ws_touches.get(k, 0) for k in
            ("Progressive Carries", "Carries into Final Third", "Carries into Box")
        }

    # player_match_stats' 'ws_touches' by (match_id, team)
    received_by_match_team = {}
    cur = db.execute("SELECT match_id, team, extra_json FROM player_match_stats")
    for match_id, team, extra_json in cur.fetchall():
        if valid_ids is not None and str(match_id) not in valid_ids:
            continue
        extra = json.loads(extra_json) if extra_json else {}
        ws_touches = extra.get("ws_touches")
        if not ws_touches:
            continue
        key = (str(match_id), team)
        agg = received_by_match_team.setdefault(key, {
            "Passes Received": 0, "Progressive Passes Received": 0,
            "xT Carry": 0.0, "xT Received": 0.0,
        })
        for k in ("Passes Received", "Progressive Passes Received", "xT Carry", "xT Received"):
            v = ws_touches.get(k)
            if isinstance(v, (int, float)):
                agg[k] += v

    # Assign opponent stats to each team
    against_sums = {}
    for mid_str, team_set in match_teams_map.items():
        team_list = list(team_set)
        if len(team_list) != 2:
            continue
        for i, team in enumerate(team_list):
            opponent = team_list[1 - i]
            agg = against_sums.setdefault(team, {
                "Total Touches": 0, "Own Third": 0, "Middle Third": 0,
                "Final Third": 0, "Attacking Box": 0,
                "Progressive Carries": 0, "Carries into Final Third": 0,
                "Carries into Box": 0,
                "Passes Received": 0, "Progressive Passes Received": 0,
                "xT Carry": 0.0, "xT Received": 0.0,
            })
            opp_touch = touch_by_match_team.get((mid_str, opponent), {})
            for k in ("Total Touches", "Own Third", "Middle Third", "Final Third", "Attacking Box"):
                agg[k] += opp_touch.get(k, 0)
            opp_carry = carry_by_match_team.get((mid_str, opponent), {})
            for k in ("Progressive Carries", "Carries into Final Third", "Carries into Box"):
                agg[k] += opp_carry.get(k, 0)
            opp_recv = received_by_match_team.get((mid_str, opponent), {})
            for k in ("Passes Received", "Progressive Passes Received", "xT Carry", "xT Received"):
                agg[k] += opp_recv.get(k, 0)

    if not against_sums:
        return pd.DataFrame(columns=cols)

    records = []
    for team, agg in against_sums.items():
        total = agg["Total Touches"]
        own = agg["Own Third"]
        mid_t = agg["Middle Third"]
        final = agg["Final Third"]
        box = agg["Attacking Box"]
        records.append({
            "Team": team, "Total Touches": total,
            "Own Third": own, "Middle Third": mid_t, "Final Third": final, "Attacking Box": box,
            "Progressive Carries": agg["Progressive Carries"],
            "Carries into Final Third": agg["Carries into Final Third"],
            "Carries into Box": agg["Carries into Box"],
            "Passes Received": agg["Passes Received"],
            "Progressive Passes Received": agg["Progressive Passes Received"],
            "Own Third %": round(own / total * 100, 1) if total else 0.0,
            "Middle Third %": round(mid_t / total * 100, 1) if total else 0.0,
            "Final Third %": round(final / total * 100, 1) if total else 0.0,
            "Attacking Box %": round(box / total * 100, 1) if total else 0.0,
            "xT Carry": round(agg["xT Carry"], 2),
            "xT Received": round(agg["xT Received"], 2),
        })
    return pd.DataFrame(records, columns=cols).sort_values(
        "Total Touches", ascending=False).reset_index(drop=True)


# ── Player Page: per-match match-log tables ──────────────────────────
#
# Each function below returns one DataFrame with a row PER MATCH for a
# specific player on a specific team, ordered ascending by date (oldest
# first).  Columns mirror the team-page season tables' own column sets
# (see _SCORING_STATS_COLUMNS etc.) but each row is one match's raw
# numbers, not a season sum.  An "Opponent" and "Date" column are
# prepended so the match log reads like a schedule.
#
# These are the Player Page's match-log tabs' data source -- called from
# dashboard_app._render_player_page().


def _player_match_log(db, player, team, season, namespaces, columns,
                      competition=None):
    """
    Shared plumbing for every Player Page match-log tab: one row per match
    this player appeared in (for TEAM, in SEASON), with the requested
    stat COLUMNS read from the given extra_json NAMESPACES, plus Date and
    Opponent columns prepended.  Sorted ascending by date.

    competition: optional Competition filter (None = all).
    """
    matches_df = fetch_matches(db)
    if matches_df.empty:
        return pd.DataFrame(columns=["Date", "Opponent"] + columns)
    matches_df = matches_df.copy()
    matches_df["season"] = matches_df["match_date"].apply(_season_label)
    team_matches = matches_df[
        ((matches_df["home_team"] == team) | (matches_df["away_team"] == team))
        & (matches_df["season"] == season)
    ]
    if competition is not None and competition != "Both":
        team_matches = team_matches[team_matches["competition"] == competition]
    team_matches = team_matches.sort_values("match_date")
    if team_matches.empty:
        return pd.DataFrame(columns=["Date", "Opponent"] + columns)

    records = []
    for _, m in team_matches.iterrows():
        match_id = m["match_id"]
        opponent = m["away_team"] if m["home_team"] == team else m["home_team"]
        venue = "vs" if m["home_team"] == team else "@"

        df = _fetch_player_namespaces(db, match_id, namespaces)
        if df.empty:
            continue
        row = df[(df["Team"] == team) & (df["Player"] == player)]
        if row.empty:
            continue
        row = row.iloc[0]

        rec = {"Date": m["match_date"], "Opponent": f"{venue} {opponent}"}
        for c in columns:
            val = row.get(c)
            if val is None or (isinstance(val, float) and pd.isna(val)):
                rec[c] = "-"
            elif c in _DECIMAL_STAT_COLUMNS:
                rec[c] = round(float(val), 2)
            else:
                try:
                    rec[c] = int(float(val))
                except (ValueError, TypeError):
                    rec[c] = "-"
        records.append(rec)

    return pd.DataFrame(records, columns=["Date", "Opponent"] + columns)


def fetch_player_match_log_scoring(db, player, team, season,
                                    competition=None):
    """Player Page match-log: Scoring Stats tab."""
    df = _player_match_log(
        db, player, team, season,
        ["fm_scoring", "ws_passing"],
        _SCORING_STATS_COLUMNS,
        competition=competition,
    )
    if not df.empty:
        df = _insert_g_pk_column(df)
    return df


def fetch_player_match_log_possession(db, player, team, season,
                                       competition=None):
    """Player Page match-log: Possession tab."""
    return _player_match_log(
        db, player, team, season,
        ["ws_touches"],
        _POSSESSION_COLUMNS,
        competition=competition,
    )


def fetch_player_match_log_passing(db, player, team, season,
                                    competition=None):
    """Player Page match-log: Passing tab."""
    return _player_match_log(
        db, player, team, season,
        ["ws_passing", "fm_line_breaking_passes"],
        _PASSING_COLUMNS,
        competition=competition,
    )


def fetch_player_match_log_defensive(db, player, team, season,
                                      competition=None):
    """Player Page match-log: Defensive Actions tab."""
    return _player_match_log(
        db, player, team, season,
        ["ws_defensive"],
        _DEFENSIVE_ACTIONS_COLUMNS,
        competition=competition,
    )


def fetch_player_match_log_defensive_locations(db, player, team, season,
                                                competition=None):
    """Player Page match-log: Defensive Action Locations tab."""
    return _player_match_log(
        db, player, team, season,
        ["ws_defensive_locations"],
        _DEFENSIVE_LOCATIONS_COLUMNS,
        competition=competition,
    )


def fetch_player_matches(db, player, team, season, competition=None):
    """
    List of (match_id, date, opponent_label) for a player's appearances
    this season - used by the Player Page's match-selector dropdowns for
    the per-match viz section.
    """
    matches_df = fetch_matches(db)
    if matches_df.empty:
        return []
    matches_df = matches_df.copy()
    matches_df["season"] = matches_df["match_date"].apply(_season_label)
    team_matches = matches_df[
        ((matches_df["home_team"] == team) | (matches_df["away_team"] == team))
        & (matches_df["season"] == season)
    ]
    if competition is not None and competition != "Both":
        team_matches = team_matches[team_matches["competition"] == competition]
    team_matches = team_matches.sort_values("match_date")

    result = []
    for _, m in team_matches.iterrows():
        match_id = m["match_id"]
        # Check this player actually played in this match
        cur = db.execute(
            "SELECT 1 FROM player_match_stats WHERE match_id = ? AND team = ? AND player = ?",
            (str(match_id), team, player),
        )
        if cur.fetchone() is None:
            continue
        opponent = m["away_team"] if m["home_team"] == team else m["home_team"]
        venue = "vs" if m["home_team"] == team else "@"
        label = f"{venue} {opponent} ({m['match_date']})"
        result.append((match_id, m["match_date"], label))
    return result


def fetch_player_team_seasons(db: DB, player: str) -> list:
    """
    Every (team, season) pair a player has appeared in, derived from
    player_match_stats joined with matches.  Returns a list of dicts:
        [{"team": "Man Utd", "season": "2026-27", "appearances": 15}, ...]
    sorted by season descending then team alphabetically.  Used by the
    Player Page to let the team context switch when the season changes
    (a player who transferred mid-career has different teams in different
    seasons).
    """
    matches_df = fetch_matches(db)
    if matches_df.empty:
        return []
    matches_df = matches_df.copy()
    matches_df["season"] = matches_df["match_date"].apply(_season_label)

    cur = db.execute(
        "SELECT DISTINCT match_id, team FROM player_match_stats WHERE player = ?",
        (player,),
    )
    player_rows = cur.fetchall()
    if not player_rows:
        return []

    # Build a mapping of match_id -> season
    mid_to_season = dict(zip(
        matches_df["match_id"].astype(str),
        matches_df["season"],
    ))

    from collections import Counter
    team_season_counts = Counter()
    for match_id, team in player_rows:
        season = mid_to_season.get(str(match_id))
        if season:
            team_season_counts[(team, season)] += 1

    result = []
    for (team, season), count in team_season_counts.items():
        if not _is_man_utd(team) and season in _HIDDEN_SEASONS:
            continue
        result.append({"team": team, "season": season, "appearances": count})

    result.sort(key=lambda r: (r["season"], r["team"]), reverse=True)
    return result


# ============================================================
# Team Page — Per-Match Log tables (one row per match for a
# single team, with Date / Opponent / H/A context columns)
# ============================================================

def _team_match_context(db: DB, team, season, competition=None):
    """
    Build a list of dicts with per-match context for *team* in *season*:
    match_id, Date, Opponent, H/A — ordered oldest-first.  Callers merge
    their category-specific stats into this context.
    """
    matches = fetch_matches(db)
    if matches.empty:
        return []
    scope = matches[
        ((matches["home_team"] == team) | (matches["away_team"] == team))
    ].copy()
    scope["_season"] = scope["match_date"].apply(_season_label)
    scope = scope[scope["_season"] == season]
    if competition is not None:
        scope = scope[scope["competition"] == competition]
    scope = scope.sort_values("match_date")
    rows = []
    for _, r in scope.iterrows():
        is_home = r["home_team"] == team
        opponent = r["away_team"] if is_home else r["home_team"]
        rows.append({
            "match_id": str(r["match_id"]),
            "Date": r["match_date"],
            "Opponent": opponent,
            "H/A": "H" if is_home else "A",
        })
    return rows


def fetch_team_match_log_shots(db: DB, team, season, competition=None,
                               against=False) -> pd.DataFrame:
    """
    Per-match shot stats for *team* — one row per match with
    Date / Opponent / H/A / Shots / Goals / Total xG.
    against=True shows the OPPONENT's shot stats for each match instead.
    """
    ctx = _team_match_context(db, team, season, competition)
    if not ctx:
        return pd.DataFrame()
    ctx_ids = {r["match_id"] for r in ctx}

    shots = fetch_shots(db)
    if shots.empty:
        return pd.DataFrame()

    matches_meta = fetch_matches(db)[["match_id", "home_team", "away_team"]]
    merged = shots.merge(matches_meta, on="match_id", how="inner")
    merged["match_id"] = merged["match_id"].astype(str)
    merged = merged[merged["match_id"].isin(ctx_ids)]

    if against:
        # For "against": attribute each shot to the OPPONENT it was taken against
        def _opp(r):
            if r["team"] == r["home_team"]:
                return r["away_team"]
            if r["team"] == r["away_team"]:
                return r["home_team"]
            return None
        merged["_target_team"] = merged.apply(_opp, axis=1)
        merged = merged.dropna(subset=["_target_team"])
        group_col = "_target_team"
    else:
        group_col = "team"
        merged = merged[merged["team"] == team]

    if against:
        merged = merged[merged["_target_team"] == team]

    agg = (merged.groupby("match_id")
           .agg(Shots=("id", "size"),
                Goals=("outcome", lambda s: int((s == "Goal").sum())),
                **{"Total xG": ("xg", "sum")})
           .reset_index())
    agg["Total xG"] = agg["Total xG"].round(2)
    agg["match_id"] = agg["match_id"].astype(str)

    ctx_df = pd.DataFrame(ctx)
    result = ctx_df.merge(agg, on="match_id", how="left")
    for c in ("Shots", "Goals"):
        result[c] = result[c].fillna(0).astype(int)
    result["Total xG"] = result["Total xG"].fillna(0.0).round(2)

    # Pull possession % for the team from team_match_stats
    poss_map = {}  # match_id -> possession value
    cur = db.execute(
        "SELECT match_id, team, extra_json FROM team_match_stats"
    )
    for mid, tms_team, extra_json in cur.fetchall():
        mid_str = str(mid)
        if mid_str not in ctx_ids:
            continue
        if tms_team != team:
            continue
        extra = json.loads(extra_json) if extra_json else {}
        totals = _team_match_totals(extra)
        poss = totals.get("Ball possession")
        if poss is not None:
            poss_map[mid_str] = poss
    result["Poss%"] = result["match_id"].map(poss_map)

    return result[["Date", "Opponent", "H/A", "Poss%", "Shots", "Goals", "Total xG"]].reset_index(drop=True)


def fetch_team_match_log_passing(db: DB, team, season, competition=None,
                                 against=False) -> pd.DataFrame:
    """
    Per-match passing stats for *team* — one row per match.
    against=True shows the opponent's passing stats for each match.
    """
    ctx = _team_match_context(db, team, season, competition)
    if not ctx:
        return pd.DataFrame()
    ctx_ids = {r["match_id"] for r in ctx}

    # Build per-(match_id, team) passing sums from player_match_stats
    match_team_passing = {}
    cur = db.execute("SELECT match_id, team, extra_json FROM player_match_stats")
    for match_id, pteam, extra_json in cur.fetchall():
        mid = str(match_id)
        if mid not in ctx_ids:
            continue
        extra = json.loads(extra_json) if extra_json else {}
        passing = extra.get("ws_passing")
        if not passing:
            continue
        agg = match_team_passing.setdefault(mid, {}).setdefault(pteam, {})
        for k, v in passing.items():
            if isinstance(v, (int, float)):
                agg[k] = agg.get(k, 0) + v

    # Resolve which team's stats to show per match
    ctx_df = pd.DataFrame(ctx)
    records = []
    for _, row in ctx_df.iterrows():
        mid = row["match_id"]
        match_data = match_team_passing.get(mid, {})
        if against:
            opp = row["Opponent"]
            stats = match_data.get(opp, {})
        else:
            stats = match_data.get(team, {})
        completed = stats.get("Passes Completed", 0)
        attempted = stats.get("Passes Attempted", 0)
        crosses_c = stats.get("Crosses Completed", 0)
        crosses_a = stats.get("Crosses Attempted", 0)
        records.append({
            "Date": row["Date"], "Opponent": row["Opponent"], "H/A": row["H/A"],
            "Completed": completed, "Attempted": attempted,
            "Completion %": round(completed / attempted * 100, 1) if attempted else 0.0,
            "Forward": stats.get("Passes Forward", 0),
            "Crosses Att": crosses_a, "Crosses Comp": crosses_c,
            "Cross %": round(crosses_c / crosses_a * 100, 1) if crosses_a else 0.0,
            "into Final 1/3": stats.get("Passes into Final 1/3", 0),
            "into Box": stats.get("Passes into the Box", 0),
            "Progressive": stats.get("Progressive Passes", 0),
            "Shot Assists": stats.get("Shot Assists", 0),
            "SCA": stats.get("SCA", 0),
        })
    return pd.DataFrame(records)


def fetch_team_match_log_touches(db: DB, team, season, competition=None,
                                 against=False) -> pd.DataFrame:
    """
    Per-match touches/carries stats for *team* — one row per match.
    against=True shows the opponent's touch stats for each match.
    """
    ctx = _team_match_context(db, team, season, competition)
    if not ctx:
        return pd.DataFrame()
    ctx_ids = {r["match_id"] for r in ctx}

    # Raw touches from the touches table
    touches_all = fetch_touches(db)
    touch_by_match_team = {}
    if not touches_all.empty:
        touches_all = touches_all.copy()
        touches_all["match_id"] = touches_all["match_id"].astype(str)
        touches_all = touches_all[touches_all["match_id"].isin(ctx_ids)]
        touches_all["_third"] = touches_all["x"].apply(_pitch_third)
        touches_all["_in_box"] = touches_all.apply(
            lambda r: _in_attacking_box(r["x"], r["y"]), axis=1)
        for (mid, t), g in touches_all.groupby(["match_id", "team"]):
            touch_by_match_team[(str(mid), t)] = {
                "Total Touches": len(g),
                "Own Third": int((g["_third"] == "Own third").sum()),
                "Middle Third": int((g["_third"] == "Middle third").sum()),
                "Final Third": int((g["_third"] == "Final third").sum()),
                "Attacking Box": int(g["_in_box"].sum()),
            }

    # Carry stats from team_match_stats 'ws_touches'
    carry_by_match_team = {}
    cur = db.execute("SELECT match_id, team, extra_json FROM team_match_stats")
    for match_id, t, extra_json in cur.fetchall():
        mid = str(match_id)
        if mid not in ctx_ids:
            continue
        extra = json.loads(extra_json) if extra_json else {}
        ws = extra.get("ws_touches")
        if ws:
            carry_by_match_team[(mid, t)] = {
                k: ws.get(k, 0) for k in
                ("Progressive Carries", "Carries into Final Third", "Carries into Box")
            }

    # Passes received from player_match_stats 'ws_touches'
    recv_by_match_team = {}
    cur = db.execute("SELECT match_id, team, extra_json FROM player_match_stats")
    for match_id, t, extra_json in cur.fetchall():
        mid = str(match_id)
        if mid not in ctx_ids:
            continue
        extra = json.loads(extra_json) if extra_json else {}
        ws = extra.get("ws_touches")
        if not ws:
            continue
        key = (mid, t)
        agg = recv_by_match_team.setdefault(key, {
            "Passes Received": 0, "Progressive Passes Received": 0,
        })
        for k in ("Passes Received", "Progressive Passes Received"):
            v = ws.get(k)
            if isinstance(v, (int, float)):
                agg[k] += v

    ctx_df = pd.DataFrame(ctx)
    records = []
    for _, row in ctx_df.iterrows():
        mid = row["match_id"]
        lookup_team = row["Opponent"] if against else team
        t = touch_by_match_team.get((mid, lookup_team), {})
        c = carry_by_match_team.get((mid, lookup_team), {})
        r = recv_by_match_team.get((mid, lookup_team), {})
        total = t.get("Total Touches", 0)
        records.append({
            "Date": row["Date"], "Opponent": row["Opponent"], "H/A": row["H/A"],
            "Touches": total,
            "Own 1/3": t.get("Own Third", 0),
            "Mid 1/3": t.get("Middle Third", 0),
            "Final 1/3": t.get("Final Third", 0),
            "Att Box": t.get("Attacking Box", 0),
            "Prog Carries": c.get("Progressive Carries", 0),
            "Carries Final 1/3": c.get("Carries into Final Third", 0),
            "Carries Box": c.get("Carries into Box", 0),
            "Pass Recv": r.get("Passes Received", 0),
            "Prog Pass Recv": r.get("Progressive Passes Received", 0),
        })
    return pd.DataFrame(records)


def fetch_team_match_log_team_style(db: DB, team, season, competition=None,
                                    against=False) -> pd.DataFrame:
    """
    Per-match Team Style stats for *team* — one row per match.
    against=True shows the opponent's Team Style stats for each match.
    """
    ctx = _team_match_context(db, team, season, competition)
    if not ctx:
        return pd.DataFrame()
    ctx_ids = {r["match_id"] for r in ctx}

    # team_match_stats for ws_totals + fm_totals
    tms_data = {}  # (match_id, team) -> stats dict
    cur = db.execute("SELECT match_id, team, extra_json FROM team_match_stats")
    for match_id, t, extra_json in cur.fetchall():
        mid = str(match_id)
        if mid not in ctx_ids:
            continue
        extra = json.loads(extra_json) if extra_json else {}
        ws = extra.get("ws_totals", {})
        fm = extra.get("fm_totals", {})
        tms_data[(mid, t)] = {
            "Field Tilt %": ws.get("Field Tilt %"),
            "PPDA": ws.get("PPDA"),
            "10+ Pass Seq": ws.get("10+ Pass Sequences"),
            "Pass/Seq": ws.get("Avg Passes per Sequence"),
            "Deep Comp": ws.get("Deep Completions"),
            "Def Line (m)": ws.get("Defensive Action Height (m)"),
            "Sprints": fm.get("Number of sprints"),
        }

    # Line breaking passes from player_match_stats
    lbp_data = {}  # (match_id, team) -> total
    cur = db.execute("SELECT match_id, team, extra_json FROM player_match_stats")
    for match_id, t, extra_json in cur.fetchall():
        mid = str(match_id)
        if mid not in ctx_ids:
            continue
        extra = json.loads(extra_json) if extra_json else {}
        lbp = extra.get("fm_line_breaking_passes", {})
        v = lbp.get("Line Breaking Passes")
        if isinstance(v, (int, float)):
            lbp_data[(mid, t)] = lbp_data.get((mid, t), 0) + v

    ctx_df = pd.DataFrame(ctx)
    records = []
    for _, row in ctx_df.iterrows():
        mid = row["match_id"]
        lookup_team = row["Opponent"] if against else team
        s = tms_data.get((mid, lookup_team), {})
        lbp = lbp_data.get((mid, lookup_team), 0)

        def _fmt(v):
            if v is None:
                return None
            try:
                return round(float(v), 1)
            except (TypeError, ValueError):
                return None

        records.append({
            "Date": row["Date"], "Opponent": row["Opponent"], "H/A": row["H/A"],
            "Field Tilt %": _fmt(s.get("Field Tilt %")),
            "PPDA": _fmt(s.get("PPDA")),
            "10+ Pass Seq": s.get("10+ Pass Seq"),
            "Pass/Seq": _fmt(s.get("Pass/Seq")),
            "Deep Comp": s.get("Deep Comp"),
            "Def Line (m)": _fmt(s.get("Def Line (m)")),
            "Sprints": s.get("Sprints"),
            "Line Break Pass": lbp if lbp else 0,
        })
    return pd.DataFrame(records)
