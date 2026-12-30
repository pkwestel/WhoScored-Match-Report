"""
dashboard_app.py
=================
Read-only season dashboard over the history database (see history_db.py) -
this is the "website" half of the setup. It has NO scraping code at all and
never touches WhoScored/FotMob directly, which is deliberate: it's the piece
meant to actually be deployed somewhere public (Streamlit Community Cloud),
so it can't carry the real-browser/Chrome requirement that makes the
scraping side hard to host in the cloud. All it does is read whatever's
already been published into the database by combined_streamlit_app.py's
"Save to Database" step, which stays local/manual (see project chat history
for why).

Local use:
    pip install streamlit pandas
    streamlit run dashboard_app.py

Deploying to Streamlit Community Cloud:
    1. Push this file, history_db.py, pitch_viz.py, app_logo.py, and
       kwest_thoughts_logo_v3.png to the GitHub repo - that's it, it does
       NOT need whoscored_report.py, fotmob_report.py, selenium, or any of
       the scraping dependencies. (pitch_viz.py used to import
       whoscored_report.py just to read two float constants, which
       transitively required the entire selenium/fake_useragent scraper
       stack just to draw a pitch - that constant is now duplicated
       directly inside pitch_viz.py instead, so this app's dependency list
       stays genuinely minimal. See pitch_viz.py's own docstring for the
       full story.) pitch_viz.plot_touch_map() (the Season Touch Map tab)
       needs scipy - make sure requirements.txt includes it.
    2. On share.streamlit.io, deploy pointed at this file.
    3. In the app's "Secrets" settings, set:
           DATABASE_URL = "postgresql://user:pass@host:port/dbname"
       (your hosted Postgres connection string - Supabase/Neon/etc. give you
       this after you create a database). Locally, DATABASE_URL can just be
       unset - it falls back to a local history.db SQLite file.

PAGE ROUTING
------------
This is a single-page Streamlit script (no multipage app), so "clicking a
match" to open its full report is done with a plain URL query parameter -
st.query_params["match_id"] - rather than a real second page. The Fixtures
tab's "Report" column is a clickable link pointing at "?match_id=<id>" on
this same app; when that param is present, the WHOLE normal tabbed
dashboard is replaced by _render_match_detail()'s single-match view instead
(see the dispatch at the bottom of this file) - there's no in-between state
where both are visible at once.
"""

import html
import datetime
import functools
import base64
import io
import os
import re
from urllib.parse import quote, urlencode

import matplotlib.pyplot as plt
import pandas as pd
import streamlit as st

import history_db as hdb
import pitch_viz
from pitch_viz import (plot_pass_map, plot_carry_map, plot_touch_map, plot_shot_map,
                       plot_match_shot_map,
                       PASS_CATEGORY_COLORS, CARRY_CATEGORY_COLORS, TITLE_COLOR,
                       HOME_TEAM_COLOR, AWAY_TEAM_COLOR)
from app_logo import logo_img_tag

st.set_page_config(page_title="Match History Dashboard", layout="wide")

# ── xT lookup (duplicated from whoscored_report.py so this app stays
#    deployable without the scraping stack — see module docstring) ──
_XT_GRID = [
    [0.00638303,0.00779616,0.00844854,0.00977659,0.01126267,0.01248344,
     0.01248344,0.01126267,0.00977659,0.00844854,0.00779616,0.00638303],
    [0.00750072,0.00878589,0.01001761,0.01150012,0.01312345,0.01450953,
     0.01450953,0.01312345,0.01150012,0.01001761,0.00878589,0.00750072],
    [0.00875940,0.01062399,0.01245648,0.01468837,0.01651665,0.01832377,
     0.01832377,0.01651665,0.01468837,0.01245648,0.01062399,0.00875940],
    [0.01081895,0.01271548,0.01533726,0.01865838,0.02212843,0.02523508,
     0.02523508,0.02212843,0.01865838,0.01533726,0.01271548,0.01081895],
    [0.01353,0.01592,0.02052,0.02611,0.03205,0.03781,
     0.03781,0.03205,0.02611,0.02052,0.01592,0.01353],
    [0.01733,0.02141,0.02874,0.03862,0.05150,0.06398,
     0.06398,0.05150,0.03862,0.02874,0.02141,0.01733],
    [0.02400,0.03261,0.04581,0.06711,0.10580,0.16388,
     0.16388,0.10580,0.06711,0.04581,0.03261,0.02400],
    [0.03157,0.04347,0.07021,0.11526,0.21511,0.43304,
     0.43304,0.21511,0.11526,0.07021,0.04347,0.03157],
]
_XT_ROWS = len(_XT_GRID)       # 8
_XT_COLS = len(_XT_GRID[0])    # 12


def _xt_value(x, y):
    """xT grid lookup for 0-100 normalised WhoScored coords."""
    x = max(0.0, min(float(x), 99.999))
    y = max(0.0, min(float(y), 99.999))
    return _XT_GRID[int(x / 100 * _XT_ROWS)][int(y / 100 * _XT_COLS)]


def _sum_xt(passes_df, completed_only=True):
    """Sum of positive xT deltas for a DataFrame of passes."""
    df = passes_df
    if completed_only and "completed" in df.columns:
        df = df[df["completed"] == 1]
    if df.empty:
        return 0.0
    total = 0.0
    for _, r in df.iterrows():
        delta = _xt_value(r["endX"], r["endY"]) - _xt_value(r["x"], r["y"])
        if delta > 0:
            total += delta
    return round(total, 2)


def _database_url():
    # st.secrets works once deployed on Streamlit Community Cloud; the
    # try/except is just because st.secrets raises if no secrets.toml
    # exists at all (e.g. running this locally without one).
    try:
        if "DATABASE_URL" in st.secrets:
            return st.secrets["DATABASE_URL"]
    except Exception:
        pass
    return os.environ.get("DATABASE_URL", "sqlite:///history.db")


@st.cache_resource
def get_db():
    db = hdb.get_db(_database_url())
    hdb.init_schema(db)
    return db


db = get_db()


# ============================================================
# Shared helpers (used by both the normal tabbed dashboard AND the
# single-match detail view, so they're all defined up front before either
# one runs)
# ============================================================
# FotMob shot "situation" -> a friendlier display label, for the season
# Shots tab's dropdown/tables. Confirmed against a real shot map
# (fotmob_raw_5795368.json): RegularPlay, SetPiece, FromCorner, Penalty,
# FreeKick, FastBreak, and ThrowInSetPiece all actually occur. Duplicated
# here (rather than imported from fotmob_report.py) for the same reason
# pitch_viz.py duplicates PITCH_LEN_M/PITCH_WID_M instead of importing
# whoscored_report.py for them - see this module's own docstring: importing
# fotmob_report.py would pull in its top-level selenium/utils.driver
# imports, which broke a real Streamlit Cloud deploy once already.
_SITUATION_DISPLAY_MAP = {
    "RegularPlay": "Open Play",
    "SetPiece": "Set Piece",
    "FromCorner": "Corner",
    "Penalty": "Penalty",
    "FreeKick": "Free Kick",
    "FastBreak": "Fast Break",
    "ThrowInSetPiece": "Throw-In Set Piece",
    "Unknown": "Unknown",
}

# Situation values that shouldn't be offered as their own filter option in
# the season Shots tab's dropdown - "Unknown" covers shots saved with a
# missing/garbled situation (including old rows saved before upsert_shots()
# started sanitizing this - see history_db.py), and "IndividualPlay" was a
# one-off request to keep it out of the picker too. Their shots are still
# counted normally under "All situations" - this only hides them as a
# selectable category, it doesn't drop the underlying shot data.
_HIDDEN_SITUATIONS = {"Unknown", "IndividualPlay"}


def _situation_display_name(raw):
    """Friendly label for a raw FotMob shot 'situation' value - see
    _SITUATION_DISPLAY_MAP above. Falls back to spacing out an unrecognized
    CamelCase value ('SomeNewType' -> 'Some New Type') rather than showing
    it raw, in case FotMob adds a new situation type later."""
    if raw in _SITUATION_DISPLAY_MAP:
        return _SITUATION_DISPLAY_MAP[raw]
    return re.sub(r"(?<!^)(?=[A-Z])", " ", raw) if isinstance(raw, str) else str(raw)


def _no_scroll_height(df) -> int:
    """
    st.dataframe defaults to a fixed height (~400px) regardless of row
    count, which forces its OWN internal scrollbar on any table with more
    than about a dozen rows - e.g. the League Table or a season Team Stats
    table, where every row is a team and there usually aren't more than
    20-ish of them. Sizing the table to its exact content height instead
    means the table itself never scrolls - the PAGE scrolls to reach the
    bottom of a tall table instead, per the requested behavior. ~35px per
    row (Streamlit's own default row height) + ~38px for the header, with
    a few px of border padding on top.
    """
    return int(len(df) + 1) * 35 + 3


def _split_team_total_row(df):
    """
    Splits a 'Team Total'-terminated DataFrame (see _player_category_table()/
    _fetch_team_season_category_table() in history_db.py) into (sortable_df,
    total_row) - every real player row, and the single 'Team Total' summary
    row on its own. Returns (df, df.iloc[0:0]) unchanged (an empty total_row)
    if df has no 'Player' column or no 'Team Total' row at all, so a caller
    can use this unconditionally without checking first.
    """
    if "Player" not in df.columns:
        return df, df.iloc[0:0]
    is_total = df["Player"] == "Team Total"
    if not is_total.any():
        return df, df.iloc[0:0]
    return df[~is_total].reset_index(drop=True), df[is_total].reset_index(drop=True)


def _render_pinned_team_total_row(columns, total_row, decimal_cols=()):
    """
    Renders the 'Team Total' row (see _split_team_total_row()) as its own
    small, headerless HTML table directly beneath a sortable st.dataframe -
    used for the Team Page's Possession/Passing/Defensive Actions/
    Defensive Action Locations tables specifically because st.dataframe's
    own native column-header click-to-sort (see _render_team_page()'s
    per-category loop) has no way to exclude one row from being reordered
    along with everything else. Splitting the summary row out into this
    separate, fixed table - shaded a bit darker (#e2e5ea, the same shade
    _render_grouped_stats_table() uses for its own group-header row) so
    it visually reads as a footer rather than just another player - keeps
    it pinned to the very bottom no matter how the table above is sorted,
    the same guarantee _render_grouped_stats_table()'s own Team-Total-
    pinning already gives General Stats/Playing Time.

    columns is the sortable table's OWN column order (so this footer's
    cells line up in the same left-to-right order), and decimal_cols is
    the same "these columns show 2 decimal places" set _render_grouped_
    stats_table() takes - everything else renders as a plain int/string.
    Renders nothing if total_row is empty.
    """
    if total_row.empty:
        return
    r = total_row.iloc[0]
    cells = []
    for col in columns:
        val = r[col]
        align = "left" if col == "Player" else "right"
        if pd.isna(val):
            cell_html = "-"
        elif col in decimal_cols and isinstance(val, (int, float)) and not isinstance(val, bool):
            cell_html = f"{val:.2f}"
        else:
            cell_html = html.escape(str(val))
        weight = "font-weight:600;" if col == "Player" else ""
        cells.append(
            f'<td style="padding:6px 14px; border:1px solid #ccc; text-align:{align}; '
            f'white-space:nowrap; {weight}">{cell_html}</td>'
        )
    st.markdown(f"""
    <div style="overflow-x:auto;">
        <table style="border-collapse:collapse; font-size:0.95em; width:100%;">
            <tbody><tr style="background:#e2e5ea; color:#333;">{"".join(cells)}</tr></tbody>
        </table>
    </div>
    """, unsafe_allow_html=True)


def _render_shooting_table(shooting_df, sort_key="shooting", team_for_player_links=None):
    """
    Custom HTML table for the Shooting stats table, with sortable column
    headers (same _apply_sort_from_query()/_build_sort_href() mechanism as
    General Stats) and per-cell color coding on the G-NPxG column:
    dark green when > 0.00 (outscoring xG), dark red when < 0.00
    (underscoring xG), default color when exactly 0.00.

    The 'Team Total' row is pinned at the bottom, excluded from sorting,
    same as every other table on this page.
    """
    if shooting_df.empty:
        return

    # Split out the Team Total row before sorting
    is_total = shooting_df["Player"] == "Team Total"
    if is_total.any():
        total_row = shooting_df[is_total]
        sortable_rows = shooting_df[~is_total]
    else:
        total_row = shooting_df.iloc[0:0]
        sortable_rows = shooting_df

    sortable_rows, active_column, active_direction = _apply_sort_from_query(sortable_rows, sort_key)
    df = pd.concat([sortable_rows, total_row], ignore_index=True)

    columns = list(df.columns)
    _DECIMAL_COLS = {"NPxG", "PS-xG", "NPxG (Per 90)", "Shots (Per 90)", "xG/Shot", "G-NPxG"}

    # Header row
    header_cells = []
    for col in columns:
        align = "left" if col in ("Player", "Position") else "right"
        style = (f'padding:6px 14px; border:1px solid #ddd; background:#f0f2f6; color:#333; '
                 f'text-align:{align}; white-space:nowrap; position:sticky; top:0; z-index:2;')
        if col in ("Player",):
            style += ' position:sticky; left:0; top:0; z-index:3;'
        label = html.escape(col)
        if col not in ("Player", "Position"):
            if col == active_column:
                next_dir = "asc" if active_direction == "desc" else "desc"
                arrow = " ▲" if active_direction == "asc" else " ▼"
            else:
                numeric = pd.to_numeric(df[col], errors="coerce")
                is_numeric = numeric.notna().sum() == df[col].notna().sum()
                next_dir = "desc" if is_numeric else "asc"
                arrow = ""
            href = _build_sort_href(sort_key, col, next_dir)
            header_cells.append(
                f'<th style="{style} cursor:pointer;">'
                f'<a href="{href}" target="_self" '
                f'style="color:inherit; text-decoration:none; display:block;">{label}{arrow}</a></th>'
            )
        else:
            header_cells.append(f'<th style="{style}">{label}</th>')

    # Body rows
    body_rows = []
    for idx, (_, r) in enumerate(df.iterrows()):
        is_total_row = (str(r.get("Player", "")) == "Team Total")
        bg = "background:#e2e5ea;" if is_total_row else ""
        cells = []
        for col in columns:
            val = r[col]
            align = "left" if col in ("Player", "Position") else "right"
            extra_style = ""
            if pd.isna(val):
                cell_html = "-"
            elif col == "Conversion" and isinstance(val, (int, float)) and not isinstance(val, bool):
                cell_html = f"{val:.1f}%"
            elif col in _DECIMAL_COLS and isinstance(val, (int, float)) and not isinstance(val, bool):
                cell_html = f"{val:.2f}"
                # G-NPxG color coding
                if col == "G-NPxG":
                    if val > 0.005:
                        extra_style = "color:#1a7a1a;"  # dark green
                    elif val < -0.005:
                        extra_style = "color:#b91c1c;"  # dark red
            else:
                cell_html = html.escape(str(val))
            # Player links
            if (col == "Player" and team_for_player_links
                    and str(val) != "Team Total" and not pd.isna(val)):
                player_url = _player_page_url(val, team_for_player_links)
                if player_url:
                    cell_html = (f'<a href="{player_url}" target="_self" '
                                 f'style="color:#4a9eff; text-decoration:underline;">'
                                 f'{cell_html}</a>')
            weight = "font-weight:600;" if col == "Player" and is_total_row else ""
            sticky = ""
            if col == "Player":
                sticky_bg = "background:#e2e5ea;" if is_total_row else "background:#fff;"
                sticky = f' position:sticky; left:0; z-index:1; {sticky_bg}'
            cells.append(
                f'<td style="padding:6px 14px; border:1px solid #ddd; text-align:{align}; '
                f'white-space:nowrap; {bg}{weight}{extra_style}{sticky}">{cell_html}</td>'
            )
        body_rows.append(f"<tr>{''.join(cells)}</tr>")

    st.markdown(f"""
    <div style="overflow:auto; max-height:520px;">
        <table style="border-collapse:collapse; font-size:0.95em;">
            <thead><tr>{"".join(header_cells)}</tr></thead>
            <tbody>{"".join(body_rows)}</tbody>
        </table>
    </div>
    """, unsafe_allow_html=True)


# Cosmetic-only team name overrides for display - the DB's own stored team
# key (matches.home_team/away_team and every other team-keyed column) stays
# whatever WhoScored's own scrape produced ("Porto"), since that's what
# every join/filter/URL-lookup in this app keys off of - see combined_
# report.TEAM_NAME_ALIASES's own docstring for why FotMob's fuller names
# ("FC Porto") aren't used as the storage key. This dict is purely "what
# string does a human see", applied at the last possible moment (right
# before a name is drawn/linked/shown), NEVER before a name is used to
# filter/fetch/build a URL - _display_team_name() must only ever wrap the
# text a widget/table/chart actually renders, not the value passed back
# into any hdb.fetch_*()/query-param call.
TEAM_DISPLAY_NAMES = {
    "Man Utd": "Manchester United",
    "Man City": "Manchester City",
    "Hull": "Hull City",
    "Bayern": "Bayern Munich",
    "Porto": "FC Porto",
    "RBL": "RB Leipzig",
    "Shakhtar": "Shakhtar Donetsk",
}


def _display_team_name(team_name):
    """Cosmetic rename for display only - see TEAM_DISPLAY_NAMES above."""
    return TEAM_DISPLAY_NAMES.get(team_name, team_name)


# Three-letter club codes for the Player Stats tab's 'Team' column (a full
# name like 'Nottingham Forest' next to every single player row on a
# league-wide leaderboard takes up a lot of width for not much benefit -
# same "human-friendly, storage stays untouched" cosmetic-only pattern as
# TEAM_DISPLAY_NAMES above, just a shorter code instead of a renamed
# string). Keyed by whatever this app's OWN raw stored team name is
# (WhoScored's own spelling, confirmed against every match saved so far in
# this project) - _team_abbreviation() below also checks the cosmetic
# display name as a second lookup, then falls back to an auto-generated
# code for any club not yet in this dict, so a brand-new team never shows
# blank - just add its real entry here once it comes up, same as every
# other "extend as needed" table in this project (TEAM_NAME_ALIASES,
# TEAM_DISPLAY_NAMES).
TEAM_ABBREVIATIONS = {
    # Premier League
    "Arsenal": "ARS", "Aston Villa": "AVL", "Bournemouth": "BOU",
    "AFC Bournemouth": "BOU", "Brentford": "BRE", "Brighton": "BHA",
    "Chelsea": "CHE", "Crystal Palace": "CRY", "Everton": "EVE",
    "Fulham": "FUL", "Ipswich": "IPS", "Ipswich Town": "IPS",
    "Leicester": "LEI", "Leicester City": "LEI", "Liverpool": "LIV",
    "Man City": "MCI", "Manchester City": "MCI", "Man Utd": "MUN",
    "Manchester United": "MUN", "Newcastle": "NEW", "Newcastle United": "NEW",
    "Nottingham Forest": "NFO", "Southampton": "SOU", "Tottenham": "TOT",
    "Tottenham Hotspur": "TOT", "Spurs": "TOT", "West Ham": "WHU",
    "West Ham United": "WHU", "Wolves": "WOL", "Wolverhampton Wanderers": "WOL",
    "Sunderland": "SUN", "Burnley": "BUR", "Leeds": "LEE", "Leeds United": "LEE",
    "Coventry": "COV", "Hull": "HUL",
    # Champions League / European clubs seen in this project so far
    "Barcelona": "BAR", "Feyenoord": "FEY", "Atletico": "ATM",
    "Atletico Madrid": "ATM", "Sporting": "SCP", "Sporting CP": "SCP",
    "Galatasaray": "GAL", "Real Madrid": "RMA", "Inter": "INT",
    "Porto": "POR", "FC Porto": "POR", "Borussia Dortmund": "BVB",
    "Villarreal": "VIL", "Lille": "LIL", "Real Betis": "BET",
    "AEK Athens": "AEK", "LASK": "LAS", "Club Brugge": "BRU",
    "Shakhtar": "SHK", "Shakhtar Donetsk": "SHK", "PSV Eindhoven": "PSV",
}


def _team_abbreviation(team_name):
    """
    3-letter club code for display - see TEAM_ABBREVIATIONS above. Checks
    the raw stored name first, then the cosmetic _display_team_name()
    version (covers a dict entry keyed by the FotMob-style name rather
    than the raw one), then falls back to the first 3 letters of the name
    (stripped of spaces, uppercased) - a genuinely unknown club still gets
    a plausible-looking 3-letter code instead of blank/None, and is a
    1-line fix to add properly once it turns up for real.
    """
    if not team_name or (isinstance(team_name, float) and pd.isna(team_name)):
        return ""
    if team_name in TEAM_ABBREVIATIONS:
        return TEAM_ABBREVIATIONS[team_name]
    display = _display_team_name(team_name)
    if display in TEAM_ABBREVIATIONS:
        return TEAM_ABBREVIATIONS[display]
    letters = "".join(ch for ch in str(team_name) if ch.isalpha())
    return letters[:3].upper() if letters else str(team_name)[:3].upper()


def _team_page_url(team_name):
    """
    Relative '?team=<url-encoded name>' link to a team's Team Page (see
    _render_team_page()'s own dispatch at the bottom of this module - same
    'no multipage app, swap the page via a query param' pattern as
    _render_match_detail()'s '?match_id=<id>'). Works for ANY team name,
    including one that's never been seen before (a brand new fixture's
    team) - there's no separate registry of "known" teams to keep in sync,
    the link is just built from whatever string is already in the table
    being rendered. Returns None for a missing/blank name.
    """
    if not team_name or (isinstance(team_name, float) and pd.isna(team_name)):
        return None
    return f"?team={quote(str(team_name))}"


def _player_page_url(player_name, team_name):
    """
    Relative '?player=<url-encoded name>&team=<url-encoded team>' link to a
    player's Player Page - same query-param routing pattern as
    _team_page_url()'s own '?team=...' (see _render_player_page()'s dispatch
    at the bottom of this module).
    """
    if not player_name or (isinstance(player_name, float) and pd.isna(player_name)):
        return None
    if not team_name or (isinstance(team_name, float) and pd.isna(team_name)):
        return None
    return f"?player={quote(str(player_name))}&team={quote(str(team_name))}"


def _linkify_team_cell(team_name):
    """
    HTML for one team-name table cell: a real '<a href="?team=...">' link
    with the clean, human-readable team name as its own display text -
    deliberately NOT built with st.dataframe's own column_config.LinkColumn
    (used elsewhere in this app for the Fixtures 'Report' column), since
    LinkColumn's display text is either one fixed string for every row or
    extracted via regex straight from the URL - the latter would show the
    url-encoded name itself (e.g. 'Manchester%20United') rather than a
    normal-looking team name. A blank/missing name renders as plain empty
    text rather than a dead link.
    """
    if not team_name or (isinstance(team_name, float) and pd.isna(team_name)):
        return ""
    url = _team_page_url(team_name)
    return (f'<a href="{url}" style="color:inherit; text-decoration:underline;">'
            f'{html.escape(str(_display_team_name(team_name)))}</a>')


def _build_query_href(**overrides):
    """
    Same-page '?...' link href with the given query param(s) set/overridden,
    while preserving every OTHER query param already on the page as-is
    (via dict(st.query_params)) - the shared 'stay right where you are,
    just change this one thing' pattern behind every same-page link this
    app draws: a sort-toggle link (_build_sort_href()) and the top-level
    dashboard's own tab bar (_render_dash_tab_bar()) both build their
    hrefs through this. Critically, this also preserves '?team=...' /
    '?dash_tab=...' themselves when THEY aren't the thing being
    overridden - e.g. clicking a General Stats sort link on the Team Page
    keeps '?team=...' intact, and clicking a League Table sort link on the
    main dashboard keeps '?dash_tab=league_overview' intact - so the click
    reloads the exact same page/tab it was clicked on, not the default one.
    """
    params = dict(st.query_params)
    params.update(overrides)
    return "?" + urlencode(params)


def _sort_query_param_name(sort_key):
    return f"sort_{sort_key}"


def _build_sort_href(sort_key, column, direction):
    """
    Same-page '?...' link href that toggles ONE table's own sort_{sort_key}
    query param to '{column}:{direction}' - see _build_query_href() for how
    every other query param on the page (notably '?team=...' or
    '?dash_tab=...') survives the click untouched.

    This is only safe to use for a table whose page is addressable via the
    URL - the Team Page ('?team=...') and, now that _render_dash_tab_bar()
    makes the active tab part of the URL too, the main dashboard's League
    Table. (The 5 Team Stats category tables and the Shots tab's own two
    tables moved to plain st.dataframe instead - see those call sites -
    since native grid sorting has no full-navigation risk to begin with.)
    """
    return _build_query_href(**{_sort_query_param_name(sort_key): f"{column}:{direction}"})


def _apply_sort_from_query(df, sort_key):
    """
    Reads sort_{sort_key} back out of the current query string (set by
    clicking a row-2 header link built with _build_sort_href()) and
    returns (sorted_df, active_column, active_direction) - active_column
    is None (df returned unchanged) if nothing's been clicked yet, or the
    named column doesn't actually exist on this df.
    """
    raw = st.query_params.get(_sort_query_param_name(sort_key))
    if not raw or ":" not in raw:
        return df, None, None
    column, direction = raw.rsplit(":", 1)
    if column not in df.columns or direction not in ("asc", "desc"):
        return df, None, None
    ascending = direction == "asc"
    sort_series = pd.to_numeric(df[column], errors="coerce")
    if sort_series.notna().sum() != df[column].notna().sum():
        sort_series = df[column].astype(str).str.lower()
    sorted_df = (
        df.assign(_sort_val=sort_series)
          .sort_values("_sort_val", ascending=ascending, na_position="last", kind="mergesort")
          .drop(columns="_sort_val")
          .reset_index(drop=True)
    )
    return sorted_df, column, direction


def _render_data_table_html(df, link_columns=(), raw_html_columns=(), sort_key=None):
    """
    Renders df as a plain HTML table via st.markdown (bordered cells, bold
    light-grey header row - a reasonably close match to st.dataframe's own
    look) instead of st.dataframe, specifically so any column named in
    link_columns can be rendered as real team-name links (see
    _linkify_team_cell()) rather than plain text. Used for the League
    Table and the Fixtures table - the 5 season Team Stats category tables
    and the Shots tab's For/Against tables moved to plain st.dataframe
    instead (dropping their own Team links) once native grid sorting made
    that the better tradeoff for those - see those call sites. Numeric
    columns are shown right-aligned, link_columns/raw_html_columns left-
    aligned, matching st.dataframe's own default alignment convention.

    sort_key, when given, makes every header cell a clickable
    '<a href="?...">' link that sorts by that column, toggling High-to-Low/
    Low-to-High (or A-Z/Z-A for a link_columns column like 'Team') on
    repeat clicks, with an arrow (▲/▼) marking whichever column is
    currently active - see _apply_sort_from_query()/_build_sort_href().
    Safe here because the League Table lives in the main dashboard's
    League Overview tab, and _render_dash_tab_bar() makes the active top-
    level tab part of the URL, so a link click reloads back onto the SAME
    tab. sort_key must be a value unique to THIS particular table on the
    page. Leave sort_key=None (the default) for a table that shouldn't be
    sortable at all (Fixtures, Team Page's Match Log).

    raw_html_columns is for a column whose cell values are ALREADY a
    ready-to-insert HTML snippet (e.g. Fixtures' 'Report' column, a
    '<a href="?match_id=...">View →</a>' link to the match detail view,
    built by the caller before this function ever sees it) - inserted as-is
    rather than html-escaped, unlike every other column.
    """
    if df.empty:
        return

    active_column, active_direction = None, None
    if sort_key is not None:
        df, active_column, active_direction = _apply_sort_from_query(df, sort_key)

    left_columns = set(link_columns) | set(raw_html_columns)

    def _header_cell(col):
        align = "left" if col in left_columns else "right"
        label = html.escape(str(col))
        style = (f'padding:6px 14px; border:1px solid #ddd; background:#f0f2f6; color:#333; '
                 f'text-align:{align}; white-space:nowrap;')
        if sort_key is None:
            return f'<th style="{style}">{label}</th>'

        # Clicking the currently-active column again flips its direction;
        # clicking any other column starts it at whichever direction makes
        # sense for its own values (High-to-Low first for a numeric stat,
        # A-Z first for a link/text column like 'Team').
        if col == active_column:
            next_direction = "asc" if active_direction == "desc" else "desc"
            arrow = " ▲" if active_direction == "asc" else " ▼"
        else:
            if col in link_columns:
                is_numeric = False
            else:
                numeric = pd.to_numeric(df[col], errors="coerce")
                is_numeric = numeric.notna().sum() == df[col].notna().sum()
            next_direction = "desc" if is_numeric else "asc"
            arrow = ""
        href = _build_sort_href(sort_key, col, next_direction)
        return (
            f'<th style="{style} cursor:pointer;">'
            f'<a href="{href}" target="_self" '
            f'style="color:inherit; text-decoration:none; display:block;">{label}{arrow}</a></th>'
        )

    header_cells = "".join(_header_cell(col) for col in df.columns)
    body_rows = []
    for _, r in df.iterrows():
        cells = []
        for col in df.columns:
            val = r[col]
            if col in link_columns:
                cell_html, align = _linkify_team_cell(val), "left"
            elif col in raw_html_columns:
                cell_html, align = ("" if pd.isna(val) else str(val)), "left"
            else:
                cell_html = "-" if pd.isna(val) else html.escape(str(val))
                align = "right"
            cells.append(
                f'<td style="padding:6px 14px; border:1px solid #ddd; text-align:{align}; '
                f'white-space:nowrap;">{cell_html}</td>'
            )
        body_rows.append(f"<tr>{''.join(cells)}</tr>")
    st.markdown(f"""
    <div style="overflow-x:auto;">
        <table style="border-collapse:collapse; font-size:0.95em;">
            <thead><tr>{header_cells}</tr></thead>
            <tbody>{"".join(body_rows)}</tbody>
        </table>
    </div>
    """, unsafe_allow_html=True)


def _render_sticky_col_table(df, sort_col=None, sort_asc=True):
    """
    Render a DataFrame as an HTML table with the first column frozen
    (CSS position:sticky) so it stays visible when scrolling horizontally.
    Used for the wide Team Stats tables on the League Overview page.

    sort_col / sort_asc: optional pre-sort before rendering.
    Returns the (sorted) DataFrame so callers can offer CSV download.
    """
    if df.empty:
        return df
    if sort_col and sort_col in df.columns:
        sort_series = pd.to_numeric(df[sort_col], errors="coerce")
        if sort_series.notna().any():
            df = df.assign(_sort=sort_series).sort_values(
                "_sort", ascending=sort_asc, na_position="last"
            ).drop(columns="_sort").reset_index(drop=True)
        else:
            df = df.sort_values(sort_col, ascending=sort_asc).reset_index(drop=True)
    cols = list(df.columns)
    # Sticky styling for the first column (header + body)
    sticky_th = (
        'padding:6px 14px; border:1px solid #ddd; background:#f0f2f6; color:#333; '
        'text-align:left; white-space:nowrap; position:sticky; left:0; z-index:2;'
    )
    sticky_td = (
        'padding:6px 14px; border:1px solid #ddd; text-align:left; '
        'white-space:nowrap; position:sticky; left:0; z-index:1; background:var(--bg, #fff);'
    )
    normal_th = (
        'padding:6px 14px; border:1px solid #ddd; background:#f0f2f6; color:#333; '
        'text-align:right; white-space:nowrap;'
    )
    normal_td = 'padding:6px 14px; border:1px solid #ddd; text-align:right; white-space:nowrap;'

    header_cells = f'<th style="{sticky_th}">{html.escape(str(cols[0]))}</th>'
    header_cells += "".join(
        f'<th style="{normal_th}">{html.escape(str(c))}</th>' for c in cols[1:]
    )
    body_rows = []
    for _, r in df.iterrows():
        first_val = html.escape(str(r[cols[0]])) if pd.notna(r[cols[0]]) else "-"
        cells = f'<td style="{sticky_td}">{first_val}</td>'
        for c in cols[1:]:
            val = r[c]
            cell_html = "-" if pd.isna(val) else html.escape(str(val))
            cells += f'<td style="{normal_td}">{cell_html}</td>'
        body_rows.append(f"<tr>{cells}</tr>")
    st.markdown(f"""
    <style>
        @media (prefers-color-scheme: dark) {{
            :root {{ --bg: #0e1117; }}
        }}
        :root {{ --bg: #fff; }}
    </style>
    <div style="overflow-x:auto;">
        <table style="border-collapse:collapse; font-size:0.95em;">
            <thead><tr>{header_cells}</tr></thead>
            <tbody>{"".join(body_rows)}</tbody>
        </table>
    </div>
    """, unsafe_allow_html=True)
    return df


def _render_fixtures_like_table(df):
    """
    Shared renderer for any fetch_fixtures()-shaped DataFrame (match_id,
    Date, Competition, Matchweek, Season, Home Team, Home xG, Score, Away
    xG, Away Team, Referee) - used by both the Fixtures tab (every match)
    and the Team Page's own Match Log (one team's matches only), so the two
    look identical.

    Builds the '?match_id=...' Report link (see _render_data_table_html's
    raw_html_columns), formats Home/Away xG to 2 decimal places as plain
    strings ('-' for a match with no saved xG yet, same convention as
    everywhere else), and links Home Team/Away Team to their own Team
    Pages. Drops match_id (only needed to build the Report link) and Season
    (always a filter/context elsewhere already, not its own column here).
    """
    display_df = df.copy()
    display_df["Report"] = display_df["match_id"].apply(
        lambda m: f'<a href="?match_id={m}">View →</a>'
    )
    display_df["Home xG"] = display_df["Home xG"].apply(
        lambda v: f"{v:.2f}" if pd.notna(v) else None
    )
    display_df["Away xG"] = display_df["Away xG"].apply(
        lambda v: f"{v:.2f}" if pd.notna(v) else None
    )
    display_df = display_df.drop(columns=["match_id", "Season"])
    _render_data_table_html(
        display_df,
        link_columns=("Home Team", "Away Team"),
        raw_html_columns=("Report",),
    )


_FREEZE_HEADER_ROW_H_PX = 37  # approximate rendered height of one header row - see freeze_header below


def _render_grouped_stats_table(df, ungrouped, groups, decimal_cols=(), sort_key=None,
                                freeze_header=False, team_for_player_links=None,
                                diff_cols=()):
    """
    Generic two-row-header HTML table: a merged group-header row (colspan,
    one per (label, [cols]) in `groups`) sitting above the real per-column
    labels - what powers both the Team Page's General Stats table (see
    _render_general_stats_table()) and its Playing Time table (see
    _render_playing_time_table()). diff_cols: column names whose cell text
    should be colored dark green (>0) or dark red (<0). Neither st.dataframe nor
    _render_data_table_html above (both single flat header rows) can do a
    merged group header.

    ungrouped: column names shown with NO group label above them (e.g.
    'Player', 'Age') - each spans both header rows via rowspan.
    groups: ordered [(label, [col names]), ...] - each becomes one colspan
    cell in the top header row (a group with an empty column list is
    skipped, rather than drawing a zero-width header cell).
    decimal_cols: column names (besides every '<Stat> (Per 90)' column,
    which always gets this regardless) shown to 2 decimal places (0.00). A
    plain '-' (this table's convention for "no value") is left as-is
    rather than forced into that format.

    sort_key, when given, makes every ROW-2 header cell (the actual per-
    stat column titles, e.g. 'Goals' - NOT row 1's rowspan'd 'Player'/'Age'
    or its group labels like 'Totals') a clickable link that sorts the
    table by that column, toggling High-to-Low/Low-to-High on repeat
    clicks (an arrow - ▲/▼ - shows next to whichever column is
    currently active). This is the same clickable-header mechanism
    _render_data_table_html() uses for the League Table (see
    _apply_sort_from_query()/_build_sort_href()) - safe here specifically
    because the Team Page this table lives on is swapped in via its own
    '?team=...' query param rather than living inside this dashboard's
    top-level st.tabs(), so a normal link click just reloads the SAME Team
    Page (see _build_sort_href()) instead of resetting to the first tab.
    The 'Team Total' row (if this table has one - see
    _player_category_table()/fetch_team_season_scoring_stats()/
    fetch_team_season_plus_minus()) is pulled out before sorting and
    always re-appended at the very bottom afterward, regardless of what's
    selected - it's a summary row, not a player, so it should never
    shuffle into the middle of a sorted column. Leave sort_key=None (the
    default) for a table that shouldn't be sortable.

    freeze_header, when True, pins the two header rows in place while
    scrolling vertically AND pins the very first column (ungrouped[0] -
    'Player') in place while scrolling horizontally, spreadsheet-style -
    done with plain CSS position:sticky (no JS), which needs the outer
    div to actually BE a scrolling box (max-height + overflow:auto,
    instead of the unconstrained/page-scrolls-instead default) for
    "frozen while scrolling" to mean anything. _FREEZE_HEADER_ROW_H_PX is
    the sticky top offset row 2's cells use so they sit directly below
    row 1 rather than under it - an approximation of that row's real
    rendered height, since exact pixel sizing can only be confirmed live
    in a browser, not from this code alone.

    A '<Stat> (Per 90)' column's SECOND header row label has its
    ' (Per 90)' suffix stripped back off - so e.g. a Totals-block 'Goals'
    and a Per-90-block 'Goals' column show the identical text 'Goals',
    disambiguated only by which group header sits above them (standard
    practice on stats sites like FBref for a totals-vs-per90 pair).
    """
    if df.empty:
        return

    diff_cols = set(diff_cols)
    active_column, active_direction = None, None
    if sort_key is not None:
        is_total_row = df["Player"] == "Team Total" if "Player" in df.columns else None
        if is_total_row is not None and is_total_row.any():
            total_row, sortable_rows = df[is_total_row], df[~is_total_row]
            sortable_rows, active_column, active_direction = _apply_sort_from_query(sortable_rows, sort_key)
            df = pd.concat([sortable_rows, total_row], ignore_index=True)
        else:
            df, active_column, active_direction = _apply_sort_from_query(df, sort_key)

    per90_cols = [c for c in df.columns if c.endswith(" (Per 90)")]
    all_decimal_cols = set(decimal_cols) | set(per90_cols)
    ordered_cols = list(ungrouped)
    for _, cols in groups:
        ordered_cols += cols

    def _label(col):
        return col[: -len(" (Per 90)")] if col.endswith(" (Per 90)") else col

    # Top (group-header) row uses a visibly darker border than the rest of
    # the table (#888 vs #ddd everywhere else) - per request, so it's clear
    # where e.g. 'Playing Time' ends and 'Totals' begins, which the same
    # light #ddd border every other cell uses made hard to see against the
    # header's own grey background.
    row1_cells = []
    for i, col in enumerate(ungrouped):
        style = (f'padding:6px 14px; border:1px solid #888; background:#f0f2f6; color:#333; '
                 f'text-align:left; white-space:nowrap;')
        if freeze_header:
            # ungrouped[0] ('Player') is BOTH the frozen first column and
            # part of the frozen header - needs top AND left sticky, and
            # the highest z-index so it stays above every other frozen
            # cell where they'd otherwise overlap during a diagonal scroll.
            style += f' position:sticky; top:0; z-index:{4 if i == 0 else 3};'
            if i == 0:
                style += " left:0;"
        row1_cells.append(f'<th rowspan="2" style="{style}">{html.escape(col)}</th>')
    for label, cols in groups:
        if cols:
            style = (f'padding:6px 14px; border:1px solid #888; background:#e2e5ea; color:#333; '
                     f'text-align:center; white-space:nowrap;')
            if freeze_header:
                style += ' position:sticky; top:0; z-index:3;'
            row1_cells.append(f'<th colspan="{len(cols)}" style="{style}">{html.escape(label)}</th>')

    def _row2_th(col):
        label = html.escape(_label(col))
        style = (f'padding:6px 14px; border:1px solid #ddd; background:#f0f2f6; color:#333; '
                 f'text-align:right; white-space:nowrap;')
        if freeze_header:
            style += f' position:sticky; top:{_FREEZE_HEADER_ROW_H_PX}px; z-index:2;'
        if sort_key is None:
            return f'<th style="{style}">{label}</th>'

        # Clicking the currently-active column again flips its direction;
        # clicking any other column starts it at whichever direction makes
        # sense for its own values (High-to-Low first for a numeric stat,
        # A-Z first for text) rather than always defaulting to the same one.
        if col == active_column:
            next_direction = "asc" if active_direction == "desc" else "desc"
            arrow = " ▲" if active_direction == "asc" else " ▼"
        else:
            numeric = pd.to_numeric(df[col], errors="coerce")
            is_numeric = numeric.notna().sum() == df[col].notna().sum()
            next_direction = "desc" if is_numeric else "asc"
            arrow = ""
        href = _build_sort_href(sort_key, col, next_direction)
        return (
            f'<th style="{style} cursor:pointer;">'
            f'<a href="{href}" target="_self" '
            f'style="color:inherit; text-decoration:none; display:block;">{label}{arrow}</a></th>'
        )

    row2_cells = [_row2_th(col) for _, cols in groups for col in cols]

    body_rows = []
    for _, r in df.iterrows():
        cells = []
        for i, col in enumerate(ordered_cols):
            val = r[col]
            align = "left" if col == "Player" else "right"
            if pd.isna(val):
                cell_html = "-"
            elif col in all_decimal_cols and isinstance(val, (int, float)) and not isinstance(val, bool):
                cell_html = f"{val:.2f}"
            else:
                cell_html = html.escape(str(val))
            # Conditional green/red coloring for difference columns
            diff_color = ""
            if col in diff_cols and isinstance(val, (int, float)) and not isinstance(val, bool):
                if val > 0:
                    diff_color = " color:#1a7a1a; font-weight:bold;"
                elif val < 0:
                    diff_color = " color:#b71c1c; font-weight:bold;"
            # Make Player column cells clickable links to the Player Page
            # when team_for_player_links is set and this isn't the
            # "Team Total" row.
            if (col == "Player" and team_for_player_links
                    and str(val) != "Team Total" and not pd.isna(val)):
                player_url = _player_page_url(val, team_for_player_links)
                if player_url:
                    cell_html = (f'<a href="{player_url}" target="_self" '
                                 f'style="color:#4a9eff; text-decoration:underline;">'
                                 f'{cell_html}</a>')
            style = f'padding:6px 14px; border:1px solid #ddd; text-align:{align}; white-space:nowrap;{diff_color}'
            if freeze_header and i == 0:
                # Frozen first column's body cells need their own opaque
                # background (rather than inheriting the table's default
                # transparent/white) - without one, other columns' text
                # would visibly show through/behind this cell while
                # scrolling horizontally underneath it.
                style += ' position:sticky; left:0; z-index:1; background:#fff; color:#333;'
            cells.append(f'<td style="{style}">{cell_html}</td>')
        body_rows.append(f"<tr>{''.join(cells)}</tr>")

    wrapper_style = "overflow:auto; max-height:520px;" if freeze_header else "overflow-x:auto;"
    st.markdown(f"""
    <div style="{wrapper_style}">
        <table style="border-collapse:collapse; font-size:0.95em;">
            <thead>
                <tr>{"".join(row1_cells)}</tr>
                <tr>{"".join(row2_cells)}</tr>
            </thead>
            <tbody>{"".join(body_rows)}</tbody>
        </table>
    </div>
    """, unsafe_allow_html=True)


def _render_general_stats_table(scoring_stats, team_for_player_links=None):
    """
    _render_grouped_stats_table() wrapper for the General Stats table -
    see history_db.fetch_team_season_scoring_stats() for exactly which
    columns belong to each group: Player/Age ungrouped, 'Playing Time'
    (Appearances/Starts/Minutes), 'Totals' (everything else non-Per-90),
    'Per 90' (every '<Stat> (Per 90)' column).

    team_for_player_links: when set, Player column cells become clickable
    links to that player's Player Page (see _player_page_url()).
    """
    ungrouped = [c for c in ("Player", "Position", "Age") if c in scoring_stats.columns]
    playing_time_cols = [c for c in ("Appearances", "Starts", "Minutes") if c in scoring_stats.columns]
    per90_cols = [c for c in scoring_stats.columns if c.endswith(" (Per 90)")]
    totals_cols = [c for c in scoring_stats.columns if c not in ungrouped + playing_time_cols + per90_cols]
    _render_grouped_stats_table(
        scoring_stats, ungrouped,
        [("Playing Time", playing_time_cols), ("Totals", totals_cols), ("Per 90", per90_cols)],
        decimal_cols={"NPxG", "xA"},
        sort_key="general_stats",
        freeze_header=True,
        team_for_player_links=team_for_player_links,
    )


def _render_playing_time_table(plus_minus_df):
    """
    _render_grouped_stats_table() wrapper for the Team Page's Playing Time
    table (the season-cumulative FM Plus/Minus table - see history_db.
    fetch_team_season_plus_minus()) - just Player ungrouped, then a
    'Totals' group for every summed column and a 'Per 90' group for the 8
    '<Stat> (Per 90)' rate columns (no separate 'Playing Time' column-group
    the way General Stats has, since Minutes itself is just one of this
    table's own Totals columns here, not split out).
    """
    per90_cols = [c for c in plus_minus_df.columns if c.endswith(" (Per 90)")]
    totals_cols = [c for c in plus_minus_df.columns if c != "Player" and c not in per90_cols]
    _render_grouped_stats_table(
        plus_minus_df, ["Player"],
        [("Totals", totals_cols), ("Per 90", per90_cols)],
        decimal_cols={"xG", "xG Against", "xG Difference"},
        diff_cols={"Goal Difference", "xG Difference",
                   "Goal Difference (Per 90)", "xG Difference (Per 90)"},
    )


def _convert_to_per90(df, minutes_by_player):
    """
    Converts a Player + stat-columns season-cumulative table (see
    history_db._fetch_team_season_category_table() - backs the Team Page's
    Possession/Passing/Defensive Actions/Defensive Action Locations tables)
    into its Per 90 equivalent: every non-Player, non-Position column
    becomes (value / that player's season Minutes) * 90, rounded to 2
    decimals - the exact same formula, and the same '-' for a player with
    0/unknown minutes, as history_db.fetch_team_season_scoring_stats()'s
    own Per 90 columns (see that function's docstring). Position (GK/DEF/
    MID/FWD, when the table carries one) is a text label, not a stat, so
    it's left untouched rather than divided like every other column.

    minutes_by_player is THAT function's own 'Minutes' column turned into a
    plain Player -> Minutes dict (built once by the caller from the General
    Stats table already fetched for this page, rather than re-querying the
    database here) - it already includes a 'Team Total' entry (that
    function's own team-wide minutes, recomputed from every player's summed
    minutes), so the Team Total row of whichever table this is called on
    reuses that same denominator automatically, with no extra special-
    casing needed here - it's just another dict lookup, same as any real
    player's row.
    """
    if df.empty:
        return df
    passthrough_cols = {"Player", "Position"}
    stat_cols = [c for c in df.columns if c not in passthrough_cols]
    records = []
    for _, row in df.iterrows():
        rec = {c: row[c] for c in passthrough_cols if c in df.columns}
        minutes = minutes_by_player.get(row["Player"])
        for c in stat_cols:
            rec[c] = round(row[c] / minutes * 90, 2) if minutes and minutes > 0 else "-"
        records.append(rec)
    return pd.DataFrame(records, columns=df.columns)


_PLAYER_STATS_MIN_MINUTES_FRACTION = 0.35  # see _convert_to_per90_league()'s own docstring


def _convert_to_per90_league(df, minutes_lookup, team_available_minutes, stat_cols):
    """
    Per 90 view for the league-wide Player Stats tab - same (value / season
    Minutes) * 90 formula as _convert_to_per90() above, but with two
    differences driven by this table mixing every club's players together
    instead of just one team's small roster:

    1. minutes_lookup is keyed by (Team, Player), not Player alone - two
       different clubs can have a same-named player league-wide, which a
       single team's own roster never has to worry about.
    2. Any player who hasn't played at least _PLAYER_STATS_MIN_MINUTES_
       FRACTION (35%) of their OWN CLUB's available minutes this season
       (team_available_minutes[team], i.e. that club's own match count in
       this scope * 90) is dropped from the Per 90 view entirely, rather
       than shown with a rate computed off a tiny sample - a single-
       appearance substitute's "1 goal in 12 minutes" would otherwise show
       an absurd, misleading rate sitting at the top of a real leaderboard,
       a risk the Team Page's own per-team toggle doesn't have (a lone
       cameo is obviously visible in context there, on a roster of ~20-30
       names the viewer already knows).

    stat_cols is the explicit list of columns to convert - unlike
    _convert_to_per90() (which converts every non-Player column, fine for
    the 4 simple category tables where every column IS a stat), the
    General Stats table also carries Age/Appearances/Starts/Minutes, which
    should never themselves become a "per 90" rate - so this only ever
    touches the columns the caller explicitly names, leaving every other
    column (including Team/Player/Position) untouched.

    Returns a DataFrame with the exact same columns as df, just fewer
    rows (the filtered-out players) and stat_cols converted - never '-'
    for a kept row, since the minimum-minutes filter already guarantees a
    kept player has a real, sane Minutes figure to divide by.
    """
    if df.empty or "Team" not in df.columns or "Player" not in df.columns:
        return df.iloc[0:0]

    keep_rows = []
    for _, row in df.iterrows():
        minutes = minutes_lookup.get((row["Team"], row["Player"]))
        available = team_available_minutes.get(row["Team"])
        if minutes and available and minutes >= _PLAYER_STATS_MIN_MINUTES_FRACTION * available:
            keep_rows.append(row)
    if not keep_rows:
        return df.iloc[0:0]

    records = []
    for row in keep_rows:
        minutes = minutes_lookup[(row["Team"], row["Player"])]
        rec = {c: row[c] for c in df.columns}
        for c in stat_cols:
            rec[c] = round(row[c] / minutes * 90, 2)
        records.append(rec)
    return pd.DataFrame(records, columns=df.columns)


def _narrow_selectbox(label, options, key=None, index=0, width=2, total=7, format_func=None):
    """
    Draws st.selectbox() inside a narrow left-hand column instead of
    letting it stretch across the ENTIRE page width - st.selectbox()'s own
    default when it isn't placed inside a column, which made the Match/
    Player/Team-filter pickers on the Pass Map/Passes Received/Touch Map
    tabs (season and per-match) look huge for what's normally just one
    team or player name. Same "narrow column + a spacer" trick already
    used for the League Overview tab's League/Category dropdowns and the
    Fixtures tab's own filters - width:total sets the dropdown's share of
    the page (default 2:7, i.e. roughly 2/7 of the full width).

    format_func (optional): passed straight through to st.selectbox() -
    lets a caller show a cosmetic label (e.g. _display_team_name(), "Porto"
    -> "FC Porto") for each option while the actual returned value stays
    the real underlying option (the raw DB team name every fetch/filter
    call below still needs), exactly like st.selectbox()'s own format_func.
    """
    col, _spacer = st.columns([width, total - width])
    with col:
        kwargs = {"key": key, "index": index}
        if format_func is not None:
            kwargs["format_func"] = format_func
        return st.selectbox(label, options, **kwargs)


def _match_picker(matches, key):
    """Shared match dropdown for the Pass Map/Passes Received tabs below."""
    options = {
        f"{_display_team_name(r.home_team)} vs {_display_team_name(r.away_team)} ({r.match_date})": r.match_id
        for r in matches.itertuples()
    }
    label = _narrow_selectbox("Match", list(options.keys()), key=key)
    return options[label], label


def _minute_range_slider(key, max_minute):
    """
    Shared kickoff-to-full-time minute-range slider for the match report's
    event-level tabs (Shots, Pass Map, Passes Received, Pass Pairs, Shot
    Pairs, Touch Map) - a two-handle st.slider from 0 to this MATCH's own
    real last recorded minute (see history_db.fetch_match_max_minute() -
    never a fixed 90, so a match with real stoppage time isn't clipped, and
    an older/incomplete save isn't overstated), defaulting to the full
    match per request.

    Returns (minute_min, minute_max) as real ints whenever the slider has
    been narrowed away from its default, or (None, None) when it's still at
    the full (0, max_minute) default - callers pass this straight into the
    matching hdb.fetch_*(minute_min=, minute_max=) call, and (None, None)
    is exactly that function's own "no restriction" convention, so a page
    that never touches the slider behaves identically to before this
    feature existed (same query, same result, no perf cost).

    Draws a small 'Halftime' marker directly under the slider at the 45'
    mark - st.slider has no native way to annotate one specific value, so
    this is a separate, absolutely-positioned label placed at whatever %
    of the 0-max_minute track 45 falls at (works correctly even for a
    match_max_minute below 45, in the unlikely case of a very incomplete
    save - the marker simply won't render past the track's own right edge
    in that case, since the % is clamped to 100).
    """
    lo, hi = st.slider(
        "Minutes", min_value=0, max_value=max_minute, value=(0, max_minute),
        key=key, format="%d'",
    )
    halftime_pct = min(100.0, (45 / max_minute) * 100) if max_minute else 0.0
    st.markdown(
        f"<div style='position:relative; height:16px; margin-top:-18px;'>"
        f"<div style='position:absolute; left:{halftime_pct}%; transform:translateX(-50%); "
        f"font-size:0.75em; color:#888; white-space:nowrap;'>▲ Halftime</div></div>",
        unsafe_allow_html=True,
    )
    if (lo, hi) == (0, max_minute):
        return None, None
    return lo, hi


def _player_and_zone_row(players, player_key, zone_key, zone_index=0, format_func=None):
    """
    Player and Pitch Zone dropdowns share ONE row (Player on the left,
    Pitch Zone immediately to its right) on every Pass Map/Passes Received/
    Touch Map tab (single-match and full-season) - per explicit request
    that the Zone dropdown sit "even with" (the same row as) the Player
    dropdown, rather than each getting its own separate row. Replaces the
    earlier _narrow_selectbox_right()-based placement (Zone alone on its
    own right-aligned row).

    Any minute/matchweek range slider on the same tab is rendered AFTER
    this row (see _minute_range_slider()/_matchweek_range_slider()'s own
    call sites) - per the same request, that slider now sits underneath
    every dropdown rather than above or between them - so it only narrows
    the final selected player's own data, same as the Zone filter already
    does, rather than gating which players show up in this row's own
    dropdown.
    """
    col1, col2, _spacer = st.columns([2, 2, 3])
    with col1:
        kwargs = {"key": player_key}
        if format_func is not None:
            kwargs["format_func"] = format_func
        player = st.selectbox("Player", players, **kwargs)
    with col2:
        zone = st.selectbox("Pitch Zone", _PITCH_ZONE_OPTIONS, index=zone_index, key=zone_key)
    return player, zone


# Pitch Zone filter shared by every Pass Map/Passes Received/Touch Map tab
# (single-match and full-season). The 3 thirds reuse this project's existing
# OWN_THIRD_MAX/MIDDLE_THIRD_MAX boundaries (see whoscored_report.third()) -
# x only, 0-100 normalized scale. Zone 14 is the classic "just outside the
# box, central channel" danger zone - confirmed directly with Pauly in this
# project's own 0-100 x/y scale: the first half of the attacking third
# (x 66.6-83.3) crossed with the middle of the pitch's 3 vertical thirds
# (y 33.3-66.6).
_PITCH_ZONE_OPTIONS = ["All zones", "Own Third", "Middle Third", "Attacking Third", "Zone 14"]
_ZONE_TITLE_PREFIX = {
    "All zones": "All",
    "Own Third": "Own 1/3",
    "Middle Third": "Middle 1/3",
    "Attacking Third": "Final 1/3",
    "Zone 14": "Zone 14",
}
_PITCH_THIRD_X_BOUNDS = {
    "Own Third": (0.0, 33.3),
    "Middle Third": (33.3, 66.6),
    "Attacking Third": (66.6, 100.0),
}
_ZONE_14_X_BOUNDS = (66.6, 83.3)
_ZONE_14_Y_BOUNDS = (33.3, 66.6)


def _pitch_zone_mask(df, zone, x_col, y_col):
    """
    Boolean mask selecting rows of `df` whose (x_col, y_col) location falls
    inside `zone` (one of _PITCH_ZONE_OPTIONS). "All zones" (the default)
    keeps every row - existing behavior is unchanged unless this filter is
    actually touched. The 3 thirds filter on x_col only (same as
    whoscored_report.third()); "Zone 14" filters on both x_col AND y_col
    (see _ZONE_14_X_BOUNDS/_ZONE_14_Y_BOUNDS above). NaN coordinates (e.g.
    an incomplete pass's end_x/end_y) simply don't match any zone, same as
    pandas' own Series.between() treats NaN - excluded, not an error.

    x_col/y_col let the SAME helper serve every caller's own "which pair of
    coordinates does this zone apply to" rule: a Pass Map (mode='passer')
    filters on the pass's ORIGIN (x, y) - "show only passes that originated
    in this zone, and where they go" - while Passes Received (mode=
    'receiver') filters on the pass's DESTINATION (end_x, end_y) - "show
    passes received in this zone, and where they originated from" - both
    per explicit request. A Touch Map has only one location per row (x, y)
    either way.
    """
    if zone not in _PITCH_ZONE_OPTIONS or zone == "All zones":
        return pd.Series(True, index=df.index)
    if zone == "Zone 14":
        x_lo, x_hi = _ZONE_14_X_BOUNDS
        y_lo, y_hi = _ZONE_14_Y_BOUNDS
        return df[x_col].between(x_lo, x_hi) & df[y_col].between(y_lo, y_hi)
    x_lo, x_hi = _PITCH_THIRD_X_BOUNDS[zone]
    return df[x_col].between(x_lo, x_hi)


def _parse_matchweek(w):
    """int(matchweek) if it parses cleanly, else None - matches.matchweek is
    free-text (see history_db.py's schema) and can be missing/non-numeric
    for matches saved before fotmob_report.extract_matchweek() existed."""
    try:
        return int(w)
    except (ValueError, TypeError):
        return None


def _matchweek_range_slider(key, matches_in_scope):
    """
    Shared Matchweek range slider for the season Pass Map/Passes Received/
    Touch Map tabs, added per request so these full-season aggregates can
    be narrowed to a specific run of matchweeks (e.g. Matchweek 4-12)
    instead of always pooling the ENTIRE League+Season. Not a full-width
    slider (same "narrow column" convention as every other filter on these
    tabs) - a two-handle st.slider from the lowest to highest KNOWN
    matchweek actually present in `matches_in_scope` (already League+
    Season-scoped by the caller), defaulting to the full range (no
    narrowing) - same convention as _minute_range_slider().

    A match with a missing/non-numeric matchweek (see _parse_matchweek()
    above - common for anything saved before that field existed) is always
    kept while the slider sits at its untouched default (so this feature
    doesn't silently drop older matches that behaved fine before it
    existed), but is excluded the moment the slider is actually narrowed,
    since there's no way to confirm it belongs in a specific range.

    Returns (match_ids_in_range, is_narrowed):
      - match_ids_in_range: set of match_id strings - every match_id in
        matches_in_scope while untouched, a strict subset once narrowed.
      - is_narrowed: whether the slider was actually moved away from its
        default full range.
    If there are fewer than 2 distinct known matchweeks to slide between,
    renders nothing and returns (every match_id in matches_in_scope, False).
    """
    all_ids = set(matches_in_scope["match_id"].astype(str)) if not matches_in_scope.empty else set()
    if matches_in_scope.empty:
        return all_ids, False
    weeks = matches_in_scope["matchweek"].apply(_parse_matchweek)
    known = weeks.dropna()
    if known.nunique() < 2:
        return all_ids, False
    lo_bound, hi_bound = int(known.min()), int(known.max())
    col, _spacer = st.columns([3, 4])
    with col:
        lo, hi = st.slider(
            "Matchweek", min_value=lo_bound, max_value=hi_bound, value=(lo_bound, hi_bound), key=key
        )
    if (lo, hi) == (lo_bound, hi_bound):
        return all_ids, False
    in_range = matches_in_scope[weeks.between(lo, hi)]
    return set(in_range["match_id"].astype(str)), True


def _render_pass_map(db, matches, mode, show_minute_slider=False):
    """
    mode='passer' draws the outgoing Pass Map (every pass attempted by the
    selected player); mode='receiver' draws Passes Received (every completed
    pass received by them). Both read from the same 'passes' table (see
    history_db.py/whoscored_report.compute_all_passes()) and share
    pitch_viz.plot_pass_map() - the exact same drawing code streamlit_app.py
    uses for its own live versions of these two charts, just fed from the
    database instead of a freshly-scraped match. Only ever called with
    `matches` scoped to a single match (the match detail view's own Pass
    Map/Passes Received tabs - see _render_match_detail()) now that the
    main nav bar's own standalone Pass Map/Passes Received tabs have been
    removed per request ("keep those confined to the individual match
    reports") - the Match dropdown below still just has one option in that
    case, same as before.

    show_minute_slider: kept as a parameter (currently always True, since
    every remaining call site is the match detail view) rather than
    removed outright, in case a future caller needs this function without
    a real match clock to slice by.

    Layout, per explicit request: Match dropdown, then Player and Pitch
    Zone sharing one row (see _player_and_zone_row()), with the Minute
    range slider (when shown) underneath everything else, right before the
    map itself - so it (like the Zone filter) only narrows the already-
    selected player's own data rather than gating which players show up in
    the dropdown above it. mode='passer' filters Zone on each pass's ORIGIN
    (x, y) - "show only passes that originated in this zone, and where
    they go"; mode='receiver' filters on its DESTINATION (end_x, end_y) -
    "show passes received in this zone, and where they originated from" -
    both per explicit request.
    """
    if matches.empty:
        st.info("No matches published yet.")
        return
    match_id, match_label = _match_picker(matches, key=f"passmap_match_{mode}")

    # Raw column names (pre-rename - see the "endX/endY" rename comment
    # further down) - origin (x, y) for the outgoing Pass Map, destination
    # (end_x, end_y) for Passes Received (see this function's own docstring
    # for why each mode uses a different pair).
    zone_x_col, zone_y_col = ("x", "y") if mode == "passer" else ("end_x", "end_y")

    # Every pass for this match (not yet narrowed by minute - see this
    # function's own docstring) - used just to populate the player
    # dropdown with only players who actually have pass data saved here
    # (older matches saved before compute_all_passes() existed won't have
    # any rows here at all).
    all_match_passes = hdb.fetch_passes(db, match_id)
    if all_match_passes.empty:
        st.info(
            f"No pass data saved for {match_label} - this match was likely published before the "
            "Pass Map/Passes Received feature was added. Re-run 'Save to Database' for it in the "
            "combined report app to backfill it."
        )
        return

    if mode == "passer":
        player_col = "passer"
    else:
        player_col = "receiver"
    players = sorted(all_match_passes[player_col].dropna().unique())
    if not players:
        st.info(f"No {'passes' if mode == 'passer' else 'received passes'} recorded for {match_label}.")
        return
    player, zone = _player_and_zone_row(
        players, player_key=f"passmap_player_{mode}", zone_key=f"passmap_zone_{mode}_{match_id}"
    )

    minute_min = minute_max = None
    if show_minute_slider:
        max_minute = hdb.fetch_match_max_minute(db, match_id)
        minute_min, minute_max = _minute_range_slider(f"passmap_minutes_{mode}_{match_id}", max_minute)

    if mode == "passer":
        player_passes = hdb.fetch_passes(db, match_id, passer=player,
                                          minute_min=minute_min, minute_max=minute_max)
    else:
        # Mirrors get_player_passes_received()'s own restriction to
        # completed passes only - an incomplete pass has no real receiver.
        player_passes = hdb.fetch_passes(db, match_id, receiver=player, completed_only=True,
                                          minute_min=minute_min, minute_max=minute_max)
    player_passes = player_passes[_pitch_zone_mask(player_passes, zone, zone_x_col, zone_y_col)]

    if player_passes.empty:
        st.info(f"No {'passes' if mode == 'passer' else 'received passes'} found for {player}"
                + ("" if zone == "All zones" else " in this pitch zone")
                + ("" if minute_min is None else " in this minute range") + ".")
        return

    # plot_pass_map()/pitch_viz.py expect whoscored_report.py's own dataframe
    # convention (endX/endY), but the passes table stores those as end_x/
    # end_y (SQL-friendlier column names) - rename before handing off.
    player_passes = player_passes.rename(columns={"end_x": "endX", "end_y": "endY"})

    home_team = _display_team_name(matches.loc[matches["match_id"] == match_id, "home_team"].iloc[0])
    away_team = _display_team_name(matches.loc[matches["match_id"] == match_id, "away_team"].iloc[0])
    match_date_raw = matches.loc[matches["match_id"] == match_id, "match_date"].iloc[0]
    match_date, _ = _split_date_and_kickoff(match_date_raw)
    competition_raw = matches.loc[matches["match_id"] == match_id, "competition"].iloc[0]
    competition = competition_raw if pd.notna(competition_raw) else None
    player_team = (player_passes["team"].iloc[0]
                    if "team" in player_passes.columns and not player_passes.empty else None)

    total = len(player_passes)
    progressive = int(player_passes["is_progressive"].sum())
    key_passes = int(player_passes["is_key_pass"].sum())

    if mode == "passer":
        completed = int(player_passes["completed"].sum())
        c1, c2, c3, c4 = st.columns(4)
        c1.metric("Passes Attempted", total)
        c2.metric("Completion %", f"{completed / total * 100:.0f}%")
        c3.metric("Progressive", progressive)
        c4.metric("Key Passes (xA-adjacent)", key_passes)
        stat_items = [
            (f"{total} Attempted", TITLE_COLOR),
            (f"{completed / total * 100:.0f}% Completion", TITLE_COLOR),
            (f"{progressive} Progressive", PASS_CATEGORY_COLORS["Progressive"]),
            (f"{key_passes} Key Passes", PASS_CATEGORY_COLORS["Key Pass"]),
        ]
        xt_total = _sum_xt(player_passes, completed_only=True)
        if xt_total > 0:
            stat_items.append((f"{xt_total:.2f} xT", TITLE_COLOR))
        title_suffix = "Pass Map"
    else:
        c1, c2, c3 = st.columns(3)
        c1.metric("Passes Received", total)
        c2.metric("Progressive", progressive)
        c3.metric("Key Passes (xA-adjacent)", key_passes)
        stat_items = [
            (f"{total} Received", TITLE_COLOR),
            (f"{progressive} Progressive", PASS_CATEGORY_COLORS["Progressive"]),
            (f"{key_passes} Key Passes", PASS_CATEGORY_COLORS["Key Pass"]),
        ]
        xt_recv = _sum_xt(player_passes, completed_only=False)
        if xt_recv > 0:
            stat_items.append((f"{xt_recv:.2f} xT Received", TITLE_COLOR))
        title_suffix = "Passes Received"

    fig = plot_pass_map(player_passes, player, player_team, home_team, away_team, stat_items,
                         title_suffix=title_suffix, match_date=match_date, competition=competition)

    png_buf = io.BytesIO()
    fig.savefig(png_buf, format="png", dpi=220, facecolor=fig.get_facecolor())
    png_buf.seek(0)
    st.image(png_buf, width=420)

    download_buf = io.BytesIO()
    fig.savefig(download_buf, format="png", dpi=300, facecolor=fig.get_facecolor())
    download_buf.seek(0)
    st.download_button(
        label=f"Download {title_suffix} (PNG)",
        data=download_buf,
        file_name=f"{player.replace(' ', '_')}_{title_suffix.lower().replace(' ', '_')}.png",
        mime="image/png",
        key=f"passmap_download_{mode}",
    )
    plt.close(fig)


def _render_carry_map(db, matches, show_minute_slider=False):
    """
    Carries Map: draws every inferred carry for the selected player in
    the selected match, following the same layout/flow as _render_pass_map().
    """
    if matches.empty:
        st.info("No matches published yet.")
        return
    match_id, match_label = _match_picker(matches, key="carrymap_match")

    # Zone filter uses carry origin (x, y)
    zone_x_col, zone_y_col = "x", "y"

    all_match_carries = hdb.fetch_carries(db, match_id)
    if all_match_carries.empty:
        st.info(
            f"No carry data saved for {match_label} - this match was likely published before the "
            "Carries Map feature was added. Re-run 'Save to Database' for it in the "
            "combined report app to backfill it."
        )
        return

    players = sorted(all_match_carries["player"].dropna().unique())
    if not players:
        st.info(f"No carries recorded for {match_label}.")
        return
    player, zone = _player_and_zone_row(
        players, player_key="carrymap_player", zone_key=f"carrymap_zone_{match_id}"
    )

    minute_min = minute_max = None
    if show_minute_slider:
        max_minute = hdb.fetch_match_max_minute(db, match_id)
        minute_min, minute_max = _minute_range_slider(f"carrymap_minutes_{match_id}", max_minute)

    player_carries = hdb.fetch_carries(db, match_id, player=player,
                                        minute_min=minute_min, minute_max=minute_max)
    player_carries = player_carries[_pitch_zone_mask(player_carries, zone, zone_x_col, zone_y_col)]

    if player_carries.empty:
        st.info(f"No carries found for {player}"
                + ("" if zone == "All zones" else " in this pitch zone")
                + ("" if minute_min is None else " in this minute range") + ".")
        return

    # Rename DB columns to match pitch_viz convention
    player_carries = player_carries.rename(columns={"end_x": "endX", "end_y": "endY"})

    home_team = _display_team_name(matches.loc[matches["match_id"] == match_id, "home_team"].iloc[0])
    away_team = _display_team_name(matches.loc[matches["match_id"] == match_id, "away_team"].iloc[0])
    match_date_raw = matches.loc[matches["match_id"] == match_id, "match_date"].iloc[0]
    match_date, _ = _split_date_and_kickoff(match_date_raw)
    competition_raw = matches.loc[matches["match_id"] == match_id, "competition"].iloc[0]
    competition = competition_raw if pd.notna(competition_raw) else None
    player_team = (player_carries["team"].iloc[0]
                    if "team" in player_carries.columns and not player_carries.empty else None)

    total = len(player_carries)
    progressive = int(player_carries["is_progressive"].sum())
    into_final_third = int(player_carries["into_final_third"].sum())
    into_box = int(player_carries["into_box"].sum())

    carry_to_shot = int(player_carries["ends_with_shot"].sum()) if "ends_with_shot" in player_carries.columns else 0

    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric("Total Carries", total)
    c2.metric("Progressive", progressive)
    c3.metric("Into Final Third", into_final_third)
    c4.metric("Into Box", into_box)
    c5.metric("Carry to Shot", carry_to_shot)

    stat_items = [
        (f"{total} Carries", TITLE_COLOR),
        (f"{progressive} Progressive", CARRY_CATEGORY_COLORS["Progressive"]),
        (f"{into_final_third} Into Final Third", CARRY_CATEGORY_COLORS["Into Final Third"]),
        (f"{into_box} Into Box", CARRY_CATEGORY_COLORS["Into Box"]),
        (f"{carry_to_shot} Carry to Shot", CARRY_CATEGORY_COLORS["Carry to Shot"]),
    ]
    xt_total = player_carries["xt_carry"].sum() if "xt_carry" in player_carries.columns else 0
    if xt_total > 0:
        stat_items.append((f"{xt_total:.2f} xT", TITLE_COLOR))

    fig = plot_carry_map(player_carries, player, player_team, home_team, away_team, stat_items,
                          match_date=match_date, competition=competition)

    png_buf = io.BytesIO()
    fig.savefig(png_buf, format="png", dpi=220, facecolor=fig.get_facecolor())
    png_buf.seek(0)
    st.image(png_buf, width=420)

    download_buf = io.BytesIO()
    fig.savefig(download_buf, format="png", dpi=300, facecolor=fig.get_facecolor())
    download_buf.seek(0)
    st.download_button(
        label="Download Carries Map (PNG)",
        data=download_buf,
        file_name=f"{player.replace(' ', '_')}_carries_map.png",
        mime="image/png",
        key="carrymap_download",
    )
    plt.close(fig)


def _team_filter_picker(df, team_col, key):
    """
    Required Team dropdown for the season Pass Map/Passes Received/Touch
    Map tabs below - no 'All teams' option. A specific team matters here
    specifically BECAUSE these tabs aggregate across every published match
    in one competition - a player who's transferred mid-season would
    otherwise have passes/touches from two different teams mixed into one
    map with nothing to tell them apart, so picking exactly one team is
    required rather than optional.

    df is always already scoped to the currently-selected League before
    this is called (see _render_season_pass_map()/_render_season_touchmap()),
    so `teams` here only ever lists teams that actually played in THAT
    competition - switching League to Champions League, say, only offers
    the clubs that played in the Champions League, not every team in the
    database.
    """
    teams = sorted(df[team_col].dropna().unique())
    return _narrow_selectbox("Team", teams, key=key, format_func=_display_team_name)


def _current_season_and_league(db, match_ids):
    """
    Builds the season Pass Map/Passes Received/Touch Map's title Line 2 -
    "{current season} {league}" (e.g. "2026-27 Premier League") - from the
    actual matches these plotted passes/touches came from (match_ids),
    rather than a fixed/guessed value.

    'Current season' is the most recent season (by hdb._season_label(),
    which returns 'YYYY/YY' - shown here with a dash instead, '2026-27',
    to match the requested title format) among these match_ids. 'League'
    is whichever competition value is most common among THAT season's
    matches specifically (so an odd cup match this season doesn't
    override the player's main league in the title).

    Returns None if it can't be determined (no match_ids, no matching
    rows, or no season/competition data on them) - callers should fall
    back to a plain subtitle in that case.
    """
    if not match_ids:
        return None
    matches = hdb.fetch_matches(db)
    if matches.empty:
        return None
    matches = matches[matches["match_id"].isin(set(match_ids))].copy()
    if matches.empty:
        return None
    matches["season"] = matches["match_date"].apply(hdb._season_label)
    seasons = matches["season"].dropna()
    if seasons.empty:
        return None
    current_season = sorted(seasons.unique())[-1]
    competitions = matches.loc[matches["season"] == current_season, "competition"].dropna()
    if competitions.empty:
        return None
    league = competitions.mode().iloc[0]
    return f"{current_season.replace('/', '-')} {league}"


# Any League+Season-scoped tab that aggregates across every saved match
# (the season Pass Map/Passes Received/Touch Map tabs, and the top-level
# Shots tab) defaults its own Season filter to this value and hides every
# OTHER club's data whenever a different season is picked - only Man Utd
# has COMPLETE data saved for earlier seasons right now (same underlying
# situation history_db._HIDDEN_SEASONS already handles for the Fixtures/
# League Overview/Player Stats/Team Page views, just broader here - every
# season before this one, not only 2023/24). This is scoped to just the
# tabs that actually use it below; it doesn't change history_db._HIDDEN_
# SEASONS itself or any of the pages that already have their own hidden-
# season handling (the League Overview tab's own League/Season dropdowns,
# for instance, are untouched by this).
_CURRENT_SEASON = "2026/27"


def _available_seasons_for_league(matches, league):
    """
    Every season label (see hdb._season_label()) with at least one match in
    `league`, most recent first - the pure-data half of _season_map_scope()
    below, split out so a caller that needs its OWN column layout for the
    Season dropdown (e.g. the top-level Shots tab, which places League/
    Season/Situation side by side) can get the same options list without
    going through _season_map_scope()'s own fixed st.columns() placement -
    nesting st.columns() more than one level deep inside an already-created
    column isn't reliably supported, so such callers render the selectbox
    themselves using this list (see _default_season_index() for the
    matching default-selection rule) instead of calling _season_map_scope().
    """
    if matches.empty:
        return []
    in_league = matches[matches["competition"] == league].copy()
    in_league["season"] = in_league["match_date"].apply(hdb._season_label)
    return sorted(in_league["season"].dropna().unique().tolist(), reverse=True)


def _default_season_index(available_seasons):
    """
    Index of _CURRENT_SEASON within available_seasons, or 0 (the most
    recent, since available_seasons is always sorted most-recent-first) if
    _CURRENT_SEASON isn't one of the options - shared default-selection
    rule for every Season dropdown that uses this module's season-hiding
    convention.
    """
    return (available_seasons.index(_CURRENT_SEASON)
            if _CURRENT_SEASON in available_seasons else 0)


def _season_map_scope(matches, league, key):
    """
    Shared League+Season scoping for the season Pass Map/Passes Received/
    Touch Map tabs. Builds the Season dropdown from _available_seasons_for_
    league(), defaulting per _default_season_index().

    Returns (season, keep_ids, restrict_to_man_utd):
      - season: the selected season label ('YYYY/YY'), or None if this
        League has no season data to show at all (caller should bail out
        with an info message in that case, same as the old "no matches for
        this league" check).
      - keep_ids: match_id strings (as str) in this League+Season - filter
        whichever passes/touches table the caller already fetched down to
        this set, the same way it previously filtered on League alone.
      - restrict_to_man_utd: True when a season other than _CURRENT_SEASON
        is selected - the caller should then narrow its own dataframe to
        Man Utd's rows only (hdb._is_man_utd()) before building its Team
        dropdown, rather than showing every other club's incomplete
        earlier-season numbers.
    """
    available_seasons = _available_seasons_for_league(matches, league)
    if not available_seasons:
        return None, set(), False
    season = _narrow_selectbox("Season", available_seasons, key=key,
                                index=_default_season_index(available_seasons))
    in_league = matches[matches["competition"] == league].copy()
    in_league["season"] = in_league["match_date"].apply(hdb._season_label)
    keep_ids = set(in_league.loc[in_league["season"] == season, "match_id"].astype(str))
    restrict_to_man_utd = season != _CURRENT_SEASON
    return season, keep_ids, restrict_to_man_utd


def _fixed_scope_ids(matches, league, season):
    """keep_ids/restrict flag for a League+Season fixed by the Team Page
    (same result _season_map_scope() gives, without rendering its dropdown)."""
    in_league = matches[matches["competition"] == league].copy()
    in_league["season"] = in_league["match_date"].apply(hdb._season_label)
    keep_ids = set(in_league.loc[in_league["season"] == season, "match_id"].astype(str))
    return keep_ids, season != _CURRENT_SEASON


def _render_season_pass_map(db, mode, fixed=None):
    """
    Same chart as _render_pass_map() above, but aggregated across EVERY
    published match in ONE selected competition instead of a single match -
    every pass a player has ever attempted (mode='passer') or received
    (mode='receiver') in that league/cup, plotted on one pitch, so the
    shape reflects a season's worth of games in one competition rather
    than a single match. Reads from the exact same 'passes' table - the
    difference from _render_pass_map() is fetch_passes() being called with
    match_id=None (every match), then narrowed down to the chosen League by
    matching against matches.competition (same "one competition at a time"
    scoping fetch_team_passing_pairs()/the League Table/Team Stats tables
    already give a competition= filter for) - so a team/player who's played
    in more than one competition this season (e.g. Premier League +
    Champions League) never gets both mixed into one map; this Pass Map
    requires picking exactly one, just like Pass Pairs' own League dropdown.

    League is threaded into every downstream widget key (Team, Player)
    below so switching it always hands those widgets a brand-new key with
    no stale prior selection, instead of Streamlit erroring on a team/
    player that doesn't exist in the newly-selected competition - same
    convention _render_pairs_tab() already uses for its own League -> Team
    -> Player cascade.

    Layout, per explicit request: League, then Season, then Team, then
    Player and Pitch Zone sharing one row (see _player_and_zone_row()),
    with the Matchweek range slider (see _matchweek_range_slider())
    underneath everything else, right before the map itself - so it (like
    the Zone filter) only narrows the already-selected player's own data
    rather than gating which teams/players show up in the dropdowns above
    it. mode='passer' filters Zone on each pass's ORIGIN (x, y); mode=
    'receiver' filters on its DESTINATION (end_x, end_y) - both per
    explicit request, same split as _render_pass_map()'s own.
    """
    all_passes = hdb.fetch_passes(db, team=fixed["team"]) if fixed else hdb.fetch_passes(db)
    if all_passes.empty:
        st.info("No pass data saved yet - publish at least one match with 'Save to Database' first.")
        return

    available_leagues = hdb.fetch_available_competitions(db)
    if not available_leagues:
        st.info("No matches saved yet - publish at least one match with 'Save to Database' first.")
        return
    matches = hdb.fetch_matches(db)
    if fixed:  # Team Page: League/Season/Team come from the page itself
        league, season = fixed["league"], fixed["season"]
        keep_ids, restrict_to_man_utd = _fixed_scope_ids(matches, league, season)
    else:
        league = _narrow_selectbox("League", available_leagues, key=f"season_passmap_league_{mode}")
        season, keep_ids, restrict_to_man_utd = _season_map_scope(
            matches, league, key=f"season_passmap_season_{mode}_{league}"
        )
    if season is None:
        st.info(f"No matches saved yet for {league}.")
        return
    # Matches in this League+Season, BEFORE any Matchweek narrowing (that
    # slider is rendered later, below Team/Player/Zone - see this
    # function's own docstring) - used both to filter all_passes below and
    # as _matchweek_range_slider()'s own input once we get there.
    matches_in_scope = matches[matches["match_id"].astype(str).isin(keep_ids)] if not matches.empty else matches

    zone_x_col, zone_y_col = ("x", "y") if mode == "passer" else ("end_x", "end_y")

    all_passes = all_passes[all_passes["match_id"].astype(str).isin(keep_ids)]
    if restrict_to_man_utd:
        all_passes = all_passes[all_passes["team"].apply(hdb._is_man_utd)]
        st.caption(
            "Only Man Utd has complete data saved for earlier seasons right now, "
            "so other clubs are hidden here until that catches up."
        )
    if all_passes.empty:
        st.info(f"No pass data saved yet for {season} {league}"
                + (" (Man Utd only, for now)." if restrict_to_man_utd else "."))
        return

    player_col = "passer" if mode == "passer" else "receiver"
    team_filter = (fixed["team"] if fixed else
                   _team_filter_picker(all_passes, "team", key=f"season_passmap_team_{mode}_{league}_{season}"))

    scoped = all_passes[all_passes["team"] == team_filter]
    players = sorted(scoped[player_col].dropna().unique())
    if not players:
        st.info("No players found for this filter.")
        return
    player, zone = _player_and_zone_row(
        players,
        player_key=f"season_passmap_player_{mode}_{league}_{season}_{team_filter}",
        zone_key=f"season_passmap_zone_{mode}_{league}_{season}_{team_filter}",
    )

    # Matchweek slider sits below everything else (per this function's own
    # docstring) - narrows keep_ids ONLY for the final fetch below, same
    # treatment the Zone filter already gets, rather than gating Team/
    # Player dropdown population above.
    keep_ids, _mw_narrowed = _matchweek_range_slider(
        f"season_passmap_matchweek_{mode}_{league}_{season}_{team_filter}", matches_in_scope
    )

    if mode == "passer":
        player_passes = hdb.fetch_passes(db, passer=player, team=team_filter)
    else:
        player_passes = hdb.fetch_passes(db, receiver=player, team=team_filter, completed_only=True)
    # fetch_passes() above pulls every saved match for this player/team -
    # re-apply the same League/Season/Matchweek scope as `all_passes` (via
    # keep_ids) and the same Pitch Zone scope, so a player who's played in
    # more than one competition - or whose other matches fall outside the
    # chosen matchweek range/pitch zone - doesn't have that other data
    # sneak back in here.
    player_passes = player_passes[player_passes["match_id"].astype(str).isin(keep_ids)]
    player_passes = player_passes[_pitch_zone_mask(player_passes, zone, zone_x_col, zone_y_col)]

    if player_passes.empty:
        st.info(f"No {'passes' if mode == 'passer' else 'received passes'} found for {player} in {league}"
                + ("" if zone == "All zones" else " in this pitch zone") + ".")
        return

    player_passes = player_passes.rename(columns={"end_x": "endX", "end_y": "endY"})
    n_matches = player_passes["match_id"].nunique()

    total = len(player_passes)
    progressive = int(player_passes["is_progressive"].sum())
    key_passes = int(player_passes["is_key_pass"].sum())

    if mode == "passer":
        completed = int(player_passes["completed"].sum())
        c1, c2, c3, c4, c5 = st.columns(5)
        c1.metric("Matches", n_matches)
        c2.metric("Passes Attempted", total)
        c3.metric("Completion %", f"{completed / total * 100:.0f}%")
        c4.metric("Progressive", progressive)
        c5.metric("Key Passes (xA-adjacent)", key_passes)
        stat_items = [
            (f"{total} Attempted", TITLE_COLOR),
            (f"{completed / total * 100:.0f}% Completion", TITLE_COLOR),
            (f"{progressive} Progressive", PASS_CATEGORY_COLORS["Progressive"]),
            (f"{key_passes} Key Passes", PASS_CATEGORY_COLORS["Key Pass"]),
        ]
        _zp = _ZONE_TITLE_PREFIX.get(zone, "All")
        title_suffix = f"{_zp} Passes"
    else:
        c1, c2, c3, c4 = st.columns(4)
        c1.metric("Matches", n_matches)
        c2.metric("Passes Received", total)
        c3.metric("Progressive", progressive)
        c4.metric("Key Passes (xA-adjacent)", key_passes)
        stat_items = [
            (f"{total} Received", TITLE_COLOR),
            (f"{progressive} Progressive", PASS_CATEGORY_COLORS["Progressive"]),
            (f"{key_passes} Key Passes", PASS_CATEGORY_COLORS["Key Pass"]),
        ]
        _zp = _ZONE_TITLE_PREFIX.get(zone, "All")
        title_suffix = f"{_zp} Passes Received"

    # team_filter is always a real, required team now (see
    # _team_filter_picker()'s own docstring) - no "All teams"/fallback
    # branch needed here any more.
    player_team = team_filter

    # Line 2 of the title: "{current season} {league}" (e.g. "2026-27
    # Premier League") derived from these actual matches - see
    # _current_season_and_league()'s own docstring. Falls back to the
    # plain match-count subtitle if that can't be determined (e.g. no
    # competition saved on these matches yet).
    subtitle = (_current_season_and_league(db, player_passes["match_id"].unique().tolist())
                or f"Season - {n_matches} match(es)")

    fig = plot_pass_map(player_passes, player, player_team, None, None, stat_items,
                         title_suffix=title_suffix, subtitle=subtitle)

    png_buf = io.BytesIO()
    fig.savefig(png_buf, format="png", dpi=220, facecolor=fig.get_facecolor())
    png_buf.seek(0)
    st.image(png_buf, width=420)

    download_buf = io.BytesIO()
    fig.savefig(download_buf, format="png", dpi=300, facecolor=fig.get_facecolor())
    download_buf.seek(0)
    st.download_button(
        label=f"Download {title_suffix} (PNG)",
        data=download_buf,
        file_name=f"{player.replace(' ', '_')}_season_{title_suffix.lower().replace(' ', '_')}.png",
        mime="image/png",
        key=f"season_passmap_download_{mode}",
    )
    plt.close(fig)


def _render_season_touchmap(db):
    """
    Touch map aggregated across every published match in ONE selected
    competition - every touch a player's had, any event type (see
    whoscored_report.compute_all_touches()), plotted on one pitch, shaded
    with a smoothed density where there's enough data to support one. Only
    matches saved AFTER the touches table existed have any rows here (see
    history_db.py's schema docstring), so older published matches won't
    contribute.

    Same League scoping as _render_season_pass_map() above (matching
    against matches.competition) - see that function's own docstring for
    why this matters (a team/player who's played in more than one
    competition this season shouldn't have both mixed into one map) and
    for the "thread League into every downstream widget key" convention
    this mirrors. Also adds the same Matchweek range slider and Pitch Zone
    filter as that function, with the same layout per explicit request:
    League, Season, Team, then Player and Pitch Zone sharing one row (see
    _player_and_zone_row()), with the Matchweek slider underneath
    everything else - a Touch Map only has one location per row, so the
    Zone filter always applies to plain (x, y), unlike the passer/receiver
    split _render_season_pass_map() needs.
    """
    all_touches = hdb.fetch_touches(db)
    if all_touches.empty:
        st.info(
            "No touch data saved yet. This needs matches saved AFTER the touches table was added - "
            "re-run 'Save to Database' on your matches in the combined report app to backfill it."
        )
        return

    available_leagues = hdb.fetch_available_competitions(db)
    if not available_leagues:
        st.info("No matches saved yet - publish at least one match with 'Save to Database' first.")
        return
    league = _narrow_selectbox("League", available_leagues, key="season_touchmap_league")
    matches = hdb.fetch_matches(db)
    season, keep_ids, restrict_to_man_utd = _season_map_scope(
        matches, league, key=f"season_touchmap_season_{league}"
    )
    if season is None:
        st.info(f"No matches saved yet for {league}.")
        return
    # Matches in this League+Season, BEFORE any Matchweek narrowing (that
    # slider is rendered later, below Team/Player/Zone).
    matches_in_scope = matches[matches["match_id"].astype(str).isin(keep_ids)] if not matches.empty else matches

    all_touches = all_touches[all_touches["match_id"].astype(str).isin(keep_ids)]
    if restrict_to_man_utd:
        all_touches = all_touches[all_touches["team"].apply(hdb._is_man_utd)]
        st.caption(
            "Only Man Utd has complete data saved for earlier seasons right now, "
            "so other clubs are hidden here until that catches up."
        )
    if all_touches.empty:
        st.info(f"No touch data saved yet for {season} {league}"
                + (" (Man Utd only, for now)." if restrict_to_man_utd else "."))
        return

    team_filter = _team_filter_picker(all_touches, "team", key=f"season_touchmap_team_{league}_{season}")
    scoped = all_touches[all_touches["team"] == team_filter]
    players = sorted(scoped["player"].dropna().unique())
    if not players:
        st.info("No players found for this filter.")
        return
    player, zone = _player_and_zone_row(
        players,
        player_key=f"season_touchmap_player_{league}_{season}_{team_filter}",
        zone_key=f"season_touchmap_zone_{league}_{season}_{team_filter}",
    )

    # Matchweek slider sits below everything else (per this function's own
    # docstring) - narrows keep_ids ONLY for the final fetch below, same
    # treatment the Zone filter already gets, rather than gating Team/
    # Player dropdown population above.
    keep_ids, _mw_narrowed = _matchweek_range_slider(
        f"season_touchmap_matchweek_{league}_{season}_{team_filter}", matches_in_scope
    )

    player_touches = hdb.fetch_touches(db, player=player, team=team_filter)
    # Re-apply the same League/Season/Matchweek scope fetch_touches() above
    # doesn't know about (it just fetches every saved match for this
    # player/team) - see _render_season_pass_map()'s own comment on the
    # identical step - plus the same Pitch Zone scope.
    player_touches = player_touches[player_touches["match_id"].astype(str).isin(keep_ids)]
    player_touches = player_touches[_pitch_zone_mask(player_touches, zone, "x", "y")]
    if player_touches.empty:
        st.info(f"No touches found for {player} in {league}"
                + ("" if zone == "All zones" else " in this pitch zone") + ".")
        return

    n_matches = player_touches["match_id"].nunique()
    st.metric("Matches", n_matches)
    stat_items = [(f"{len(player_touches)} Touches", TITLE_COLOR), (f"{n_matches} Matches", TITLE_COLOR)]

    # team_filter is always a real, required team now (see
    # _team_filter_picker()'s own docstring) - no "All teams"/fallback
    # branch needed here any more.
    player_team = team_filter

    # Line 2 of the title: "{current season} {league}" - see
    # _current_season_and_league()'s own docstring; falls back to the
    # plain match-count subtitle if that can't be determined.
    subtitle = (_current_season_and_league(db, player_touches["match_id"].unique().tolist())
                or f"Season - {n_matches} match(es)")

    fig = plot_touch_map(player_touches, player, player_team=player_team,
                          subtitle=subtitle, title_suffix=f"{_ZONE_TITLE_PREFIX.get(zone, 'All')} Touches", stat_items=stat_items)

    png_buf = io.BytesIO()
    fig.savefig(png_buf, format="png", dpi=220, facecolor=fig.get_facecolor())
    png_buf.seek(0)
    st.image(png_buf, width=420)

    download_buf = io.BytesIO()
    fig.savefig(download_buf, format="png", dpi=300, facecolor=fig.get_facecolor())
    download_buf.seek(0)
    st.download_button(
        label="Download Season Touch Map (PNG)",
        data=download_buf,
        file_name=f"{player.replace(' ', '_')}_season_touchmap.png",
        mime="image/png",
        key="season_touchmap_download",
    )
    plt.close(fig)


def _render_season_carry_map(db, fixed=None):
    """
    Carries Map aggregated across every published match in ONE selected
    competition - every inferred carry a player has made, plotted on one
    pitch with arrowhead-style lines.  Same League/Season/Team/Player/Zone/
    Matchweek scoping as _render_season_touchmap() above.
    """
    all_carries = hdb.fetch_carries(db, team=fixed["team"]) if fixed else hdb.fetch_carries(db)
    if all_carries.empty:
        st.info(
            "No carry data saved yet. This needs matches saved AFTER the carries table was added - "
            "re-run 'Save to Database' on your matches in the combined report app to backfill it."
        )
        return

    available_leagues = hdb.fetch_available_competitions(db)
    if not available_leagues:
        st.info("No matches saved yet - publish at least one match with 'Save to Database' first.")
        return
    matches = hdb.fetch_matches(db)
    if fixed:  # Team Page: League/Season/Team come from the page itself
        league, season = fixed["league"], fixed["season"]
        keep_ids, restrict_to_man_utd = _fixed_scope_ids(matches, league, season)
    else:
        league = _narrow_selectbox("League", available_leagues, key="season_carrymap_league")
        season, keep_ids, restrict_to_man_utd = _season_map_scope(
            matches, league, key=f"season_carrymap_season_{league}"
        )
    if season is None:
        st.info(f"No matches saved yet for {league}.")
        return
    matches_in_scope = matches[matches["match_id"].astype(str).isin(keep_ids)] if not matches.empty else matches

    all_carries = all_carries[all_carries["match_id"].astype(str).isin(keep_ids)]
    if restrict_to_man_utd:
        all_carries = all_carries[all_carries["team"].apply(hdb._is_man_utd)]
        st.caption(
            "Only Man Utd has complete data saved for earlier seasons right now, "
            "so other clubs are hidden here until that catches up."
        )
    if all_carries.empty:
        st.info(f"No carry data saved yet for {season} {league}"
                + (" (Man Utd only, for now)." if restrict_to_man_utd else "."))
        return

    team_filter = (fixed["team"] if fixed else
                   _team_filter_picker(all_carries, "team", key=f"season_carrymap_team_{league}_{season}"))
    scoped = all_carries[all_carries["team"] == team_filter]
    players = sorted(scoped["player"].dropna().unique())
    if not players:
        st.info("No players found for this filter.")
        return
    player, zone = _player_and_zone_row(
        players,
        player_key=f"season_carrymap_player_{league}_{season}_{team_filter}",
        zone_key=f"season_carrymap_zone_{league}_{season}_{team_filter}",
    )

    keep_ids, _mw_narrowed = _matchweek_range_slider(
        f"season_carrymap_matchweek_{league}_{season}_{team_filter}", matches_in_scope
    )

    player_carries = hdb.fetch_carries(db, player=player, team=team_filter)
    player_carries = player_carries[player_carries["match_id"].astype(str).isin(keep_ids)]
    player_carries = player_carries[_pitch_zone_mask(player_carries, zone, "x", "y")]
    if player_carries.empty:
        st.info(f"No carries found for {player} in {league}"
                + ("" if zone == "All zones" else " in this pitch zone") + ".")
        return

    player_carries = player_carries.rename(columns={"end_x": "endX", "end_y": "endY"})
    n_matches = player_carries["match_id"].nunique()

    total = len(player_carries)
    progressive = int(player_carries["is_progressive"].sum())
    into_final_third = int(player_carries["into_final_third"].sum())
    into_box = int(player_carries["into_box"].sum())
    carry_to_shot = int(player_carries["ends_with_shot"].sum()) if "ends_with_shot" in player_carries.columns else 0

    c1, c2, c3, c4, c5, c6 = st.columns(6)
    c1.metric("Matches", n_matches)
    c2.metric("Total Carries", total)
    c3.metric("Progressive", progressive)
    c4.metric("Into Final Third", into_final_third)
    c5.metric("Into Box", into_box)
    c6.metric("Carry to Shot", carry_to_shot)

    stat_items = [
        (f"{total} Carries", TITLE_COLOR),
        (f"{progressive} Progressive", CARRY_CATEGORY_COLORS["Progressive"]),
        (f"{into_final_third} Into Final Third", CARRY_CATEGORY_COLORS["Into Final Third"]),
        (f"{into_box} Into Box", CARRY_CATEGORY_COLORS["Into Box"]),
        (f"{carry_to_shot} Carry to Shot", CARRY_CATEGORY_COLORS["Carry to Shot"]),
    ]
    xt_total = player_carries["xt_carry"].sum() if "xt_carry" in player_carries.columns else 0
    if xt_total > 0:
        stat_items.append((f"{xt_total:.2f} xT", TITLE_COLOR))

    player_team = team_filter
    subtitle = (_current_season_and_league(db, player_carries["match_id"].unique().tolist())
                or f"Season - {n_matches} match(es)")

    fig = plot_carry_map(player_carries, player, player_team, None, None, stat_items,
                          title_suffix=f"{_ZONE_TITLE_PREFIX.get(zone, 'All')} Carries", subtitle=subtitle)

    png_buf = io.BytesIO()
    fig.savefig(png_buf, format="png", dpi=220, facecolor=fig.get_facecolor())
    png_buf.seek(0)
    st.image(png_buf, width=420)

    download_buf = io.BytesIO()
    fig.savefig(download_buf, format="png", dpi=300, facecolor=fig.get_facecolor())
    download_buf.seek(0)
    st.download_button(
        label="Download Season Carries Map (PNG)",
        data=download_buf,
        file_name=f"{player.replace(' ', '_')}_season_carries_map.png",
        mime="image/png",
        key="season_carrymap_download",
    )
    plt.close(fig)


def _render_pairs_tab(db, mode, fixed=None):
    """
    Shared renderer for the Pass Pairs / Shot Pairs tabs - "look and
    function the exact same way" per request, just fed from history_db.
    fetch_team_passing_pairs()/fetch_team_shot_pairs() respectively.
    Cascading dropdowns: League -> Team -> Player -> a specific match or
    "Full Season" (every one of that team's matches in that league). Two
    tables side by side, built from the same pair counts but read from
    opposite columns:
      - mode='pass': left = every player the selected player completed a
        pass TO (passer == player), right = every player who completed a
        pass TO the selected player (receiver == player).
      - mode='shot': left = every shot-taker the selected player set up
        with a pass that led to a shot (passer == player, i.e. assists BY
        this player), right = every player whose pass led to a shot BY the
        selected player (shot_taker == player, i.e. who assisted THEM).
    Each dropdown's key includes every dropdown above it in the cascade
    (league, then +team, then +player) so changing an upstream choice
    gives the downstream widget a brand-new key with no stale prior
    selection - Streamlit then falls back to its own index=0 default
    instead of erroring on an option that no longer exists (e.g. a player
    who only exists on the previously-selected team).
    """
    if mode == "pass":
        fetch_pairs = hdb.fetch_team_passing_pairs
        passer_col, receiver_col = "passer", "receiver"
        count_label = "Passes Completed"
        empty_msg = "No passing pair data saved for {team} in {league}."
        left_header, right_header = "Passes by {player}", "Passes Received by {player}"
        left_col_label, right_col_label = "Receiver", "Passer"
    else:
        fetch_pairs = hdb.fetch_team_shot_pairs
        passer_col, receiver_col = "passer", "shot_taker"
        count_label = "Shots"
        empty_msg = "No shot pair data saved for {team} in {league}."
        left_header, right_header = "Assists by {player}", "{player}'s Shots (by Assister)"
        left_col_label, right_col_label = "Shot Taker", "Passer"

    key_ns = "passpairs" if mode == "pass" else "shotpairs"

    available_leagues = hdb.fetch_available_competitions(db)
    if not available_leagues:
        st.info("No matches saved yet - publish at least one match with 'Save to Database' first.")
        return
    if fixed:  # Team Page: League/Team come from the page itself
        league, team = fixed["league"], fixed["team"]
    else:
        league = _narrow_selectbox("League", available_leagues, key=f"{key_ns}_league")
        teams = hdb.fetch_teams_for_competition(db, league)
        if not teams:
            st.info(f"No teams found for {league}.")
            return
        team = _narrow_selectbox("Team", teams, key=f"{key_ns}_team_{league}", format_func=_display_team_name)

    team_matches = hdb.fetch_team_matches_for_competition(db, team, league)
    season_ids = None
    if fixed and fixed.get("season"):  # Team Page: just that page's season
        team_matches = team_matches[team_matches["match_date"].apply(hdb._season_label) == fixed["season"]]
        season_ids = set(team_matches["match_id"].astype(str))
    season_pairs = fetch_pairs(db, team, match_id=None, competition=league, match_ids=season_ids)
    if season_pairs.empty:
        st.info(empty_msg.format(team=_display_team_name(team), league=league))
        return
    players = sorted(set(season_pairs[passer_col].dropna()) | set(season_pairs[receiver_col].dropna()))
    if not players:
        st.info(empty_msg.format(team=_display_team_name(team), league=league))
        return
    player = _narrow_selectbox("Player", players, key=f"{key_ns}_player_{league}_{team}")

    match_options = {"Full Season": None}
    for r in team_matches.itertuples():
        match_options[f"{_display_team_name(r.home_team)} vs {_display_team_name(r.away_team)} ({r.match_date})"] = r.match_id
    match_label = _narrow_selectbox("Match", list(match_options.keys()), key=f"{key_ns}_match_{league}_{team}")
    match_id = match_options[match_label]
    season_match_ids = set(team_matches["match_id"].astype(str))

    pairs = season_pairs if match_id is None else fetch_pairs(db, team, match_id=match_id)
    if pairs.empty:
        st.info(f"No {'passing' if mode == 'pass' else 'shot'} pair data for {match_label}.")
        return

    left = (pairs.loc[pairs[passer_col] == player, [receiver_col, "count"]]
            .rename(columns={receiver_col: left_col_label, "count": count_label})
            .sort_values(count_label, ascending=False)
            .reset_index(drop=True))
    right = (pairs.loc[pairs[receiver_col] == player, [passer_col, "count"]]
             .rename(columns={passer_col: right_col_label, "count": count_label})
             .sort_values(count_label, ascending=False)
             .reset_index(drop=True))

    # Selecting a row on either side (a specific teammate) drills down into
    # the actual Pass Map for that exact passer -> receiver pair - see
    # _render_pair_pass_map()'s docstring for why this always pulls from
    # the full 'passes' table rather than being limited to shot-creating
    # passes, even on the Shot Pairs tab. selection_mode="single-row" +
    # on_select="rerun" is native st.dataframe row-selection (no custom
    # click-handling/page reload needed); the key includes every upstream
    # dropdown choice so switching league/team/player/match clears any
    # stale selection instead of pointing at a row that no longer exists.
    scope_key = f"{league}_{team}_{player}_{match_label}"
    col1, col2 = st.columns(2)
    with col1:
        st.subheader(left_header.format(player=player))
        if left.empty:
            st.info("No data for this player/scope.")
        else:
            left_event = st.dataframe(
                left, use_container_width=False, hide_index=True,
                height=_no_scroll_height(left),
                on_select="rerun", selection_mode="single-row",
                key=f"{key_ns}_left_{scope_key}",
            )
            selected = left_event.selection.rows if left_event is not None else []
            if selected:
                other = left.iloc[selected[0]][left_col_label]
                st.divider()
                _render_pair_pass_map(db, team, passer=player, receiver=other,
                                       match_id=match_id, season_match_ids=season_match_ids)
    with col2:
        st.subheader(right_header.format(player=player))
        if right.empty:
            st.info("No data for this player/scope.")
        else:
            right_event = st.dataframe(
                right, use_container_width=False, hide_index=True,
                height=_no_scroll_height(right),
                on_select="rerun", selection_mode="single-row",
                key=f"{key_ns}_right_{scope_key}",
            )
            selected = right_event.selection.rows if right_event is not None else []
            if selected:
                other = right.iloc[selected[0]][right_col_label]
                st.divider()
                _render_pair_pass_map(db, team, passer=other, receiver=player,
                                       match_id=match_id, season_match_ids=season_match_ids)


def _render_pair_pass_map(db, team, passer, receiver, match_id, season_match_ids,
                           minute_min=None, minute_max=None):
    """
    Drill-down for the Pass Pairs/Shot Pairs tabs: clicking a row in either
    side table on _render_pairs_tab() shows the real Pass Map for that
    specific passer -> receiver pair (e.g. Benjamin Sesko, all passes
    received from Bruno Fernandes) - every completed pass between exactly
    these two players, scoped to whichever match or "Full Season" selection
    was already active on that tab. Deliberately reads from the full
    'passes' table via fetch_passes(passer=, receiver=) rather than being
    limited to shot-creating (SCA1) passes even when reached from the Shot
    Pairs tab - the point of this view is "how do these two actually
    connect on the pitch", not just the one pass that led to a shot.
    Reuses pitch_viz.plot_pass_map() exactly like the Pass Map/Season Pass
    Map tabs (see _render_pass_map()/_render_season_pass_map()), just
    filtered to one specific pair instead of one player's every pass.

    minute_min/minute_max: only meaningful (and only ever passed) when
    match_id is not None - the per-match Pass Pairs/Shot Pairs tab's own
    minute slider (see _render_match_pairs_tab()) - so a drill-down from a
    minute-filtered Pair table stays consistent with that same range.
    """
    if match_id is not None:
        pair_passes = hdb.fetch_passes(db, match_id=match_id, team=team, passer=passer,
                                        receiver=receiver, completed_only=True,
                                        minute_min=minute_min, minute_max=minute_max)
    else:
        pair_passes = hdb.fetch_passes(db, team=team, passer=passer, receiver=receiver,
                                        completed_only=True)
        if not pair_passes.empty:
            pair_passes = pair_passes[pair_passes["match_id"].astype(str).isin(season_match_ids)]

    st.markdown(f"**Pass Map: {passer} → {receiver}**")
    if pair_passes.empty:
        st.info(f"No completed passes found from {passer} to {receiver} for this scope.")
        return

    pair_passes = pair_passes.rename(columns={"end_x": "endX", "end_y": "endY"})
    n_matches = pair_passes["match_id"].nunique()
    total = len(pair_passes)
    progressive = int(pair_passes["is_progressive"].sum())
    key_passes = int(pair_passes["is_key_pass"].sum())

    c1, c2, c3 = st.columns(3)
    c1.metric("Passes Completed", total)
    c2.metric("Progressive", progressive)
    c3.metric("Key Passes", key_passes)
    stat_items = [
        (f"{total} Completed", TITLE_COLOR),
        (f"{progressive} Progressive", PASS_CATEGORY_COLORS["Progressive"]),
        (f"{key_passes} Key Passes", PASS_CATEGORY_COLORS["Key Pass"]),
    ]

    if match_id is not None:
        matches = hdb.fetch_matches(db)
        match_row = matches.loc[matches["match_id"] == match_id]
        home_team = _display_team_name(match_row["home_team"].iloc[0]) if not match_row.empty else None
        away_team = _display_team_name(match_row["away_team"].iloc[0]) if not match_row.empty else None
        match_date = (_split_date_and_kickoff(match_row["match_date"].iloc[0])[0]
                      if not match_row.empty else None)
        competition_raw = match_row["competition"].iloc[0] if not match_row.empty else None
        competition = competition_raw if pd.notna(competition_raw) else None
        subtitle = None
    else:
        home_team = away_team = None
        match_date = None
        competition = None
        subtitle = (_current_season_and_league(db, pair_passes["match_id"].unique().tolist())
                    or f"Season - {n_matches} match(es)")

    fig = plot_pass_map(pair_passes, receiver, team, home_team, away_team, stat_items,
                         title_suffix=f"Passes Received from {passer}",
                         subtitle=subtitle, match_date=match_date, competition=competition)

    png_buf = io.BytesIO()
    fig.savefig(png_buf, format="png", dpi=220, facecolor=fig.get_facecolor())
    png_buf.seek(0)
    st.image(png_buf, width=420)

    download_buf = io.BytesIO()
    fig.savefig(download_buf, format="png", dpi=300, facecolor=fig.get_facecolor())
    download_buf.seek(0)
    st.download_button(
        label="Download Pass Map (PNG)",
        data=download_buf,
        file_name=f"{passer.replace(' ', '_')}_to_{receiver.replace(' ', '_')}_passmap.png",
        mime="image/png",
        key=f"pairpassmap_dl_{passer}_{receiver}_{match_id}",
    )
    plt.close(fig)


def _render_match_pairs_tab(db, mode, match_id, home_team, away_team):
    """
    Pass Pairs / Shot Pairs for ONE match's own report - the same left/
    right passer<->receiver (or assister<->shot-taker) matrix and click-
    to-drill-down Pass Map as the main dashboard's Pass Pairs/Shot Pairs
    tabs (_render_pairs_tab() above), just scoped to this match's two
    teams instead of a League -> Team -> Player -> Match cascade, since
    match_id/home_team/away_team are already fixed by the match report
    itself. Only two dropdowns here: Team (Home/Away) and Player (that
    team's own roster for this match) - no League or Match picker.

    Widget keys are all prefixed with a match_id-specific namespace (see
    key_ns below) so they can never collide with the main dashboard's own
    'passpairs_'/'shotpairs_' widget keys, or with a different match's
    report - both routes are mutually exclusive per script run today (see
    _render_pairs_tab()'s own docstring on this), but the match_id-scoped
    prefix keeps that true even if that ever changes.
    """
    if mode == "pass":
        fetch_pairs = hdb.fetch_team_passing_pairs
        passer_col, receiver_col = "passer", "receiver"
        count_label = "Passes Completed"
        empty_msg = "No passing pair data saved for {team} in this match."
        left_header, right_header = "Passes by {player}", "Passes Received by {player}"
        left_col_label, right_col_label = "Receiver", "Passer"
    else:
        fetch_pairs = hdb.fetch_team_shot_pairs
        passer_col, receiver_col = "passer", "shot_taker"
        count_label = "Shots"
        empty_msg = "No shot pair data saved for {team} in this match."
        left_header, right_header = "Assists by {player}", "{player}'s Shots (by Assister)"
        left_col_label, right_col_label = "Shot Taker", "Passer"

    key_ns = f"mt{'passpairs' if mode == 'pass' else 'shotpairs'}_{match_id}"

    max_minute = hdb.fetch_match_max_minute(db, match_id)
    minute_min, minute_max = _minute_range_slider(f"{key_ns}_minutes", max_minute)

    team = _narrow_selectbox(
        "Team", [home_team, away_team], key=f"{key_ns}_team", format_func=_display_team_name
    )

    pairs = fetch_pairs(db, team, match_id=match_id, minute_min=minute_min, minute_max=minute_max)
    if pairs.empty:
        st.info(empty_msg.format(team=_display_team_name(team)))
        return
    players = sorted(set(pairs[passer_col].dropna()) | set(pairs[receiver_col].dropna()))
    if not players:
        st.info(empty_msg.format(team=_display_team_name(team)))
        return
    player = _narrow_selectbox("Player", players, key=f"{key_ns}_player_{team}")

    left = (pairs.loc[pairs[passer_col] == player, [receiver_col, "count"]]
            .rename(columns={receiver_col: left_col_label, "count": count_label})
            .sort_values(count_label, ascending=False)
            .reset_index(drop=True))
    right = (pairs.loc[pairs[receiver_col] == player, [passer_col, "count"]]
             .rename(columns={passer_col: right_col_label, "count": count_label})
             .sort_values(count_label, ascending=False)
             .reset_index(drop=True))

    # season_match_ids is always empty here - _render_pair_pass_map() only
    # reads it when match_id is None (its own "Full Season" branch), and
    # this tab always has a real match_id, so there's nothing to pass.
    scope_key = f"{team}_{player}"
    col1, col2 = st.columns(2)
    with col1:
        st.subheader(left_header.format(player=player))
        if left.empty:
            st.info("No data for this player.")
        else:
            left_event = st.dataframe(
                left, use_container_width=False, hide_index=True,
                height=_no_scroll_height(left),
                on_select="rerun", selection_mode="single-row",
                key=f"{key_ns}_left_{scope_key}",
            )
            selected = left_event.selection.rows if left_event is not None else []
            if selected:
                other = left.iloc[selected[0]][left_col_label]
                st.divider()
                _render_pair_pass_map(db, team, passer=player, receiver=other,
                                       match_id=match_id, season_match_ids=set(),
                                       minute_min=minute_min, minute_max=minute_max)
    with col2:
        st.subheader(right_header.format(player=player))
        if right.empty:
            st.info("No data for this player.")
        else:
            right_event = st.dataframe(
                right, use_container_width=False, hide_index=True,
                height=_no_scroll_height(right),
                on_select="rerun", selection_mode="single-row",
                key=f"{key_ns}_right_{scope_key}",
            )
            selected = right_event.selection.rows if right_event is not None else []
            if selected:
                other = right.iloc[selected[0]][right_col_label]
                st.divider()
                _render_pair_pass_map(db, team, passer=other, receiver=player,
                                       match_id=match_id, season_match_ids=set(),
                                       minute_min=minute_min, minute_max=minute_max)


# Explicit list (rather than reaching into history_db._PER90_STATS, a
# private constant) of which General Stats columns get a Per 90 rate on
# the league-wide Player Stats tab - deliberately excludes Age/Appearances/
# Starts/Minutes (never a "per 90" quantity) and PK/PK Attempted/Sprints/
# Yellow Cards/Red Cards (plain counts nobody expresses as a per-90 rate
# on this project's own Team Page either) - same set history_db.py's own
# fetch_team_season_scoring_stats() already treats as "per 90-worthy".
_PLAYER_STATS_GENERAL_PER90_COLS = ["Goals", "Assists", "Shots", "NPxG", "xA", "SCA"]

_PLAYER_STATS_ROWS_PER_PAGE = 30


def _render_player_stats_table(key, title, df, per90_cols):
    """
    One table on the Player Stats tab (General Stats/Possession/Passing/
    Defensive Actions/Defensive Action Locations) - shared rendering for
    all 5: a subheader + Per 90 toggle on one row, a "Sort by" column
    picker on a second row, a 30-row cap with a "Show More" button beneath
    (adds _PLAYER_STATS_ROWS_PER_PAGE more rows per click - a plain
    session_state counter keyed to `key`, so each of the 5 tables expands
    independently), and the table itself.

    df must already carry the columns to show in Totals view (Team right
    after Player, per _fetch_league_season_table()'s own convention);
    per90_cols is the exact list of columns _convert_to_per90_league()
    should convert when the toggle is on - the 4 simple category tables
    pass every stat column they have, General Stats passes just
    _PLAYER_STATS_GENERAL_PER90_COLS (see that constant's own comment).

    SORTING (see _PLAYER_STATS_ROWS_PER_PAGE/rows_shown below): this
    function sorts the FULL df - every player in this league/season, not
    just whichever page is currently on screen - by whichever column the
    "Sort by" dropdown has selected, THEN truncates to rows_shown. This is
    deliberately a real widget rather than relying on st.dataframe's own
    built-in click-a-column-header sort: that native sort only ever
    reorders whatever rows were already sent to the browser (display_df,
    already capped at rows_shown) - it can't reach back into row 31+ to
    pull in whoever actually leads a different stat. Confirmed bug this
    fixes: switching "categories" (sorting by a different stat) previously
    just reshuffled the same 30 players already on screen instead of
    re-deriving the true top 30 for that stat from the whole league.
    Native header-click sort still works on top of this, but only ever
    reorders the current page - the caption below says so.
    """
    header_col, toggle_col = st.columns([5, 1])
    with header_col:
        st.subheader(title)
    with toggle_col:
        show_per90 = st.toggle(
            "Per 90", key=f"player_stats_per90_{key}",
            help=f"Converts to (stat / Minutes) x 90 rates, limited to players with at least "
                 f"{int(_PLAYER_STATS_MIN_MINUTES_FRACTION * 100)}% of their own club's available "
                 f"minutes this season.",
        )
    # df has already been converted to Per 90 (and minimum-minutes-filtered)
    # by the caller if the toggle is on - see _render_player_stats_tab()'s
    # _totals_or_per90() closure - so this function only draws the toggle
    # widget itself (above) and the caption/empty-state that go with it.
    if show_per90:
        st.caption(
            f"Only players with at least {int(_PLAYER_STATS_MIN_MINUTES_FRACTION * 100)}% of their "
            "own club's available minutes this season are shown."
        )
        if df.empty:
            st.info("No players meet the minimum-minutes threshold for this league/season.")
            return
    elif df.empty:
        st.info("No data saved yet for this league/season.")
        return

    # Sort-by widget - every numeric stat column is a candidate, plus
    # 'Player'/'Team' (alphabetical) so those are reachable too. Defaults to
    # per90_cols[0] (this table's own natural "leaderboard" stat - e.g.
    # Goals for General Stats, matching fetch_league_season_scoring_stats()'s
    # own default sort) the first time this table renders, then remembers
    # whatever the user picked via session_state, same pattern as rows_key
    # below.
    sortable_cols = [c for c in df.columns if c != "Position"]
    default_sort_col = per90_cols[0] if per90_cols and per90_cols[0] in sortable_cols else (
        sortable_cols[0] if sortable_cols else None
    )
    sort_col_key = f"{key}_sort_col"
    sort_dir_key = f"{key}_sort_asc"
    if sort_col_key not in st.session_state or st.session_state[sort_col_key] not in sortable_cols:
        st.session_state[sort_col_key] = default_sort_col

    sort_col_widget, sort_dir_widget, _spacer = st.columns([2, 1, 3])
    with sort_col_widget:
        sort_col = st.selectbox("Sort by", sortable_cols, key=sort_col_key)
    with sort_dir_widget:
        ascending = st.checkbox(
            "Ascending", key=sort_dir_key,
            help="Off (default) shows highest first - on shows lowest first.",
        )

    df = df.sort_values(sort_col, ascending=ascending, na_position="last", kind="mergesort")

    rows_key = f"{key}_rows_shown"
    rows_shown = st.session_state.get(rows_key, _PLAYER_STATS_ROWS_PER_PAGE)
    display_df = df.head(rows_shown).reset_index(drop=True)
    # 3-letter club code for display only (_team_abbreviation()) - applied
    # here, after pagination/sorting/per-90 filtering are all already done,
    # so it never affects which rows are shown or how they're ordered.
    if "Team" in display_df.columns:
        display_df["Team"] = display_df["Team"].map(_team_abbreviation)
    st.dataframe(display_df, use_container_width=False, hide_index=True,
                 height=_no_scroll_height(display_df))
    st.caption(
        "Clicking a column header re-sorts only the rows currently shown below - use the \"Sort by\" "
        "dropdown above to re-rank every player in the league by a different stat."
    )
    if rows_shown < len(df):
        if st.button(f"Show More ({rows_shown} of {len(df)})", key=f"{key}_show_more"):
            st.session_state[rows_key] = rows_shown + _PLAYER_STATS_ROWS_PER_PAGE
            st.rerun()


_PLAYER_STATS_SHOOTING_PER90_COLS = ["Shots", "NP Goals", "NPxG", "PS-xG"]

# Columns from fetch_team_season_shooting() that are baked-in rates or
# ratios and should be DROPPED on the league-wide Player Stats tab (that
# tab has its own Per 90 toggle that converts the raw columns instead).
_SHOOTING_DROP_FOR_LEAGUE = {"NPxG (Per 90)", "Shots (Per 90)"}

_SHOOTING_DECIMAL_COLS = {"NPxG", "PS-xG", "G-NPxG", "xG/Shot", "NPxG (Per 90)", "Shots (Per 90)"}


def _render_player_stats_shooting_table(key, title, df, per90_cols,
                                        minutes_lookup, team_available_minutes):
    """
    Shooting table on the league-wide Player Stats tab - same subheader/
    Per 90 toggle/sort-by/pagination pattern as _render_player_stats_table(),
    but uses custom HTML instead of st.dataframe so the G-NPxG column can
    show per-cell text color (dark green > 0, dark red < 0).
    """
    header_col, toggle_col = st.columns([5, 1])
    with header_col:
        st.subheader(title)
    with toggle_col:
        show_per90 = st.toggle(
            "Per 90", key=f"player_stats_per90_{key}",
            help=f"Converts to (stat / Minutes) x 90 rates, limited to players with at least "
                 f"{int(_PLAYER_STATS_MIN_MINUTES_FRACTION * 100)}% of their own club's available "
                 f"minutes this season.",
        )
    if show_per90:
        df = _convert_to_per90_league(df, minutes_lookup, team_available_minutes, per90_cols)
        st.caption(
            f"Only players with at least {int(_PLAYER_STATS_MIN_MINUTES_FRACTION * 100)}% of their "
            "own club's available minutes this season are shown."
        )
        if df.empty:
            st.info("No players meet the minimum-minutes threshold for this league/season.")
            return
    elif df.empty:
        st.info("No data saved yet for this league/season.")
        return

    sortable_cols = [c for c in df.columns if c != "Position"]
    default_sort_col = per90_cols[0] if per90_cols and per90_cols[0] in sortable_cols else (
        sortable_cols[0] if sortable_cols else None
    )
    sort_col_key = f"{key}_sort_col"
    sort_dir_key = f"{key}_sort_asc"
    if sort_col_key not in st.session_state or st.session_state[sort_col_key] not in sortable_cols:
        st.session_state[sort_col_key] = default_sort_col

    sort_col_widget, sort_dir_widget, _spacer = st.columns([2, 1, 3])
    with sort_col_widget:
        sort_col = st.selectbox("Sort by", sortable_cols, key=sort_col_key)
    with sort_dir_widget:
        ascending = st.checkbox(
            "Ascending", key=sort_dir_key,
            help="Off (default) shows highest first - on shows lowest first.",
        )

    df = df.sort_values(sort_col, ascending=ascending, na_position="last", kind="mergesort")

    rows_key = f"{key}_rows_shown"
    rows_shown = st.session_state.get(rows_key, _PLAYER_STATS_ROWS_PER_PAGE)
    display_df = df.head(rows_shown).reset_index(drop=True)
    if "Team" in display_df.columns:
        display_df["Team"] = display_df["Team"].map(_team_abbreviation)

    columns = list(display_df.columns)
    all_decimal = set(_SHOOTING_DECIMAL_COLS)
    if show_per90:
        all_decimal |= set(per90_cols)

    # Header
    header_cells = []
    for col in columns:
        align = "left" if col in ("Player", "Team", "Position") else "right"
        header_cells.append(
            f'<th style="padding:6px 14px; border:1px solid #ddd; background:#f0f2f6; '
            f'color:#333; text-align:{align}; white-space:nowrap;">{html.escape(col)}</th>'
        )

    # Body
    body_rows = []
    for _, r in display_df.iterrows():
        cells = []
        for col in columns:
            val = r[col]
            align = "left" if col in ("Player", "Team", "Position") else "right"
            extra = ""
            if pd.isna(val):
                cell_html = "-"
            elif col == "Conversion" and isinstance(val, (int, float)) and not isinstance(val, bool):
                cell_html = f"{val:.1f}%"
            elif col in all_decimal and isinstance(val, (int, float)) and not isinstance(val, bool):
                cell_html = f"{val:.2f}"
                if col == "G-NPxG":
                    if val > 0.005:
                        extra = "color:#1a7a1a;"
                    elif val < -0.005:
                        extra = "color:#b91c1c;"
            else:
                cell_html = html.escape(str(val))
            cells.append(
                f'<td style="padding:6px 14px; border:1px solid #ddd; text-align:{align}; '
                f'white-space:nowrap; {extra}">{cell_html}</td>'
            )
        body_rows.append(f"<tr>{''.join(cells)}</tr>")

    st.markdown(f"""
    <div style="overflow-x:auto;">
        <table style="border-collapse:collapse; font-size:0.95em;">
            <thead><tr>{"".join(header_cells)}</tr></thead>
            <tbody>{"".join(body_rows)}</tbody>
        </table>
    </div>
    """, unsafe_allow_html=True)
    st.caption(
        "Use the \"Sort by\" dropdown above to re-rank every player in the league by a different stat."
    )
    if rows_shown < len(df):
        if st.button(f"Show More ({rows_shown} of {len(df)})", key=f"{key}_show_more"):
            st.session_state[rows_key] = rows_shown + _PLAYER_STATS_ROWS_PER_PAGE
            st.rerun()


def _render_player_stats_tab(db):
    """
    League-wide "Player Stats" tab - every one of the Team Page's own 6
    season-cumulative tables (General Stats/Shooting/Possession/Passing/
    Defensive Actions/Defensive Action Locations), but covering every team in a
    chosen League+Season at once instead of just one club, so it works as
    a real league-leaders board. Built on top of history_db.fetch_league_
    season_*() (see those functions' own docstrings) - each one already
    loops over every team, drops their 'Team Total' rows, and tags every
    row with which club it's from.

    General Stats here deliberately shows ONLY the Playing Time (Age/
    Appearances/Starts/Minutes) and Totals columns, not the baked-in Per
    90 columns fetch_team_season_scoring_stats() also computes - per
    request, this table instead gets the exact same "Per 90" TOGGLE the
    other 4 tables already have, rather than showing both totals and per-
    90 numbers side by side permanently.

    Minutes for the Per 90 toggle's minimum-minutes-played filter (see
    _convert_to_per90_league()) always come from THIS SAME League Stats
    fetch (General Stats' own 'Minutes' column) - built once here into a
    (Team, Player) -> Minutes dict and reused across all 5 tables, exactly
    mirroring the Team Page's own "compute Minutes once, reuse everywhere"
    pattern (see _render_team_page()'s minutes_by_player dict).
    """
    available_leagues = hdb.fetch_available_competitions(db)
    available_seasons = hdb.fetch_available_seasons(db)
    if not available_leagues or not available_seasons:
        st.info("No matches saved yet - publish at least one match with 'Save to Database' first.")
        return

    # Plain st.selectbox (not _narrow_selectbox, which nests its OWN
    # st.columns([width, total-width]) internally - doing that a second
    # time inside col1/col2 below would hand it a 0-width remainder column,
    # which st.columns() rejects) - each dropdown is already narrowed just
    # by sitting in a half-width column, side by side rather than stacked.
    col1, col2, _spacer = st.columns([1, 1, 2])
    with col1:
        league = st.selectbox("League", available_leagues, key="player_stats_league")
    with col2:
        season = st.selectbox("Season", available_seasons, key="player_stats_season")

    general_stats = hdb.fetch_league_season_scoring_stats(db, season, competition=league)
    if general_stats.empty:
        st.info(f"No player stats saved yet for {league} in {season}.")
        return

    # Drop the baked-in '... (Per 90)' columns - see this function's own
    # docstring for why General Stats gets the shared toggle instead.
    general_base_cols = [c for c in general_stats.columns if not c.endswith(" (Per 90)")]
    general_stats = general_stats[general_base_cols]

    team_available_minutes = {
        team: matches * 90 for team, matches in hdb.fetch_team_match_counts(db, season, competition=league).items()
    }
    minutes_lookup = {
        (row.Team, row.Player): row.Minutes for row in general_stats.itertuples()
    }

    def _totals_or_per90(df, per90_cols, key):
        show_per90 = st.session_state.get(f"player_stats_per90_{key}", False)
        if not show_per90:
            return df
        return _convert_to_per90_league(df, minutes_lookup, team_available_minutes, per90_cols)

    st.markdown("<div style='height:0.5em;'></div>", unsafe_allow_html=True)
    _render_player_stats_table(
        "player_stats_general", "General Stats",
        _totals_or_per90(general_stats, _PLAYER_STATS_GENERAL_PER90_COLS, "player_stats_general"),
        _PLAYER_STATS_GENERAL_PER90_COLS,
    )

    st.markdown("<div style='height:1.6em;'></div>", unsafe_allow_html=True)
    shooting = hdb.fetch_league_season_shooting(db, season, competition=league)
    if not shooting.empty:
        # Drop the baked-in per-90 columns - the league page has its own
        # Per 90 toggle that converts the raw stat columns instead.
        shooting = shooting[[c for c in shooting.columns if c not in _SHOOTING_DROP_FOR_LEAGUE]]
    _render_player_stats_shooting_table(
        "player_stats_shooting", "Shooting",
        shooting, _PLAYER_STATS_SHOOTING_PER90_COLS,
        minutes_lookup, team_available_minutes,
    )

    st.markdown("<div style='height:1.6em;'></div>", unsafe_allow_html=True)
    possession = hdb.fetch_league_season_possession(db, season, competition=league)
    possession_stat_cols = [c for c in possession.columns if c not in ("Player", "Team", "Position")]
    _render_player_stats_table(
        "player_stats_possession", "Possession",
        _totals_or_per90(possession, possession_stat_cols, "player_stats_possession"),
        possession_stat_cols,
    )

    st.markdown("<div style='height:1.6em;'></div>", unsafe_allow_html=True)
    passing = hdb.fetch_league_season_passing(db, season, competition=league)
    passing_stat_cols = [c for c in passing.columns if c not in ("Player", "Team", "Position")]
    _render_player_stats_table(
        "player_stats_passing", "Passing",
        _totals_or_per90(passing, passing_stat_cols, "player_stats_passing"),
        passing_stat_cols,
    )

    st.markdown("<div style='height:1.6em;'></div>", unsafe_allow_html=True)
    defensive_actions = hdb.fetch_league_season_defensive_actions(db, season, competition=league)
    defensive_actions_stat_cols = [c for c in defensive_actions.columns if c not in ("Player", "Team", "Position")]
    _render_player_stats_table(
        "player_stats_defensive_actions", "Defensive Actions",
        _totals_or_per90(defensive_actions, defensive_actions_stat_cols, "player_stats_defensive_actions"),
        defensive_actions_stat_cols,
    )

    st.markdown("<div style='height:1.6em;'></div>", unsafe_allow_html=True)
    defensive_locations = hdb.fetch_league_season_defensive_locations(db, season, competition=league)
    defensive_locations_stat_cols = [c for c in defensive_locations.columns if c not in ("Player", "Team", "Position")]
    _render_player_stats_table(
        "player_stats_defensive_locations", "Defensive Action Locations",
        _totals_or_per90(defensive_locations, defensive_locations_stat_cols, "player_stats_defensive_locations"),
        defensive_locations_stat_cols,
    )


def _render_match_touchmap(db, match_id, home_team, away_team, match_date=None, competition=None):
    """Single-match touch map - same idea as _render_season_touchmap()
    above, scoped to one match_id instead of the whole database.

    Layout, per explicit request: Player and Pitch Zone share one row (see
    _player_and_zone_row()), with the Minute range slider underneath
    everything else, right before the map itself - so it (like the Zone
    filter) only narrows the already-selected player's own data rather
    than gating which players show up in the dropdown above it."""
    touches = hdb.fetch_touches(db, match_id=match_id)
    if touches.empty:
        st.info(
            "No touch data saved for this match - it was likely published before the touches table "
            "was added. Re-run 'Save to Database' for it in the combined report app to backfill it."
        )
        return
    players = sorted(touches["player"].dropna().unique())
    if not players:
        st.info("No players found in this match's touch data.")
        return
    player, zone = _player_and_zone_row(
        players, player_key="match_detail_touchmap_player", zone_key=f"match_detail_touchmap_zone_{match_id}"
    )

    max_minute = hdb.fetch_match_max_minute(db, match_id)
    minute_min, minute_max = _minute_range_slider(f"match_detail_touchmap_minutes_{match_id}", max_minute)

    player_touches = hdb.fetch_touches(db, match_id=match_id, player=player,
                                        minute_min=minute_min, minute_max=minute_max)
    player_touches = player_touches[_pitch_zone_mask(player_touches, zone, "x", "y")]
    if player_touches.empty:
        st.info(f"No touches found for {player}"
                + ("" if zone == "All zones" else " in this pitch zone")
                + ("" if minute_min is None else " in this minute range") + ".")
        return
    player_team = (player_touches["team"].iloc[0]
                    if "team" in player_touches.columns and not player_touches.empty else None)
    date_part, _ = _split_date_and_kickoff(match_date)

    fig = plot_touch_map(player_touches, player, player_team=player_team,
                          home_name=_display_team_name(home_team), away_name=_display_team_name(away_team),
                          match_date=date_part, competition=competition)
    png_buf = io.BytesIO()
    fig.savefig(png_buf, format="png", dpi=220, facecolor=fig.get_facecolor())
    png_buf.seek(0)
    st.image(png_buf, width=420)

    download_buf = io.BytesIO()
    fig.savefig(download_buf, format="png", dpi=300, facecolor=fig.get_facecolor())
    download_buf.seek(0)
    st.download_button(
        label="Download Touch Map (PNG)",
        data=download_buf,
        file_name=f"{player.replace(' ', '_')}_touchmap.png",
        mime="image/png",
        key="match_detail_touchmap_download",
    )
    plt.close(fig)


def _render_team_summary_table(df, home_col, metric_col, away_col,
                                header_font_size="1.3em", body_font_size="1.15em",
                                cell_padding="10px 44px", header_padding="14px 44px"):
    """
    Shared renderer for every Home/Metric/Away summary table in the app
    (the Team Totals tab's match summary, and each of the Advanced Stats
    tab's 5 smaller tables) - a plain HTML table (rather than st.dataframe)
    to get styling st.dataframe can't do: a blank header cell where the
    literal word 'Metric' would show, home/away column headers colored in
    the same red/blue as the page header above, no cell borders at all (so
    it reads as a clean graphic rather than a spreadsheet grid), centered
    on the page. font_size/padding are parameterized so the Advanced Stats
    tab can reuse the exact same look at a smaller scale (per that tab's
    request to look "the same... but smaller") rather than duplicating this
    markup with different numbers baked in.
    """
    rows_html = "".join(
        f"""<tr>
            <td style="padding:{cell_padding}; text-align:center; border:none; font-size:{body_font_size};">{r[home_col]}</td>
            <td style="padding:{cell_padding}; text-align:center; border:none; font-size:{body_font_size}; color:#666;">{r[metric_col]}</td>
            <td style="padding:{cell_padding}; text-align:center; border:none; font-size:{body_font_size};">{r[away_col]}</td>
        </tr>"""
        for _, r in df.iterrows()
    )
    # home_col/away_col are always the two team names in every table this
    # renders (Team Totals' match summary, each Advanced Stats table) -
    # linkified back to their Team Page (see _linkify_team_cell()) per
    # request that every team name shown on the match report link back.
    # color:inherit (baked into _linkify_team_cell()'s own <a> style) keeps
    # the existing red/blue coloring on this <th> exactly as before.
    st.markdown(f"""
    <div style="display:flex; justify-content:center;">
        <table style="border-collapse:collapse;">
            <thead>
                <tr>
                    <th style="padding:{header_padding}; border:none; font-size:{header_font_size}; color:{HOME_TEAM_COLOR};">{_linkify_team_cell(home_col)}</th>
                    <th style="padding:{header_padding}; border:none;"></th>
                    <th style="padding:{header_padding}; border:none; font-size:{header_font_size}; color:{AWAY_TEAM_COLOR};">{_linkify_team_cell(away_col)}</th>
                </tr>
            </thead>
            <tbody>
                {rows_html}
            </tbody>
        </table>
    </div>
    """, unsafe_allow_html=True)


def _split_date_and_kickoff(date_str):
    """
    matches.match_date is either a full 'YYYY-MM-DD HH:MM' kickoff string
    (UK local time, when FotMob's own kickoff time was available - see
    save_report_to_db()'s docstring) or just a plain 'YYYY-MM-DD' fallback
    date. Splits whichever shape it is into (date_part, time_part), with
    time_part None when there wasn't a real kickoff time to begin with -
    used by the match report header so the kickoff time only shows up in
    parentheses when it's actually known, rather than showing a blank
    '()' for an older/date-only match.
    """
    if not date_str:
        return None, None
    s = str(date_str).strip()
    if " " in s:
        date_part, time_part = s.split(" ", 1)
        return date_part, time_part
    return s, None


def _render_back_to_fixtures_row():
    """
    Shared '← Back to Fixtures' button + logo row for the match detail
    view - used on both the normal match load and the 'match not found'
    error path, so the two look identical rather than one having the logo
    and the other not. Logo sits in line with the button per request,
    pinned to the row's right edge (same flexbox-wrapper trick as the
    other 2 logo placements on this page) rather than just "somewhere in
    the right column". Returns whether the button was clicked, exactly
    like calling st.button() directly - callers act on that the same way.
    """
    button_col, logo_col = st.columns([8, 1])
    with logo_col:
        st.markdown(
            f'<div style="display:flex; justify-content:flex-end; align-items:center; '
            f'height:100%;">{logo_img_tag(75)}</div>',
            unsafe_allow_html=True,
        )
    with button_col:
        return st.button("← Back to Fixtures")


# Club crests either side of the match report's Competition/Date/Referee
# block - same square box for every crest so they read as the same size,
# and the same gap on both sides. A club without a crest gets an empty box
# of the same size, so the centre block stays exactly centred.
_CREST_BOX_PX = 72
_CREST_GAP_PX = 36


@functools.lru_cache(maxsize=64)
def _crest_data_uri(path, _mtime):
    with open(path, "rb") as f:
        return "data:image/png;base64," + base64.b64encode(f.read()).decode("ascii")


def _crest_box_html(team_name):
    path = pitch_viz._crest_path_for(team_name)
    img = ""
    if path and os.path.exists(path):
        uri = _crest_data_uri(path, os.path.getmtime(path))
        img = (f'<img src="{uri}" alt="" style="max-width:100%; max-height:100%; '
               f'object-fit:contain;">')
    return (f'<div style="width:{_CREST_BOX_PX}px; height:{_CREST_BOX_PX}px; flex:none; '
            f'display:flex; align-items:center; justify-content:center;">{img}</div>')


def _render_match_detail(db, match_id):
    """
    The 'full uploaded match report' a Fixtures row's link opens - every
    stat already stored for ONE match (team totals, player stats, shots,
    Pass Map/Passes Received, Touch Map), built entirely from what's already
    in the database. There's no original .xlsx workbook kept anywhere (see
    this module's own docstring) - this is a from-scratch render of the
    same underlying data, not a re-download of the file that was uploaded.

    include_hidden_seasons=True here (unlike the Fixtures tab's own plain
    fetch_fixtures(db) call): this is a direct "show me THIS match_id"
    lookup, not a season-scoped browsing view - the only place that can
    link to a hidden-season match at all is the Man Utd Team Page's own
    Match Log (see fetch_team_match_log()), so a match opened from there
    should actually open, not 404 as "Match not found" the moment it's
    clicked.
    """
    fixtures = hdb.fetch_fixtures(db, include_hidden_seasons=True)
    row = fixtures[fixtures["match_id"] == match_id]
    if row.empty:
        st.error("Match not found.")
        if _render_back_to_fixtures_row():
            st.query_params.clear()
            st.rerun()
        return
    row = row.iloc[0]

    if _render_back_to_fixtures_row():
        st.query_params.clear()
        st.rerun()

    # Custom centered header (rather than st.title()/st.metric() columns) -
    # home/away team names bold in the same red/blue used for the pass
    # maps (pitch_viz.HOME_TEAM_COLOR/AWAY_TEAM_COLOR), score in bold
    # black between them, each side's xG in parentheses directly below its
    # own team/goal count in a smaller, non-bold font, then a blank line
    # before Competition (Matchweek)/Date (kickoff time)/Referee - all
    # center-aligned, none of that bottom block bold.
    home_team_name, away_team_name = row["Home Team"], row["Away Team"]
    score_display = row["Score"] if row["Score"] else "-"
    home_xg = f"{row['Home xG']:.2f}" if pd.notna(row["Home xG"]) else "-"
    away_xg = f"{row['Away xG']:.2f}" if pd.notna(row["Away xG"]) else "-"

    date_part, kickoff_part = _split_date_and_kickoff(row["Date"])
    competition_line = row["Competition"] or "-"
    if row["Matchweek"]:
        competition_line += f" (Matchweek {row['Matchweek']})"
    date_line = date_part or "-"
    if kickoff_part:
        date_line += f" ({kickoff_part})"
    referee_line = (f"Referee: {row['Referee']}" if pd.notna(row["Referee"]) and row["Referee"]
                    else "Referee: -")

    # home_team_name/away_team_name linkified back to their Team Page (see
    # _linkify_team_cell()) per request that every team name on the match
    # report link back - color:inherit (baked into that helper's own <a>
    # style) keeps the existing red/blue coloring exactly as before.
    st.markdown(f"""
    <div style="text-align:center;">
        <table style="margin:0 auto; border-collapse:collapse;">
            <tr>
                <td style="padding:0 18px; text-align:center;">
                    <span style="font-size:2.1em; font-weight:bold; color:{HOME_TEAM_COLOR};">{_linkify_team_cell(home_team_name)}</span>
                </td>
                <td style="padding:0 18px; text-align:center;">
                    <span style="font-size:2.1em; font-weight:bold; color:black;">{score_display}</span>
                </td>
                <td style="padding:0 18px; text-align:center;">
                    <span style="font-size:2.1em; font-weight:bold; color:{AWAY_TEAM_COLOR};">{_linkify_team_cell(away_team_name)}</span>
                </td>
            </tr>
            <tr>
                <td style="text-align:center;">
                    <span style="font-size:1.05em; font-weight:normal; color:#555;">({home_xg})</span>
                </td>
                <td></td>
                <td style="text-align:center;">
                    <span style="font-size:1.05em; font-weight:normal; color:#555;">({away_xg})</span>
                </td>
            </tr>
        </table>
        <div style="height:0.9em;"></div>
        <div style="display:flex; justify-content:center; align-items:center; gap:{_CREST_GAP_PX}px;">
            {_crest_box_html(home_team_name)}
            <div style="font-weight:normal; white-space:nowrap;">
                <div>{competition_line}</div>
                <!-- The competition (Matchweek) line alone sets this block's
                     width, so both crests sit the same distance from IT;
                     the date/referee lines are centred on it and may
                     overflow either side without moving the crests. -->
                <div style="width:0; min-width:100%; display:flex; flex-direction:column; align-items:center;">
                    <div>{date_line}</div>
                    <div>{referee_line}</div>
                </div>
            </div>
            {_crest_box_html(away_team_name)}
        </div>
    </div>
    """, unsafe_allow_html=True)

    # Pass Pairs/Shot Pairs sit right after Passes Received and before Touch
    # Map - the same relative position as the main dashboard's own tab bar
    # (see _DASH_TABS), just one level down on a single match's report.
    (mt_totals, mt_players, mt_shots, mt_advanced, mt_shotmap, mt_passmap, mt_passrecv,
     mt_carrymap, mt_pass_pairs, mt_shot_pairs, mt_touchmap) = st.tabs(
        ["Team Totals", "Player Stats", "Shots", "Advanced Stats", "Shot Map", "Pass Map",
         "Passes Received", "Carries Map", "Pass Pairs", "Shot Pairs", "Touch Map"]
    )

    with mt_totals:
        match_summary = hdb.fetch_match_summary(db, match_id)
        if match_summary.empty:
            st.info("No team stats saved for this match.")
        else:
            home_col, metric_col, away_col = match_summary.columns
            _render_team_summary_table(match_summary, home_col, metric_col, away_col)

        # Full flattened stat breakdown (Possession/Passes/Tackles/Duels/
        # Physical performance/etc.) still available for anyone who wants
        # more than the summary table above - tucked away so it doesn't
        # compete with the compact Home/Metric/Away view for attention.
        with st.expander("All team stats"):
            team_stats = hdb.fetch_team_stats_for_match(db, match_id)
            if team_stats.empty:
                st.info("No team stats saved for this match.")
            else:
                st.dataframe(team_stats, use_container_width=False, hide_index=True,
                             height=_no_scroll_height(team_stats))

    with mt_players:
        home_team, away_team = row["Home Team"], row["Away Team"]

        # Each category is its own pair of home/away tables (rather than one
        # giant flattened table) - a dropdown picks which category shows,
        # matching the requested layout of one category at a time, home
        # team on top / away team below, each with a 'Team Total' row.
        _PLAYER_CATEGORY_FETCHERS = {
            "Scoring Stats": hdb.fetch_player_scoring_stats,
            "Possession": hdb.fetch_player_possession,
            "Passing": hdb.fetch_player_passing,
            "Defensive Actions": hdb.fetch_player_defensive_actions,
            "Defensive Action Locations": hdb.fetch_player_defensive_locations,
        }
        # Narrow column (see _narrow_selectbox()) rather than a plain full-
        # width st.selectbox() - same "a lot of dead space otherwise" fix
        # already applied to the League Overview tab's own Category
        # dropdown, for the exact same reason (every option here is a
        # short word/phrase, not something that needs the full page width).
        category = _narrow_selectbox(
            "Category", list(_PLAYER_CATEGORY_FETCHERS.keys()), key="player_stats_category"
        )
        tables = _PLAYER_CATEGORY_FETCHERS[category](db, match_id, home_team, away_team)

        # Markdown link syntax (rather than _linkify_team_cell()'s raw <a>
        # HTML) since st.caption renders through the normal markdown
        # pipeline, not unsafe_allow_html - this still produces a real,
        # clickable link back to the Team Page.
        #
        # 'Team Total' is split out and rendered as its own fixed, darker-
        # shaded footer row (see _split_team_total_row()/_render_pinned_
        # team_total_row(), the same pair already used for the Team Page's
        # Possession/Passing/Defensive Actions/Defensive Action Locations
        # tables) rather than left inside the sortable st.dataframe below -
        # native column-header sort has no concept of "pin this one row",
        # so leaving it in would let it get shuffled into the middle of the
        # table on a descending sort instead of staying put at the bottom.
        # decimal_cols is passed unconditionally for every category - it's
        # a no-op for categories that don't have any of these columns at
        # all, and correct for Scoring Stats (NPxG/PS-xG/xA) and Passing
        # (xG Buildup), which do.
        st.caption(f"[{_display_team_name(home_team)}]({_team_page_url(home_team)})")
        if tables["home"].empty:
            st.info(f"No {category.lower()} saved for {_display_team_name(home_team)} in this match.")
        else:
            home_sortable, home_total = _split_team_total_row(tables["home"])
            st.dataframe(home_sortable, use_container_width=False, hide_index=True,
                         height=_no_scroll_height(home_sortable))
            _render_pinned_team_total_row(home_sortable.columns, home_total,
                                           decimal_cols=("NPxG", "PS-xG", "xA", "xG Buildup",
                                                         "xT", "xT Carry", "xT Received"))

        st.caption(f"[{_display_team_name(away_team)}]({_team_page_url(away_team)})")
        if tables["away"].empty:
            st.info(f"No {category.lower()} saved for {_display_team_name(away_team)} in this match.")
        else:
            away_sortable, away_total = _split_team_total_row(tables["away"])
            st.dataframe(away_sortable, use_container_width=False, hide_index=True,
                         height=_no_scroll_height(away_sortable))
            _render_pinned_team_total_row(away_sortable.columns, away_total,
                                           decimal_cols=("NPxG", "PS-xG", "xA", "xG Buildup",
                                                         "xT", "xT Carry", "xT Received"))

        # Full flattened stat breakdown - every namespace, every player -
        # still available for anyone who wants more than the 5 category
        # tables above, same "tuck the old everything-view away" treatment
        # as the Team Totals tab above.
        with st.expander("All player stats"):
            player_stats = hdb.fetch_player_stats_for_match(db, match_id)
            if player_stats.empty:
                st.info("No player stats saved for this match.")
            else:
                st.dataframe(player_stats, use_container_width=False, hide_index=True,
                             height=_no_scroll_height(player_stats))

    with mt_shots:
        # Same output as the combined report's own "Shot Creating Actions"
        # tab (see fetch_shot_creating_actions()'s docstring) - one row per
        # shot, WhoScored's own shot list (Player/Distance/Body Part/SCA1/
        # SCA2) with FotMob's Minute/Added Time/xG/PSxG/Outcome/Situation
        # attached, split by team with a "Top 3 Shots by xG" caption under
        # each - rather than the DB's own raw shot-table shape.
        home_team, away_team = row["Home Team"], row["Away Team"]
        max_minute = hdb.fetch_match_max_minute(db, match_id)
        minute_min, minute_max = _minute_range_slider(f"mt_shots_minutes_{match_id}", max_minute)
        shots = hdb.fetch_shot_creating_actions(db, match_id, minute_min=minute_min, minute_max=minute_max)
        if shots.empty:
            if minute_min is None and minute_max is None:
                st.info("No shots saved for this match.")
            else:
                st.info("No shots recorded in this minute range.")
        else:
            for t in [home_team, away_team]:
                # Markdown heading + link (st.subheader itself can't hold a
                # clickable link) - '###' matches st.subheader's own H3
                # sizing, per request that every team name on the match
                # report link back to its Team Page.
                st.markdown(f"### [{_display_team_name(t)}]({_team_page_url(t)})")
                t_shots = shots[shots["Team"] == t].drop(columns=["Team"]).reset_index(drop=True)
                st.dataframe(t_shots, use_container_width=False, hide_index=True,
                             height=_no_scroll_height(t_shots))

    with mt_advanced:
        # 5 small Home/Metric/Away tables (Team Style, Shots, Expected
        # Goals, Duels, Physical - see history_db._ADVANCED_STATS_TABLES),
        # each in the same styling as the Team Totals tab's summary table
        # via the shared _render_team_summary_table() helper, just smaller.
        # Laid out up to 3 across per row (a second row picks up whatever's
        # left) rather than one long vertical list.
        advanced_tables = hdb.fetch_advanced_stats_tables(db, match_id)
        table_items = list(advanced_tables.items())
        for start in range(0, len(table_items), 3):
            row_chunk = table_items[start:start + 3]
            cols = st.columns(len(row_chunk))
            for col, (title, tdf) in zip(cols, row_chunk):
                with col:
                    st.markdown(
                        f"<div style='text-align:center; font-weight:bold; "
                        f"font-size:1.05em; margin-bottom:4px;'>{title}</div>",
                        unsafe_allow_html=True,
                    )
                    if tdf.empty:
                        st.info("No data saved for this match.")
                    else:
                        home_col, metric_col, away_col = tdf.columns
                        _render_team_summary_table(
                            tdf, home_col, metric_col, away_col,
                            header_font_size="1.0em", body_font_size="0.9em",
                            cell_padding="6px 14px", header_padding="8px 14px",
                        )

    with mt_shotmap:
        _home_shots = hdb.fetch_shots(db, match_id=match_id, team=home_team_name)
        _away_shots = hdb.fetch_shots(db, match_id=match_id, team=away_team_name)
        _total_shots = len(_home_shots) + len(_away_shots)
        if _total_shots == 0:
            st.info("No shot data saved for this match.")
        else:
            # Check how many have valid coordinates
            _has_coords_h = _home_shots[((_home_shots["x"].notna()) & (_home_shots["x"] != 0)) |
                                         ((_home_shots["y"].notna()) & (_home_shots["y"] != 0))] if not _home_shots.empty else _home_shots
            _has_coords_a = _away_shots[((_away_shots["x"].notna()) & (_away_shots["x"] != 0)) |
                                         ((_away_shots["y"].notna()) & (_away_shots["y"] != 0))] if not _away_shots.empty else _away_shots
            if len(_has_coords_h) == 0 and len(_has_coords_a) == 0:
                st.warning(f"{_total_shots} shots recorded but none have location data. "
                           "Re-scrape this match to populate shot coordinates.")
            else:
                _match_date = date_part or ""
                _match_comp = row["Competition"] or ""
                fig = plot_match_shot_map(
                    _home_shots, _away_shots,
                    home_team_name, away_team_name,
                    match_date=_match_date,
                    competition=_match_comp,
                )
                st.pyplot(fig, use_container_width=True)
                # Download button
                _buf = io.BytesIO()
                fig.savefig(_buf, format="png", dpi=180, bbox_inches="tight",
                            facecolor=fig.get_facecolor())
                _buf.seek(0)
                st.download_button(
                    "Download Shot Map",
                    data=_buf.getvalue(),
                    file_name=f"shot_map_{home_team_name}_vs_{away_team_name}.png",
                    mime="image/png",
                    key="match_detail_shotmap_download",
                )
                plt.close(fig)

    matches_for_this_match = hdb.fetch_matches(db)
    matches_for_this_match = matches_for_this_match[matches_for_this_match["match_id"] == match_id]

    with mt_passmap:
        _render_pass_map(db, matches_for_this_match, mode="passer", show_minute_slider=True)

    with mt_passrecv:
        _render_pass_map(db, matches_for_this_match, mode="receiver", show_minute_slider=True)

    with mt_carrymap:
        _render_carry_map(db, matches_for_this_match, show_minute_slider=True)

    with mt_pass_pairs:
        _render_match_pairs_tab(db, "pass", match_id, row["Home Team"], row["Away Team"])

    with mt_shot_pairs:
        _render_match_pairs_tab(db, "shot", match_id, row["Home Team"], row["Away Team"])

    with mt_touchmap:
        _render_match_touchmap(db, match_id, row["Home Team"], row["Away Team"], row["Date"],
                                competition=row["Competition"])


def _lazy_tabs(labels, key):
    """Tabs where only the SELECTED tab's code runs (others aren't loaded
    until clicked). Returns [(container, is_open), ...] in label order.

    Uses st.tabs(on_change="rerun") + each tab's .open on Streamlit
    versions that support lazy tabs; on older versions falls back to a
    horizontal row of options, which behaves the same way."""
    try:
        tabs = st.tabs(labels, key=key, on_change="rerun")
        if all(hasattr(t, "open") for t in tabs):
            return [(t, bool(t.open)) for t in tabs]
    except TypeError:
        pass
    chosen = st.radio(" ", labels, horizontal=True, key=f"{key}_fallback",
                      label_visibility="collapsed")
    return [(st.container(), label == chosen) for label in labels]


def _render_team_page(db, team, season=None):
    """
    The '?team=<name>' Team Page a League Table/Team Stats/Fixtures row's
    team-name link opens (see _linkify_team_cell()) - same "no multipage
    app, swap the whole page via a query param" pattern as
    _render_match_detail()'s '?match_id=<id>' (see this module's own
    docstring). There's no Team dropdown here - the link itself IS the team
    picker - just a small Season dropdown next to the title, for whenever
    more than one season's worth of data exists (today there's only one).

    A second small Competition dropdown (see history_db.
    fetch_team_competitions()) sits just above the General Stats table,
    but ONLY once this team has saved matches in more than one competition
    this season (e.g. Premier League + Champions League) - with just the
    one, every table below is scoped to it directly and there's no
    dropdown at all. Selecting a different competition there re-scopes
    General Stats, Possession, Passing, Defensive Actions, Defensive
    Action Locations, Playing Time, AND the Match Log all together, since
    every one of those fetch calls is passed that same selection.

    season is whatever _team_page_url() baked into the link (currently
    always None, since that link never sets a season) - falls back to this
    team's most recent season if not given/not a real season.

    Passes team into fetch_available_seasons() so a season in _HIDDEN_
    SEASONS (see that function's docstring) only ever shows up in the
    dropdown above when this IS the Man Utd Team Page - every other team's
    own page gets the same hidden-seasons-excluded list League Overview/
    the Player Stats tab already get.
    """
    seasons = hdb.fetch_available_seasons(db, team=team)
    if not seasons:
        st.info("No matches published yet.")
        return
    if season not in seasons:
        season = seasons[0]

    # Season dropdown rendered FIRST (even though it visually sits in the
    # right-hand column, to the title's right) so its current value is
    # known before the title text below is built - st.columns() controls
    # visual position, not code order, so this is safe.
    title_col, season_col = st.columns([6, 1])
    with season_col:
        season = st.selectbox(
            "Season", seasons, index=seasons.index(season),
            key="team_page_season", label_visibility="collapsed",
        )
        # Logo sits directly under the season dropdown, in this same
        # narrow right-hand column, per request.
        st.markdown(
            f'<div style="display:flex; justify-content:flex-end; margin-top:6px;">'
            f'{logo_img_tag(90)}</div>',
            unsafe_allow_html=True,
        )

    stats = hdb.fetch_team_page_stats(db, team, season=season)
    with title_col:
        title_season = stats["season"] if stats else season
        st.markdown(f'<div style="font-size:2em; font-weight:bold;">{title_season} {_display_team_name(team)}</div>',
                    unsafe_allow_html=True)

    if stats is None:
        st.info(f"No stats saved yet for {_display_team_name(team)} in {season}.")
        return

    record = f"{stats['w']}-{stats['d']}-{stats['l']}"
    home, away = stats["home"], stats["away"]
    home_record = f"{home['w']}-{home['d']}-{home['l']}"
    away_record = f"{away['w']}-{away['d']}-{away['l']}"
    rank_ordinal = hdb.ordinal(stats["league_rank"])

    st.markdown(f"""
    <div>
        <div style="margin-top:10px; font-size:1.05em;">
            <b>Record:</b> {record}, {stats['points']} points ({stats['ppg']:.2f} points per game),
            {rank_ordinal} in the {stats['competition']}
        </div>
        <div style="margin-top:4px; font-size:1.05em;">
            <b>Home Record:</b> {home_record}, {home['points']} points
            &nbsp;&nbsp;&nbsp;&nbsp;
            <b>Away Record:</b> {away_record}, {away['points']} points
        </div>
        <div style="margin-top:4px; font-size:1.05em;">
            <b>Goals:</b> {stats['goals_for']} ({stats['goals_for_pg']:.2f} per game)
            &nbsp;&nbsp;&nbsp;&nbsp;
            <b>Goals Against:</b> {stats['goals_against']} ({stats['goals_against_pg']:.2f} per game)
        </div>
    </div>
    """, unsafe_allow_html=True)

    st.markdown("<div style='height:1.4em;'></div>", unsafe_allow_html=True)

    possession_display = f"{stats['possession']:.1f}%" if stats["possession"] is not None else "-"
    xg_display = f"{stats['xg_pg']:.2f}" if stats["xg_pg"] is not None else "-"
    xga_display = f"{stats['xga_pg']:.2f}" if stats["xga_pg"] is not None else "-"
    shots_display = f"{stats['shots_pg']:.2f}" if stats["shots_pg"] is not None else "-"
    shots_a_display = f"{stats['shots_against_pg']:.2f}" if stats["shots_against_pg"] is not None else "-"
    headline_stats = [
        ("Avg Possession", possession_display, stats["possession_rank"]),
        ("Shots", shots_display, stats["shots_rank"]),
        ("xG", xg_display, stats["xg_rank"]),
        ("Shots Against", shots_a_display, stats["shots_against_rank"]),
        ("xGA", xga_display, stats["xga_rank"]),
    ]
    headline_cols = st.columns(len(headline_stats))
    for col, (label, value, rank) in zip(headline_cols, headline_stats):
        with col:
            rank_display = f"({hdb.ordinal(rank)})" if rank is not None else "-"
            st.markdown(f"""
            <div style="text-align:center;">
                <div style="font-size:1.3em; font-weight:bold;">{label}</div>
                <div style="font-size:1.7em; font-weight:bold; margin-top:6px;">{value}</div>
                <div style="font-size:0.85em; color:#666; margin-top:2px;">{rank_display}</div>
            </div>
            """, unsafe_allow_html=True)

    st.markdown("<div style='height:1.6em;'></div>", unsafe_allow_html=True)

    # Competition dropdown - scopes every table below (General Stats
    # through Playing Time) AND the Match Log to one matches.competition
    # value, so a team that starts playing e.g. Champions League matches
    # never has those silently mixed into its Premier League numbers (or
    # vice versa) - see history_db.fetch_team_competitions()'s own
    # docstring. Only rendered at all when this team has saved matches in
    # MORE than one competition this season; with just the one (the normal
    # case today), every table below is scoped to it directly, with
    # nothing to choose from in the first place. 'Premier League' is
    # preferred as the default selection whenever it's one of the options.
    #
    # Narrow st.columns([1, 3]) split (rather than a full-width selectbox)
    # so the dropdown doesn't dominate the page or leave awkward dead space
    # next to it - same sizing already used for the League Overview tab's
    # own League dropdown.
    #
    # Static session_state key (not scoped per team/season) matches this
    # page's existing Season dropdown convention just above - but unlike
    # Season (whose options list is the same for every team), a stale
    # value from a PREVIOUS team's competition list could not appear in
    # THIS team's list at all, which would crash st.selectbox outright, so
    # this clamps/reseeds the session_state value first rather than
    # relying on Streamlit's own index= handling.
    competitions = hdb.fetch_team_competitions(db, team, season)
    if len(competitions) > 1:
        default_competition = "Premier League" if "Premier League" in competitions else competitions[0]
        if st.session_state.get("team_page_competition") not in competitions:
            st.session_state["team_page_competition"] = default_competition
        comp_col, _comp_spacer = st.columns([1, 3])
        with comp_col:
            competition = st.selectbox(
                "Competition", competitions, key="team_page_competition",
                label_visibility="collapsed",
            )
        st.markdown("<div style='height:1.0em;'></div>", unsafe_allow_html=True)
    else:
        competition = competitions[0] if competitions else None

    # ── Top-level team page tabs: General Stats vs Shot Maps ──
    _team_tabs = _lazy_tabs(
        ["General Stats", "Shot Maps", "Pass Map", "Passes Received",
         "Passing Pairs", "Shot Pairs", "Carry Maps"], key="team_page_tabs")
    (_team_tab_general, _team_tab_shotmap, _team_tab_passmap, _team_tab_passrecv,
     _team_tab_passpairs, _team_tab_shotpairs, _team_tab_carrymap) = [c for c, _ in _team_tabs]
    _tab_open = {label: is_open for label, (_, is_open) in zip(
        ["General Stats", "Shot Maps", "Pass Map", "Passes Received",
         "Passing Pairs", "Shot Pairs", "Carry Maps"], _team_tabs)}

    # ==================================================================
    # GENERAL STATS TAB — all existing tables
    # ==================================================================
    with _team_tab_general:
        if _tab_open["General Stats"]:
            st.subheader("General Stats")
            scoring_stats = hdb.fetch_team_season_scoring_stats(db, team, season, competition=competition)
            if scoring_stats.empty:
                st.info(f"No scoring stats saved yet for {_display_team_name(team)} in {season}.")
            else:
                _render_general_stats_table(scoring_stats, team_for_player_links=team)

            st.markdown("<div style='height:1.6em;'></div>", unsafe_allow_html=True)

            # Match log — tabbed view: Results (the original fixture table) plus
            # per-match breakdowns for Shots, Passing, Touches, and Team Style.
            # Each category-specific tab has its own For/Against toggle.
            st.subheader("Match Log")
            _ml_tab_names = ["Results", "Shots", "Passing", "Touches", "Team Style"]
            _ml_tabs = st.tabs(_ml_tab_names)

            with _ml_tabs[0]:
                match_log = hdb.fetch_team_match_log(db, team, season, competition=competition)
                if match_log.empty:
                    st.info(f"No matches saved yet for {_display_team_name(team)} in {season}.")
                else:
                    _render_fixtures_like_table(match_log)

            # --- Shots match log ---
            with _ml_tabs[1]:
                _ml_shots_against = st.toggle("Against", key="ml_shots_against",
                                              help="Show opponent shot stats for each match")
                _ml_shots = hdb.fetch_team_match_log_shots(
                    db, team, season, competition=competition, against=_ml_shots_against)
                if _ml_shots.empty:
                    st.info("No shot data available.")
                else:
                    _ml_shots["Opponent"] = _ml_shots["Opponent"].map(_display_team_name)
                    _render_sticky_col_table(_ml_shots)

            # --- Passing match log ---
            with _ml_tabs[2]:
                _ml_pass_against = st.toggle("Against", key="ml_passing_against",
                                             help="Show opponent passing stats for each match")
                _ml_passing = hdb.fetch_team_match_log_passing(
                    db, team, season, competition=competition, against=_ml_pass_against)
                if _ml_passing.empty:
                    st.info("No passing data available.")
                else:
                    _ml_passing["Opponent"] = _ml_passing["Opponent"].map(_display_team_name)
                    _render_sticky_col_table(_ml_passing)

            # --- Touches match log ---
            with _ml_tabs[3]:
                _ml_touch_against = st.toggle("Against", key="ml_touches_against",
                                              help="Show opponent touch stats for each match")
                _ml_touches = hdb.fetch_team_match_log_touches(
                    db, team, season, competition=competition, against=_ml_touch_against)
                if _ml_touches.empty:
                    st.info("No touch data available.")
                else:
                    _ml_touches["Opponent"] = _ml_touches["Opponent"].map(_display_team_name)
                    _render_sticky_col_table(_ml_touches)

            # --- Team Style match log ---
            with _ml_tabs[4]:
                _ml_style_against = st.toggle("Against", key="ml_style_against",
                                              help="Show opponent Team Style stats for each match")
                _ml_style = hdb.fetch_team_match_log_team_style(
                    db, team, season, competition=competition, against=_ml_style_against)
                if _ml_style.empty:
                    st.info("No Team Style data available.")
                else:
                    _ml_style["Opponent"] = _ml_style["Opponent"].map(_display_team_name)
                    _render_sticky_col_table(_ml_style)

            # Shooting table - season-cumulative per-player shooting stats drawn
            # from fm_scoring (Shots, Goals, NPxG, PS-xG) and the shots table
            # (body part counts). Placed between Match Log and Possession as
            # requested. Custom HTML table (not st.dataframe) because the G-NPxG
            # column needs per-cell text color (dark green > 0, dark red < 0).
            st.markdown("<div style='height:1.6em;'></div>", unsafe_allow_html=True)
            st.subheader("Shooting")
            shooting_stats = hdb.fetch_team_season_shooting(db, team, season, competition=competition)
            if shooting_stats.empty:
                st.info(f"No shooting stats saved yet for {_display_team_name(team)} in {season}.")
            else:
                _render_shooting_table(shooting_stats, team_for_player_links=team)

            # The remaining match-report Player Stats categories (see the match
            # detail view's own mt_players tab), season-cumulative the same way
            # General Stats above is - one table per category (not a home/away
            # split, since this whole page is already scoped to one team), each
            # simply summed across every match this team's played this season via
            # history_db._fetch_team_season_category_table(). Plain st.dataframe
            # (no merged/grouped header) since none of these were asked to grow
            # extra column groups the way General Stats was.
            #
            # Each table gets its OWN independent Per 90 toggle (rather than one
            # shared toggle for all 4) - a separate widget key per category means
            # Streamlit tracks each one's on/off state completely separately, so
            # switching e.g. Passing to Per 90 has no effect on Possession's own
            # toggle. All 4 share the same 'Minutes' column General Stats already
            # computed above (Player -> Minutes, including its own 'Team Total'
            # entry) rather than re-deriving minutes per table - see
            # _convert_to_per90()'s own docstring.
            minutes_by_player = (
                dict(zip(scoring_stats["Player"], scoring_stats["Minutes"])) if not scoring_stats.empty else {}
            )

            _SEASON_CATEGORY_FETCHERS = [
                ("Possession", hdb.fetch_team_season_possession),
                ("Passing", hdb.fetch_team_season_passing),
                ("Defensive Actions", hdb.fetch_team_season_defensive_actions),
                ("Defensive Action Locations", hdb.fetch_team_season_defensive_locations),
            ]
            for title, fetcher in _SEASON_CATEGORY_FETCHERS:
                st.markdown("<div style='height:1.6em;'></div>", unsafe_allow_html=True)
                header_col, toggle_col = st.columns([5, 1])
                with header_col:
                    st.subheader(title)
                with toggle_col:
                    show_per90 = st.toggle(
                        "Per 90",
                        key=f"team_page_per90_{title}",
                        help=f"Converts the {title} table into (stat / Minutes) × 90 rates "
                             "instead of season totals.",
                    )
                category_df = fetcher(db, team, season, competition=competition)
                if category_df.empty:
                    st.info(f"No {title.lower()} stats saved yet for {_display_team_name(team)} in {season}.")
                else:
                    if show_per90:
                        category_df = _convert_to_per90(category_df, minutes_by_player)
                    # 'Team Total' is split out and rendered as its own fixed,
                    # darker-shaded footer row (see _render_pinned_team_total_row())
                    # rather than left inside this st.dataframe - native grid sort
                    # has no concept of "pin this one row", so leaving Team Total
                    # in would let it get shuffled into the middle of the table on
                    # a descending sort instead of staying put at the bottom.
                    sortable_df, total_row = _split_team_total_row(category_df)
                    st.dataframe(sortable_df, use_container_width=False, hide_index=True,
                                 height=_no_scroll_height(sortable_df))
                    # decimal_cols passed unconditionally for all 4 categories - a
                    # no-op for the 3 that don't have an xG Buildup column at all,
                    # and correct for Passing, which now does (see history_db.
                    # _PASSING_COLUMNS / _DECIMAL_STAT_COLUMNS).
                    _render_pinned_team_total_row(sortable_df.columns, total_row,
                                                   decimal_cols=("xG Buildup", "xT", "xT Carry", "xT Received"))

            # Playing Time - the season-cumulative FM Plus/Minus table (Goals/Shots/
            # xG For and Against, totaled for exactly the minutes each player was on
            # the pitch, plus derived Goal Difference/xG Difference columns and
            # their Per-90 versions) - see history_db.fetch_team_season_plus_minus().
            # Placed last (after Defensive Action Locations) per request, rather
            # than alongside General Stats near the top.
            st.markdown("<div style='height:1.6em;'></div>", unsafe_allow_html=True)
            st.subheader("Playing Time")
            plus_minus_stats = hdb.fetch_team_season_plus_minus(db, team, season, competition=competition)
            if plus_minus_stats.empty:
                st.info(f"No plus/minus stats saved yet for {_display_team_name(team)} in {season}.")
            else:
                _render_playing_time_table(plus_minus_stats)

    with _team_tab_shotmap:
        if _tab_open["Shot Maps"]:

            # Build ordered list of team's matches this season
            _tm_match_ctx = hdb._team_match_context(db, team, season, competition)
            if _tm_match_ctx:
                _tm_n = len(_tm_match_ctx)

                # Match range slider
                if _tm_n > 1:
                    _tm_range = st.slider(
                        "Match Range", 1, _tm_n, (1, _tm_n),
                        key="team_page_shotmap_range",
                    )
                    _tm_start, _tm_end = _tm_range[0] - 1, _tm_range[1]
                else:
                    _tm_start, _tm_end = 0, 1

                _tm_selected_ids = {r["match_id"] for r in _tm_match_ctx[_tm_start:_tm_end]}

                # Situation filter
                _tm_sit_col, _tm_toggle_col, _tm_spacer = st.columns([2, 1, 4])
                with _tm_sit_col:
                    _tm_situation = st.selectbox(
                        "Filter", ["All Shots", "Open Play", "Set Piece"],
                        key="team_page_shotmap_situation",
                    )
                with _tm_toggle_col:
                    _tm_against = st.toggle("Against", key="team_page_shotmap_against",
                                             help="Show opponent shots against this team")

                # Fetch shots
                team_shots = hdb.fetch_shots(db, team=team)
                team_shots = team_shots[team_shots["match_id"].astype(str).isin(_tm_selected_ids)]
                team_shots = team_shots[
                    (team_shots["outcome"] != "Own Goal") &
                    (team_shots["situation"] != "Penalty")
                ]

                if _tm_against:
                    # For "against": get all shots in these matches NOT by this team
                    all_match_shots = hdb.fetch_shots(db)
                    all_match_shots = all_match_shots[
                        all_match_shots["match_id"].astype(str).isin(_tm_selected_ids)
                    ]
                    team_shots = all_match_shots[
                        (all_match_shots["team"] != team) &
                        (all_match_shots["outcome"] != "Own Goal") &
                        (all_match_shots["situation"] != "Penalty")
                    ]

                if _tm_situation == "Open Play":
                    team_shots = team_shots[~team_shots["situation"].isin(
                        {"SetPiece", "FromCorner", "FreeKick", "ThrowInSetPiece"})]
                elif _tm_situation == "Set Piece":
                    team_shots = team_shots[team_shots["situation"].isin(
                        {"SetPiece", "FromCorner", "FreeKick", "ThrowInSetPiece"})]

                if team_shots.empty:
                    st.info("No shots found for the selected filters.")
                else:
                    n_shots = len(team_shots)
                    n_goals = int((team_shots["outcome"] == "Goal").sum())
                    total_xg = team_shots["xg"].sum()
                    on_target = int(team_shots["on_target"].fillna(0).astype(int).sum())

                    _tm_stat_items = [
                        (f"{n_shots} Shots", TITLE_COLOR),
                        (f"{on_target} On Target", TITLE_COLOR),
                        (f"{n_goals} Goals", "#2e7d32"),
                        (f"{total_xg:.2f} xG", TITLE_COLOR),
                        (f"{(total_xg / n_shots if n_shots else 0):.2f} xG per Shot", TITLE_COLOR),
                    ]

                    _tm_title = _display_team_name(team)
                    if _tm_against:
                        # Manchester United / Shots Against /
                        # 2026-27 Premier League (Matches 1-17) / (Premier League)
                        _tm_suffix = "Shots Against"
                        _tm_subtitle = " ".join(x for x in (str(season), competition) if x)
                        _tm_subtitle += (f" (Match {_tm_end})" if _tm_end - _tm_start == 1
                                         else f" (Matches {_tm_start + 1}-{_tm_end})")
                    else:
                        _tm_suffix = "Shot Map"
                        _tm_subtitle = season
                        if _tm_n > 1 and (_tm_start > 0 or _tm_end < _tm_n):
                            _tm_subtitle += f" (matches {_tm_start + 1}-{_tm_end})"

                    fig = plot_shot_map(
                        team_shots, _tm_title, subtitle=_tm_subtitle,
                        stat_items=_tm_stat_items, team_name=team,
                        competition=competition, show_team_in_title=False,
                        title_suffix=_tm_suffix,
                    )
                    png_buf = io.BytesIO()
                    fig.savefig(png_buf, format="png", dpi=220, facecolor=fig.get_facecolor())
                    png_buf.seek(0)
                    st.image(png_buf, width=520)

                    dl_buf = io.BytesIO()
                    fig.savefig(dl_buf, format="png", dpi=300, facecolor=fig.get_facecolor())
                    dl_buf.seek(0)
                    st.download_button(
                        label="Download Shot Map (PNG)",
                        data=dl_buf,
                        file_name=f"{team.replace(' ', '_')}_shot_map.png",
                        mime="image/png",
                        key="team_page_shotmap_download",
                    )
                    plt.close(fig)
            else:
                st.info("No matches found for this team/season.")

    # ==================================================================
    # SEASON MAP TABS - same views that used to be top-level tabs, now
    # fixed to this page's team, season and competition (no League/Season/
    # Team dropdowns). Like every Team Page tab (see _lazy_tabs()), each
    # only loads when it's the selected tab.
    # ==================================================================
    _fixed_scope = {"league": competition, "season": season, "team": team}
    for _tab_label, _tab, _render in (
        ("Pass Map", _team_tab_passmap, lambda: _render_season_pass_map(db, mode="passer", fixed=_fixed_scope)),
        ("Passes Received", _team_tab_passrecv, lambda: _render_season_pass_map(db, mode="receiver", fixed=_fixed_scope)),
        ("Passing Pairs", _team_tab_passpairs, lambda: _render_pairs_tab(db, mode="pass", fixed=_fixed_scope)),
        ("Shot Pairs", _team_tab_shotpairs, lambda: _render_pairs_tab(db, mode="shot", fixed=_fixed_scope)),
        ("Carry Maps", _team_tab_carrymap, lambda: _render_season_carry_map(db, fixed=_fixed_scope)),
    ):
        with _tab:
            if not _tab_open.get(_tab_label):
                continue  # not the selected tab - don't load it
            if not competition:
                st.info("No matches found for this team/season.")
            else:
                _render()


# The main dashboard's own top-level tabs - see _render_dash_tab_bar() just
# below for why these are drawn as a custom link-based tab bar instead of a
# plain st.tabs() call.
_DASH_TAB_PARAM = "dash_tab"
_DASH_TABS = [
    ("league_overview", "League Overview"),
    ("fixtures", "Fixtures"),
    ("player_stats", "Player Stats"),
    ("team", "Team Trends"),
    ("player", "Player Trends"),
    ("shots", "Shots"),
    ("season_touchmap", "Season Touch Map"),
]
_DASH_TAB_SLUGS = {slug for slug, _ in _DASH_TABS}


def _active_dash_tab():
    """Current top-level tab slug from '?dash_tab=...', falling back to the
    first tab (matching st.tabs()' own old default) for a fresh page load
    or an unrecognized/stale value."""
    slug = st.query_params.get(_DASH_TAB_PARAM, _DASH_TABS[0][0])
    return slug if slug in _DASH_TAB_SLUGS else _DASH_TABS[0][0]


def _render_dash_tab_bar(active_slug):
    """
    Draws the main dashboard's top-level nav as real '<a href="?dash_tab=
    ...">' links styled to look like st.tabs() (a bold, red-underlined
    active tab, plain grey text for the rest), instead of calling st.tabs()
    itself. Deliberate trade-off: st.tabs()' own selected-tab state lives
    only in the browser's frontend state, NOT the URL, so any REAL browser
    navigation - e.g. clicking one of the League Table's own sort links
    below (see _render_data_table_html()) - reloads the page back to the
    FIRST tab regardless of which one was
    actually showing. That was exactly the "reverts to League Overview"
    bug reported for an earlier version of this dashboard's sortable
    tables. Making the active tab part of the URL instead fixes that at
    the root: _build_query_href()'s 'copy every other param, override
    just this one' pattern means a sort-link click here preserves
    '?dash_tab=...' too, so the page reloads back onto the SAME tab, not
    the first one - the same trick that already made General Stats'
    clickable headers safe on the (already query-param-addressed) Team
    Page.
    """
    cells = []
    for slug, label in _DASH_TABS:
        is_active = slug == active_slug
        href = _build_query_href(**{_DASH_TAB_PARAM: slug})
        style = (
            f'padding:8px 16px; text-decoration:none; white-space:nowrap; font-size:1rem; '
            f'border-bottom:3px solid {"#FF4B4B" if is_active else "transparent"}; '
            f'color:{"#000" if is_active else "#555"}; '
            f'font-weight:{600 if is_active else 400};'
        )
        cells.append(f'<a href="{href}" target="_self" style="{style}">{html.escape(label)}</a>')
    st.markdown(
        f'<div style="display:flex; gap:4px; border-bottom:1px solid #ddd; '
        f'margin-bottom:1.2em; overflow-x:auto;">{"".join(cells)}</div>',
        unsafe_allow_html=True,
    )


# ── Player Page ──────────────────────────────────────────────────────
#
# '?player=<name>&team=<team>' - an individual player's match-by-match
# stat logs, season maps, and pair tables.  Linked from the Team Page's
# General Stats table (see _render_general_stats_table()'s
# team_for_player_links parameter).


def _render_player_match_log_table(df, decimal_cols=()):
    """
    Renders a player match-log DataFrame (Date + Opponent + stat columns)
    as a plain HTML table - no grouped headers needed, just a simple flat
    table with frozen first two columns (Date/Opponent).
    """
    if df.empty:
        return
    all_decimal = set(decimal_cols) | {c for c in df.columns if c.endswith(" (Per 90)")}

    header_cells = []
    for col in df.columns:
        label = html.escape(str(col))
        align = "left" if col in ("Date", "Opponent") else "right"
        style = (f'padding:6px 10px; border:1px solid #888; background:#f0f2f6; color:#333; '
                 f'text-align:{align}; white-space:nowrap; position:sticky; top:0; z-index:2;')
        header_cells.append(f'<th style="{style}">{label}</th>')

    body_rows = []
    for _, r in df.iterrows():
        cells = []
        for i, col in enumerate(df.columns):
            val = r[col]
            align = "left" if col in ("Date", "Opponent") else "right"
            if pd.isna(val):
                cell_html = "-"
            elif col in all_decimal and isinstance(val, (int, float)) and not isinstance(val, bool):
                cell_html = f"{val:.2f}"
            else:
                cell_html = html.escape(str(val))
            style = f'padding:6px 10px; border:1px solid #ddd; text-align:{align}; white-space:nowrap;'
            if i < 2:
                style += ' position:sticky; z-index:1; background:#fff; color:#333;'
                style += f' left:{"0" if i == 0 else "90"}px;'
            cells.append(f'<td style="{style}">{cell_html}</td>')
        body_rows.append(f"<tr>{''.join(cells)}</tr>")

    st.markdown(f"""
    <div style="overflow:auto; max-height:520px;">
        <table style="border-collapse:collapse; font-size:0.95em;">
            <thead><tr>{"".join(header_cells)}</tr></thead>
            <tbody>{"".join(body_rows)}</tbody>
        </table>
    </div>
    """, unsafe_allow_html=True)


def _render_player_page(db, player, team):
    """
    The '?player=<name>&team=<team>' Player Page - an individual player's
    match-by-match stats, season maps, and pair tables.  Linked from the
    Team Page's General Stats table (see _render_general_stats_table()'s
    team_for_player_links parameter).

    The `team` from the URL is the team that was clicked to reach this
    page, but a player may have played for DIFFERENT teams in different
    seasons (e.g. a January transfer).  We use fetch_player_team_seasons()
    to discover every (team, season) this player appears in, show ALL
    those seasons in the dropdown, and resolve the correct team for
    whichever season is selected - so switching to 2026-27 for a player
    who transferred from Brighton to Man Utd automatically shows Man Utd.
    """
    # ── Discover all team/season combos for this player ──
    team_seasons = hdb.fetch_player_team_seasons(db, player)
    if not team_seasons:
        st.info("No matches published yet for this player.")
        return

    # Build season list from ALL teams, not just the URL team
    all_seasons = sorted({ts["season"] for ts in team_seasons}, reverse=True)

    # Build a lookup: season -> list of teams the player played for
    season_to_teams = {}
    for ts in team_seasons:
        season_to_teams.setdefault(ts["season"], []).append(ts["team"])

    # Default season: prefer the most recent season, but if the URL team
    # has data, start with its most recent season
    url_team_seasons = [ts["season"] for ts in team_seasons if ts["team"] == team]
    default_season_idx = 0
    if url_team_seasons:
        best = max(url_team_seasons)
        if best in all_seasons:
            default_season_idx = all_seasons.index(best)

    title_col, filter_col = st.columns([5, 2])
    with filter_col:
        season = st.selectbox(
            "Season", all_seasons, index=default_season_idx,
            key="player_page_season", label_visibility="collapsed",
        )
        st.markdown(
            f'<div style="display:flex; justify-content:flex-end; margin-top:6px;">'
            f'{logo_img_tag(90)}</div>',
            unsafe_allow_html=True,
        )

    # Resolve the correct team for the selected season
    teams_this_season = season_to_teams.get(season, [])
    if team in teams_this_season:
        # URL team played in this season - keep it
        active_team = team
    elif teams_this_season:
        # Player was at a different team this season - switch
        active_team = teams_this_season[0]
    else:
        # Shouldn't happen, but fall back to URL team
        active_team = team

    with title_col:
        st.markdown(
            f'<div style="font-size:2em; font-weight:bold;">{html.escape(player)}</div>'
            f'<div style="font-size:1.1em; color:#555;">'
            f'{_display_team_name(active_team)} &middot; {season}</div>',
            unsafe_allow_html=True,
        )

    # Competition filter - use active_team, not URL team
    competitions = hdb.fetch_team_competitions(db, active_team, season)
    comp_options = competitions + (["Both"] if len(competitions) > 1 else [])
    comp_col, _spacer = st.columns([1, 4])
    with comp_col:
        competition = st.selectbox(
            "Competition", comp_options,
            index=comp_options.index("Premier League") if "Premier League" in comp_options else 0,
            key="player_page_competition", label_visibility="collapsed",
        )
    # "Both" means no filter
    comp_filter = None if competition == "Both" else competition

    # Back link to team page - link to the active team, not necessarily the URL team
    team_url = _team_page_url(active_team)
    st.markdown(
        f'<a href="{team_url}" target="_self" style="font-size:0.9em;">← Back to {_display_team_name(active_team)}</a>',
        unsafe_allow_html=True,
    )
    st.markdown("<div style='height:1.0em;'></div>", unsafe_allow_html=True)

    # From here on, use active_team instead of the URL team
    team = active_team

    # Shared data needed by both Pass Maps and Passing Pairs tabs
    player_matches = hdb.fetch_player_matches(db, player, team, season, competition=comp_filter)

    # ── Top-level tabs ──
    top_tabs = st.tabs(["Player Stats", "Match Log", "Shot Map", "Pass Maps", "Passing Pairs"])

    # ================================================================
    # TAB 1 — Player Stats (cumulative season totals across all seasons)
    # ================================================================
    with top_tabs[0]:
        _pp_per90_col, _pp_spacer = st.columns([1, 5])
        with _pp_per90_col:
            pp_show_per90 = st.toggle("Per 90", key="player_page_stats_per90",
                                       help="Show per-90-minute rates instead of season totals.")

        # Gather one row per season for each category.  For each season the
        # player appears in, fetch the team-level season table and extract
        # the player's own row.
        _PP_CATEGORIES = [
            ("General Stats", hdb.fetch_team_season_scoring_stats,
             ("NPxG", "PS-xG", "xA")),
            ("Possession", hdb.fetch_team_season_possession, ("xT Carry", "xT Received")),
            ("Passing", hdb.fetch_team_season_passing, ("xT", "xG Buildup")),
            ("Defensive Actions", hdb.fetch_team_season_defensive_actions, ()),
            ("Defensive Action Locations", hdb.fetch_team_season_defensive_locations, ()),
            ("Plus Minus", hdb.fetch_team_season_plus_minus,
             ("xG For", "xG Against", "xG Diff", "xG For (Per 90)", "xG Against (Per 90)",
              "xG Diff (Per 90)", "Goal Diff (Per 90)")),
        ]

        # Pre-fetch General Stats for each team/season — cache the full
        # DataFrame so the General Stats category loop below doesn't re-query,
        # and extract minutes for per-90 on categories that lack their own
        # Minutes column (Possession/Passing/Defensive).
        _pp_general_cache = {}  # (season, team) -> DataFrame
        _pp_minutes = {}  # (season, team) -> minutes
        for ts in team_seasons:
            key = (ts["season"], ts["team"])
            ss = hdb.fetch_team_season_scoring_stats(db, ts["team"], ts["season"], competition=None)
            _pp_general_cache[key] = ss
            if not ss.empty:
                pr = ss[ss["Player"] == player]
                if not pr.empty and "Minutes" in pr.columns:
                    _pp_minutes[key] = pr.iloc[0]["Minutes"]

        for cat_title, cat_fetcher, decimal_cols in _PP_CATEGORIES:
            rows = []
            for ts in team_seasons:
                ts_season, ts_team = ts["season"], ts["team"]
                # Use cached General Stats instead of re-fetching
                if cat_fetcher is hdb.fetch_team_season_scoring_stats:
                    cat_df = _pp_general_cache.get((ts_season, ts_team), pd.DataFrame())
                else:
                    cat_df = cat_fetcher(db, ts_team, ts_season, competition=None)
                if cat_df.empty:
                    continue
                player_row = cat_df[cat_df["Player"] == player]
                if player_row.empty:
                    continue
                row_dict = player_row.iloc[0].to_dict()
                row_dict["Season"] = ts_season
                row_dict["Team"] = _team_abbreviation(ts_team)
                # Inject Minutes if not already present (Possession/Passing/
                # Defensive tables don't carry it themselves)
                if "Minutes" not in row_dict:
                    row_dict["Minutes"] = _pp_minutes.get((ts_season, ts_team))
                rows.append(row_dict)

            if not rows:
                st.markdown(f"**{cat_title}**")
                st.info(f"No {cat_title.lower()} data found for {player}.")
                continue

            cat_result = pd.DataFrame(rows)
            # Re-order columns: Season, Team (+ Position if present) first,
            # then the rest (drop Player)
            front = ["Season", "Team"]
            if "Position" in cat_result.columns:
                front.append("Position")
            rest = [c for c in cat_result.columns if c not in front and c != "Player"]
            cat_result = cat_result[front + rest]

            # Sort by season descending
            cat_result = cat_result.sort_values("Season", ascending=False).reset_index(drop=True)

            # Per 90 conversion
            if pp_show_per90 and "Minutes" in cat_result.columns:
                passthrough = {"Season", "Team", "Position", "Player", "Age",
                               "Appearances", "Starts", "Minutes"}
                # Also skip columns that are already per-90 rates
                passthrough.update(c for c in cat_result.columns if "(Per 90)" in c)
                stat_cols = [c for c in cat_result.columns if c not in passthrough]
                for c in stat_cols:
                    cat_result[c] = cat_result.apply(
                        lambda r, _c=c: round(r[_c] / r["Minutes"] * 90, 2)
                        if pd.notna(r.get("Minutes")) and r.get("Minutes", 0) > 0
                           and pd.notna(r[_c]) and isinstance(r[_c], (int, float))
                        else r[_c],
                        axis=1,
                    )

            st.markdown(f"**{cat_title}**")

            # Hide the injected Minutes column (used only for per-90 calc)
            # unless this category natively carries it (General Stats, Plus Minus).
            _native_minutes_cats = {"General Stats", "Plus Minus"}
            if cat_title not in _native_minutes_cats and "Minutes" in cat_result.columns:
                cat_result = cat_result.drop(columns=["Minutes"])

            # Replace string "-" values (from _per90 helpers) with NaN so
            # .style.format won't choke on non-numeric cells.
            cat_result = cat_result.replace("-", pd.NA)

            # Format decimal columns for display
            all_decimal = set(decimal_cols) | {c for c in cat_result.columns if "(Per 90)" in c}
            if pp_show_per90:
                # When per-90 is on, all stat columns become decimal
                all_decimal.update(c for c in cat_result.columns
                                   if c not in {"Season", "Team", "Position", "Player",
                                                "Age", "Appearances", "Starts", "Minutes"})
            format_dict = {c: "{:.2f}" for c in all_decimal if c in cat_result.columns}
            st.dataframe(cat_result.style.format(format_dict, na_rep="-"),
                         use_container_width=False, hide_index=True,
                         height=_no_scroll_height(cat_result))
            st.markdown("<div style='height:1.2em;'></div>", unsafe_allow_html=True)

    # ================================================================
    # TAB 2 — Match Log (existing content, unchanged)
    # ================================================================
    with top_tabs[1]:
        ml_tabs = st.tabs(["Scoring", "Possession", "Passing", "Defensive Actions",
                            "Defensive Action Locations"])

        with ml_tabs[0]:
            scoring_log = hdb.fetch_player_match_log_scoring(db, player, team, season, competition=comp_filter)
            if scoring_log.empty:
                st.info("No scoring stats found for this player/season.")
            else:
                _render_player_match_log_table(scoring_log, decimal_cols=("NPxG", "PS-xG", "xA"))

        with ml_tabs[1]:
            poss_log = hdb.fetch_player_match_log_possession(db, player, team, season, competition=comp_filter)
            if poss_log.empty:
                st.info("No possession stats found for this player/season.")
            else:
                _render_player_match_log_table(poss_log, decimal_cols=("xT Carry", "xT Received"))

        with ml_tabs[2]:
            pass_log = hdb.fetch_player_match_log_passing(db, player, team, season, competition=comp_filter)
            if pass_log.empty:
                st.info("No passing stats found for this player/season.")
            else:
                _render_player_match_log_table(pass_log, decimal_cols=("xT", "xG Buildup"))

        with ml_tabs[3]:
            def_log = hdb.fetch_player_match_log_defensive(db, player, team, season, competition=comp_filter)
            if def_log.empty:
                st.info("No defensive stats found for this player/season.")
            else:
                _render_player_match_log_table(def_log)

        with ml_tabs[4]:
            def_loc_log = hdb.fetch_player_match_log_defensive_locations(
                db, player, team, season, competition=comp_filter
            )
            if def_loc_log.empty:
                st.info("No defensive location stats found for this player/season.")
            else:
                _render_player_match_log_table(def_loc_log)

    # ================================================================
    # TAB 3 — Shot Map
    # ================================================================
    with top_tabs[2]:
        # Season selector: individual seasons or "All Seasons" combined
        _pp_shot_season_opts = ["All Seasons"] + all_seasons
        _pp_shot_season = st.selectbox(
            "Season", _pp_shot_season_opts,
            index=_pp_shot_season_opts.index(season) if season in _pp_shot_season_opts else 0,
            key="player_page_shotmap_season", label_visibility="collapsed",
        )

        # Resolve team/season combos for the selected season scope
        if _pp_shot_season == "All Seasons":
            _pp_shot_team_seasons = team_seasons
        else:
            _pp_shot_teams = season_to_teams.get(_pp_shot_season, [team])
            _pp_shot_team_seasons = [{"team": t, "season": _pp_shot_season} for t in _pp_shot_teams]

        # Gather all match_ids in scope, ordered by date
        _pp_shot_match_ids = []
        _pp_shot_match_labels = []
        all_matches_df = hdb.fetch_matches(db)
        if not all_matches_df.empty:
            all_matches_df = all_matches_df.copy()
            all_matches_df["_season"] = all_matches_df["match_date"].apply(hdb._season_label)
            for ts in _pp_shot_team_seasons:
                ts_team, ts_season = ts["team"], ts["season"]
                pm = hdb.fetch_player_matches(db, player, ts_team, ts_season, competition=comp_filter)
                for mid, mdate, mlabel in pm:
                    if str(mid) not in [str(m) for m in _pp_shot_match_ids]:
                        _pp_shot_match_ids.append(mid)
                        _pp_shot_match_labels.append(mlabel)

        if _pp_shot_match_ids:
            # Match range slider
            n_matches = len(_pp_shot_match_ids)
            if n_matches > 1:
                sm_range = st.slider(
                    "Match Range", 1, n_matches, (1, n_matches),
                    key="player_page_shotmap_range",
                )
                sm_start, sm_end = sm_range[0] - 1, sm_range[1]
            else:
                sm_start, sm_end = 0, 1

            selected_match_ids = {str(m) for m in _pp_shot_match_ids[sm_start:sm_end]}

            # Situation filter
            sm_situation = st.selectbox(
                "Filter", ["All Shots", "Open Play", "Set Piece"],
                key="player_page_shotmap_situation",
            )

            # Fetch shots
            player_shots = hdb.fetch_shots(db, player=player)
            player_shots = player_shots[player_shots["match_id"].astype(str).isin(selected_match_ids)]
            # Exclude own goals
            player_shots = player_shots[player_shots["outcome"] != "Own Goal"]

            if sm_situation == "Open Play":
                player_shots = player_shots[~player_shots["situation"].isin(
                    {"SetPiece", "FromCorner", "FreeKick", "ThrowInSetPiece", "Penalty"})]
            elif sm_situation == "Set Piece":
                player_shots = player_shots[player_shots["situation"].isin(
                    {"SetPiece", "FromCorner", "FreeKick", "ThrowInSetPiece"})]

            if player_shots.empty:
                st.info("No shots found for the selected filters.")
            else:
                # Build stat items
                n_shots = len(player_shots)
                n_goals = int((player_shots["outcome"] == "Goal").sum())
                total_xg = player_shots["xg"].sum()
                on_target = int(player_shots["on_target"].fillna(0).astype(int).sum())

                sm_stat_items = [
                    (f"{n_shots} Shots", TITLE_COLOR),
                    (f"{on_target} On Target", TITLE_COLOR),
                    (f"{n_goals} Goals", "#2e7d32"),
                    (f"{total_xg:.2f} xG", TITLE_COLOR),
                    (f"{(total_xg / n_shots if n_shots else 0):.2f} xG per Shot", TITLE_COLOR),
                ]

                sm_subtitle = _pp_shot_season if _pp_shot_season != "All Seasons" else "All Seasons"
                if n_matches > 1 and (sm_start > 0 or sm_end < n_matches):
                    sm_subtitle += f" (matches {sm_start + 1}-{sm_end})"

                fig = plot_shot_map(
                    player_shots, player, subtitle=sm_subtitle,
                    stat_items=sm_stat_items, team_name=team,
                    competition=comp_filter if comp_filter else None,
                )
                png_buf = io.BytesIO()
                fig.savefig(png_buf, format="png", dpi=220, facecolor=fig.get_facecolor())
                png_buf.seek(0)
                st.image(png_buf, width=520)

                dl_buf = io.BytesIO()
                fig.savefig(dl_buf, format="png", dpi=300, facecolor=fig.get_facecolor())
                dl_buf.seek(0)
                st.download_button(
                    label="Download Shot Map (PNG)",
                    data=dl_buf,
                    file_name=f"{player.replace(' ', '_')}_shot_map.png",
                    mime="image/png",
                    key="player_page_shotmap_download",
                )
                plt.close(fig)
        else:
            st.info("No matches found for this player/season.")

    # ================================================================
    # TAB 4 — Pass Maps (existing content, unchanged)
    # ================================================================
    with top_tabs[3]:
        # Match selector for individual match views
        match_options = {"Full Season": None}
        for mid, mdate, mlabel in player_matches:
            match_options[mlabel] = mid
        match_col, zone_col, _map_spacer = st.columns([2, 2, 3])
        with match_col:
            match_label = st.selectbox(
                "Match", list(match_options.keys()),
                key="player_page_map_match",
            )
        selected_match_id = match_options[match_label]

        # Zone filter + matchweek range - only for Full Season view
        if selected_match_id is None:
            with zone_col:
                pp_zone = st.selectbox("Pitch Zone", _PITCH_ZONE_OPTIONS,
                                       key="player_page_map_zone")
            # Matchweek range slider (narrows which matches are included)
            all_matches_df = hdb.fetch_matches(db)
            if not all_matches_df.empty and player_matches:
                player_match_ids = {str(mid) for mid, _, _ in player_matches}
                pp_matches_in_scope = all_matches_df[
                    all_matches_df["match_id"].astype(str).isin(player_match_ids)
                ]
                pp_mw_keep_ids, _pp_mw_narrowed = _matchweek_range_slider(
                    "player_page_map_matchweek", pp_matches_in_scope
                )
            else:
                pp_mw_keep_ids = {str(mid) for mid, _, _ in player_matches} if player_matches else set()
        else:
            pp_zone = "All zones"
            pp_mw_keep_ids = None  # not used for single-match view

        map_tabs = st.tabs(["Pass Map", "Passes Received", "Touch Map", "Carries Map"])

        with map_tabs[0]:
            if selected_match_id is not None:
                player_passes = hdb.fetch_passes(db, match_id=selected_match_id, passer=player, team=team)
            else:
                player_passes = hdb.fetch_passes(db, passer=player, team=team)
                if player_matches:
                    player_passes = player_passes[player_passes["match_id"].astype(str).isin(pp_mw_keep_ids)]

            if player_passes.empty:
                st.info("No pass data found.")
            else:
                player_passes = player_passes.rename(columns={"end_x": "endX", "end_y": "endY"})
                # Zone filter (origin for passer) - Full Season only
                if selected_match_id is None:
                    player_passes = player_passes[_pitch_zone_mask(player_passes, pp_zone, "x", "y")]
                if player_passes.empty:
                    st.info("No passes found in this pitch zone.")
                else:
                    n_matches = player_passes["match_id"].nunique()
                    total = len(player_passes)
                    completed = int(player_passes["completed"].sum())
                    progressive = int(player_passes["is_progressive"].sum())
                    key_passes = int(player_passes["is_key_pass"].sum())

                    c1, c2, c3, c4, c5 = st.columns(5)
                    c1.metric("Matches", n_matches)
                    c2.metric("Passes Attempted", total)
                    c3.metric("Completion %", f"{completed / total * 100:.0f}%" if total else "0%")
                    c4.metric("Progressive", progressive)
                    c5.metric("Key Passes", key_passes)

                    stat_items = [
                        (f"{total} Attempted", TITLE_COLOR),
                        (f"{completed / total * 100:.0f}% Completion" if total else "0% Completion", TITLE_COLOR),
                        (f"{progressive} Progressive", PASS_CATEGORY_COLORS["Progressive"]),
                        (f"{key_passes} Key Passes", PASS_CATEGORY_COLORS["Key Pass"]),
                    ]
                    subtitle = f"{season}" if selected_match_id is None else match_label
                    fig = plot_pass_map(player_passes, player, team,
                                        None, None, stat_items,
                                        title_suffix=f"{_ZONE_TITLE_PREFIX.get(pp_zone, 'All')} Passes", subtitle=subtitle)
                    png_buf = io.BytesIO()
                    fig.savefig(png_buf, format="png", dpi=220, facecolor=fig.get_facecolor())
                    png_buf.seek(0)
                    st.image(png_buf, width=420)

                    download_buf = io.BytesIO()
                    fig.savefig(download_buf, format="png", dpi=300, facecolor=fig.get_facecolor())
                    download_buf.seek(0)
                    st.download_button(
                        label="Download Pass Map (PNG)",
                        data=download_buf,
                        file_name=f"{player.replace(' ', '_')}_pass_map.png",
                        mime="image/png",
                        key="player_page_passmap_download",
                    )
                    plt.close(fig)

        with map_tabs[1]:
            if selected_match_id is not None:
                recv_passes = hdb.fetch_passes(db, match_id=selected_match_id,
                                                receiver=player, team=team, completed_only=True)
            else:
                recv_passes = hdb.fetch_passes(db, receiver=player, team=team, completed_only=True)
                if player_matches:
                    recv_passes = recv_passes[recv_passes["match_id"].astype(str).isin(pp_mw_keep_ids)]

            if recv_passes.empty:
                st.info("No received pass data found.")
            else:
                recv_passes = recv_passes.rename(columns={"end_x": "endX", "end_y": "endY"})
                # Zone filter (destination for receiver) - Full Season only
                if selected_match_id is None:
                    recv_passes = recv_passes[_pitch_zone_mask(recv_passes, pp_zone, "endX", "endY")]
                if recv_passes.empty:
                    st.info("No received passes found in this pitch zone.")
                else:
                    n_matches = recv_passes["match_id"].nunique()
                    total = len(recv_passes)
                    progressive = int(recv_passes["is_progressive"].sum())
                    key_passes = int(recv_passes["is_key_pass"].sum())

                    c1, c2, c3, c4 = st.columns(4)
                    c1.metric("Matches", n_matches)
                    c2.metric("Passes Received", total)
                    c3.metric("Progressive", progressive)
                    c4.metric("Key Passes", key_passes)

                    stat_items = [
                        (f"{total} Received", TITLE_COLOR),
                        (f"{progressive} Progressive", PASS_CATEGORY_COLORS["Progressive"]),
                        (f"{key_passes} Key Passes", PASS_CATEGORY_COLORS["Key Pass"]),
                    ]
                    subtitle = f"{season}" if selected_match_id is None else match_label
                    fig = plot_pass_map(recv_passes, player, team,
                                        None, None, stat_items,
                                        title_suffix=f"{_ZONE_TITLE_PREFIX.get(pp_zone, 'All')} Passes Received", subtitle=subtitle)
                    png_buf = io.BytesIO()
                    fig.savefig(png_buf, format="png", dpi=220, facecolor=fig.get_facecolor())
                    png_buf.seek(0)
                    st.image(png_buf, width=420)

                    download_buf = io.BytesIO()
                    fig.savefig(download_buf, format="png", dpi=300, facecolor=fig.get_facecolor())
                    download_buf.seek(0)
                    st.download_button(
                        label="Download Passes Received (PNG)",
                        data=download_buf,
                        file_name=f"{player.replace(' ', '_')}_passes_received.png",
                        mime="image/png",
                        key="player_page_passrecv_download",
                    )
                    plt.close(fig)

        with map_tabs[2]:
            if selected_match_id is not None:
                player_touches = hdb.fetch_touches(db, match_id=selected_match_id, player=player, team=team)
            else:
                player_touches = hdb.fetch_touches(db, player=player, team=team)
                if player_matches:
                    player_touches = player_touches[player_touches["match_id"].astype(str).isin(pp_mw_keep_ids)]

            if player_touches.empty:
                st.info("No touch data found.")
            else:
                # Zone filter - Full Season only
                if selected_match_id is None:
                    player_touches = player_touches[_pitch_zone_mask(player_touches, pp_zone, "x", "y")]
                if player_touches.empty:
                    st.info("No touches found in this pitch zone.")
                else:
                    n_matches = player_touches["match_id"].nunique()
                    c1, c2 = st.columns(2)
                    c1.metric("Matches", n_matches)
                    c2.metric("Total Touches", len(player_touches))

                    subtitle = f"{season}" if selected_match_id is None else match_label
                    _zp_t = _ZONE_TITLE_PREFIX.get(pp_zone, "All")
                    _touch_suffix = f"{_zp_t} Touches" if _zp_t != "All" else "Touch Map"
                    fig = plot_touch_map(player_touches, player, team,
                                          subtitle=subtitle, title_suffix=_touch_suffix)
                    png_buf = io.BytesIO()
                    fig.savefig(png_buf, format="png", dpi=220, facecolor=fig.get_facecolor())
                    png_buf.seek(0)
                    st.image(png_buf, width=420)

                    download_buf = io.BytesIO()
                    fig.savefig(download_buf, format="png", dpi=300, facecolor=fig.get_facecolor())
                    download_buf.seek(0)
                    st.download_button(
                        label="Download Touch Map (PNG)",
                        data=download_buf,
                        file_name=f"{player.replace(' ', '_')}_touch_map.png",
                        mime="image/png",
                        key="player_page_touchmap_download",
                    )
                    plt.close(fig)

        with map_tabs[3]:
            if selected_match_id is not None:
                player_carries = hdb.fetch_carries(db, match_id=selected_match_id, player=player, team=team)
            else:
                player_carries = hdb.fetch_carries(db, player=player, team=team)
                if player_matches:
                    player_carries = player_carries[player_carries["match_id"].astype(str).isin(pp_mw_keep_ids)]

            if player_carries.empty:
                st.info("No carry data found.")
            else:
                player_carries = player_carries.rename(columns={"end_x": "endX", "end_y": "endY"})
                # Zone filter (origin) - Full Season only
                if selected_match_id is None:
                    player_carries = player_carries[_pitch_zone_mask(player_carries, pp_zone, "x", "y")]
                if player_carries.empty:
                    st.info("No carries found in this pitch zone.")
                else:
                    n_matches = player_carries["match_id"].nunique()
                    total = len(player_carries)
                    progressive = int(player_carries["is_progressive"].sum())
                    into_final_third = int(player_carries["into_final_third"].sum())
                    into_box = int(player_carries["into_box"].sum())
                    carry_to_shot = int(player_carries["ends_with_shot"].sum()) if "ends_with_shot" in player_carries.columns else 0

                    c1, c2, c3, c4, c5, c6 = st.columns(6)
                    c1.metric("Matches", n_matches)
                    c2.metric("Total Carries", total)
                    c3.metric("Progressive", progressive)
                    c4.metric("Into Final Third", into_final_third)
                    c5.metric("Into Box", into_box)
                    c6.metric("Carry to Shot", carry_to_shot)

                    stat_items = [
                        (f"{total} Carries", TITLE_COLOR),
                        (f"{progressive} Progressive", CARRY_CATEGORY_COLORS["Progressive"]),
                        (f"{into_final_third} Into Final Third", CARRY_CATEGORY_COLORS["Into Final Third"]),
                        (f"{into_box} Into Box", CARRY_CATEGORY_COLORS["Into Box"]),
                        (f"{carry_to_shot} Carry to Shot", CARRY_CATEGORY_COLORS["Carry to Shot"]),
                    ]
                    xt_total = player_carries["xt_carry"].sum() if "xt_carry" in player_carries.columns else 0
                    if xt_total > 0:
                        stat_items.append((f"{xt_total:.2f} xT", TITLE_COLOR))

                    subtitle = f"{season}" if selected_match_id is None else match_label
                    _zp_c = _ZONE_TITLE_PREFIX.get(pp_zone, "All")
                    fig = plot_carry_map(player_carries, player, team,
                                          None, None, stat_items,
                                          title_suffix=f"{_zp_c} Carries", subtitle=subtitle)
                    png_buf = io.BytesIO()
                    fig.savefig(png_buf, format="png", dpi=220, facecolor=fig.get_facecolor())
                    png_buf.seek(0)
                    st.image(png_buf, width=420)

                    download_buf = io.BytesIO()
                    fig.savefig(download_buf, format="png", dpi=300, facecolor=fig.get_facecolor())
                    download_buf.seek(0)
                    st.download_button(
                        label="Download Carries Map (PNG)",
                        data=download_buf,
                        file_name=f"{player.replace(' ', '_')}_carries_map.png",
                        mime="image/png",
                        key="player_page_carrymap_download",
                    )
                    plt.close(fig)

    # ================================================================
    # TAB 5 — Passing Pairs (existing content, unchanged)
    # ================================================================
    with top_tabs[4]:
        # Match range selector for the Pairs section: "Full Season" or pick a
        # contiguous range via From/To dropdowns.
        pair_match_labels = [mlabel for _, _, mlabel in player_matches]
        pair_match_id_by_label = {mlabel: mid for mid, _, mlabel in player_matches}

        pr_mode_col, pr_from_col, pr_to_col, _pr_spacer = st.columns([1.5, 2, 2, 2])
        with pr_mode_col:
            pair_range_mode = st.selectbox(
                "Scope", ["Full Season", "Match Range", "Single Match"],
                key="player_page_pair_mode",
            )

        pair_match_ids = None  # None = full season (all matches for this team/comp)
        if pair_range_mode == "Single Match" and pair_match_labels:
            with pr_from_col:
                pair_single_label = st.selectbox(
                    "Match", pair_match_labels, key="player_page_pair_single",
                )
            pair_match_ids = {str(pair_match_id_by_label[pair_single_label])}
        elif pair_range_mode == "Match Range" and len(pair_match_labels) >= 2:
            with pr_from_col:
                pair_from_label = st.selectbox(
                    "From", pair_match_labels, index=0,
                    key="player_page_pair_from",
                )
            from_idx = pair_match_labels.index(pair_from_label)
            to_options = pair_match_labels[from_idx:]
            with pr_to_col:
                pair_to_label = st.selectbox(
                    "To", to_options, index=len(to_options) - 1,
                    key="player_page_pair_to",
                )
            to_idx = pair_match_labels.index(pair_to_label)
            pair_match_ids = {
                str(pair_match_id_by_label[pair_match_labels[i]])
                for i in range(from_idx, to_idx + 1)
            }
        elif pair_range_mode == "Match Range" and len(pair_match_labels) < 2:
            st.info("Need at least 2 matches for a range.")

        pair_tabs = st.tabs(["Passing Pairs", "Shot Pairs"])

        with pair_tabs[0]:
            if pair_match_ids is not None and len(pair_match_ids) == 1:
                # Single match — use the direct API
                pass_pairs = hdb.fetch_team_passing_pairs(
                    db, team, match_id=next(iter(pair_match_ids)))
            elif pair_match_ids is not None:
                # Match range — fetch all passes then filter to the range
                all_passes = hdb.fetch_passes(db, team=team, completed_only=True)
                all_passes = all_passes[all_passes["match_id"].astype(str).isin(pair_match_ids)]
                all_passes = all_passes.dropna(subset=["receiver"])
                if all_passes.empty:
                    pass_pairs = pd.DataFrame(columns=["passer", "receiver", "count"])
                else:
                    pass_pairs = (all_passes.groupby(["passer", "receiver"]).size()
                                  .reset_index(name="count")
                                  .sort_values("count", ascending=False)
                                  .reset_index(drop=True))
            else:
                # Full season
                pass_pairs = hdb.fetch_team_passing_pairs(
                    db, team, match_id=None, competition=comp_filter)
            if pass_pairs.empty:
                st.info("No passing pair data found.")
            else:
                left = (pass_pairs.loc[pass_pairs["passer"] == player, ["receiver", "count"]]
                        .rename(columns={"receiver": "Receiver", "count": "Passes Completed"})
                        .sort_values("Passes Completed", ascending=False)
                        .reset_index(drop=True))
                right = (pass_pairs.loc[pass_pairs["receiver"] == player, ["passer", "count"]]
                         .rename(columns={"passer": "Passer", "count": "Passes Completed"})
                         .sort_values("Passes Completed", ascending=False)
                         .reset_index(drop=True))
                col1, col2 = st.columns(2)
                with col1:
                    st.markdown(f"**Passes by {player}**")
                    if left.empty:
                        st.info("No outgoing passes found.")
                    else:
                        st.dataframe(left, use_container_width=False, hide_index=True,
                                     height=_no_scroll_height(left))
                with col2:
                    st.markdown(f"**Passes Received by {player}**")
                    if right.empty:
                        st.info("No incoming passes found.")
                    else:
                        st.dataframe(right, use_container_width=False, hide_index=True,
                                     height=_no_scroll_height(right))

        with pair_tabs[1]:
            if pair_match_ids is not None and len(pair_match_ids) == 1:
                shot_pairs = hdb.fetch_team_shot_pairs(
                    db, team, match_id=next(iter(pair_match_ids)))
            elif pair_match_ids is not None:
                # Match range — rebuild shot pairs from raw shots in range
                all_shots = hdb.fetch_shots(db, team=team)
                all_shots = all_shots[all_shots["match_id"].astype(str).isin(pair_match_ids)]
                if all_shots.empty:
                    shot_pairs = pd.DataFrame(columns=["shot_taker", "passer", "count"])
                else:
                    import json as _json
                    records = []
                    for _, r in all_shots.iterrows():
                        extra = _json.loads(r["extra_json"]) if r.get("extra_json") else {}
                        sca1_player = extra.get("SCA1_Player")
                        sca1_action = extra.get("SCA1_Action")
                        if sca1_player and str(sca1_action).startswith("Pass"):
                            records.append({"shot_taker": r["player"], "passer": sca1_player})
                    if not records:
                        shot_pairs = pd.DataFrame(columns=["shot_taker", "passer", "count"])
                    else:
                        shot_pairs = (pd.DataFrame(records)
                                      .groupby(["shot_taker", "passer"]).size()
                                      .reset_index(name="count")
                                      .sort_values("count", ascending=False)
                                      .reset_index(drop=True))
            else:
                # Full season
                shot_pairs = hdb.fetch_team_shot_pairs(
                    db, team, match_id=None, competition=comp_filter)
            if shot_pairs.empty:
                st.info("No shot pair data found.")
            else:
                left = (shot_pairs.loc[shot_pairs["passer"] == player, ["shot_taker", "count"]]
                        .rename(columns={"shot_taker": "Shot Taker", "count": "Shots"})
                        .sort_values("Shots", ascending=False)
                        .reset_index(drop=True))
                right = (shot_pairs.loc[shot_pairs["shot_taker"] == player, ["passer", "count"]]
                         .rename(columns={"passer": "Passer", "count": "Shots"})
                         .sort_values("Shots", ascending=False)
                         .reset_index(drop=True))
                col1, col2 = st.columns(2)
                with col1:
                    st.markdown(f"**Assists by {player}**")
                    if left.empty:
                        st.info("No assist data found.")
                    else:
                        st.dataframe(left, use_container_width=False, hide_index=True,
                                     height=_no_scroll_height(left))
                with col2:
                    st.markdown(f"**{player}'s Shots (by Assister)**")
                    if right.empty:
                        st.info("No shot data found.")
                    else:
                        st.dataframe(right, use_container_width=False, hide_index=True,
                                     height=_no_scroll_height(right))


# ============================================================
# Dispatch: a "?match_id=..." query param (set by clicking a Fixtures row's
# "Report" link) swaps the WHOLE page over to the single-match detail view,
# and a "?team=..." query param (set by clicking any team-name link - see
# _linkify_team_cell()) swaps it over to that team's Team Page instead -
# both instead of the normal tabbed dashboard. See this module's own
# docstring for why a query param rather than a real second page.
# ============================================================
_match_id_param = st.query_params.get("match_id")
_team_param = st.query_params.get("team")
_player_param = st.query_params.get("player")

if _match_id_param:
    _render_match_detail(db, _match_id_param)
elif _player_param and _team_param:
    _render_player_page(db, _player_param, _team_param)
elif _team_param:
    _render_team_page(db, _team_param)
else:
    # Title and logo share one row (title left, logo pinned to the row's
    # right edge via the flexbox wrapper) rather than the logo floating
    # independently of the page - per request, right-aligned specifically,
    # not just "somewhere in the right column" (a plain st.image() in a
    # narrow column would sit at THAT column's left edge, not the page's
    # right edge).
    title_col, logo_col = st.columns([8, 1])
    with title_col:
        st.title("Match History Dashboard")
    with logo_col:
        st.markdown(
            f'<div style="display:flex; justify-content:flex-end; align-items:center; '
            f'height:100%; padding-top:14px;">{logo_img_tag(90)}</div>',
            unsafe_allow_html=True,
        )

    _active_tab = _active_dash_tab()
    _render_dash_tab_bar(_active_tab)

    if _active_tab == "league_overview":
        # League dropdown - scopes the League Table + every Team Stats
        # category table below to one competition (matches.competition).
        # Only one league exists today ('Premier League', the free-text
        # default on the "Save to Database" form), so this has just one
        # option for now, but every fetch call below already takes this
        # selection - a second competition needs no further code changes,
        # just matches saved under a different Competition value.
        available_leagues = hdb.fetch_available_competitions(db)
        # Season dropdown - scopes the same League Table + Team Stats
        # tables to one season (see history_db._season_label()), same
        # "index=0 is the most recent" convention as the Team Page/Player
        # Stats tabs' own season dropdowns (fetch_available_seasons()
        # already sorts most-recent-first). Without this, a match saved
        # from an entirely different season (e.g. one added years before
        # this project's current data) would get silently counted into
        # whatever's currently on screen - a league table in particular is
        # meant to be one season's worth of results, not every match ever
        # saved.
        available_seasons = hdb.fetch_available_seasons(db)
        if available_leagues or available_seasons:
            league_col, season_col, _spacer = st.columns([1, 1, 2])
            with league_col:
                selected_league = (
                    st.selectbox("League", available_leagues, index=0, key="league_overview_league")
                    if available_leagues else None
                )
            with season_col:
                selected_season = (
                    st.selectbox("Season", available_seasons, index=0, key="league_overview_season")
                    if available_seasons else None
                )
        else:
            selected_league = None
            selected_season = None

        _lo_main, _lo_form = st.tabs(["Overview", "Form Table"])

        with _lo_main:
            league_table = hdb.fetch_league_table(db, competition=selected_league, season=selected_season)
            if league_table.empty:
                st.info(
                    "No completed match results saved yet - publish at least one match with 'Save to "
                    "Database' first."
                )
            else:
                st.subheader("League Table")
                # Rendered via _render_data_table_html() (rather than
                # st.dataframe) so the Team column can be a real link to that
                # team's Team Page (see _linkify_team_cell()) - st.dataframe's
                # own LinkColumn can't show a clean, human-readable team name as
                # the link text (only a fixed string or a regex pulled straight
                # from the url-encoded URL itself).
                _render_data_table_html(league_table, link_columns=("Team",), sort_key="league_table")

            st.subheader("Team Stats")
            # Controls row: Category | For/Against | Sort by | Direction
            _cat_col, _fa_col, _sort_col, _dir_col = st.columns([2, 1.2, 2, 1.2])
            with _cat_col:
                totals_category = st.selectbox(
                    "Category", ["Shots", "Passing", "Touches", "Defensive Actions",
                                 "Defensive Action Location", "Team Style"],
                    key="team_totals_category"
                )
            # For/Against toggle — Shots already merges both sides; for
            # Passing/Touches/Defensive Actions/Defensive Action Location
            # the DB only stores "For" stats, so only Shots and Team Style
            # have a real "Against" option.
            _fa_categories = {"Shots", "Passing", "Touches", "Team Style"}
            with _fa_col:
                if totals_category in _fa_categories:
                    ts_mode = st.radio(
                        "View", ["For", "Against"], horizontal=True,
                        key="team_stats_for_against",
                        help="'For' = what each team did. 'Against' = what opponents did against each team."
                    )
                else:
                    ts_mode = "For"
                    st.markdown("<div style='height:54px'></div>", unsafe_allow_html=True)

            # ------ build the DataFrame for the selected category ------
            _ts_df = pd.DataFrame()
            _ts_empty_msg = None

            if totals_category == "Shots":
                shot_for_df, shot_against_df = hdb.fetch_season_shot_totals(
                    db, competition=selected_league, season=selected_season)
                if shot_for_df.empty and shot_against_df.empty:
                    _ts_empty_msg = "No shots saved yet - publish at least one match with 'Save to Database' first."
                else:
                    def _shot_side_totals(df, suffix):
                        out_cols = ["Team", f"Shots {suffix}", f"Goals {suffix}", f"xG {suffix}",
                                    f"xG per Shot {suffix}"]
                        if df.empty:
                            return pd.DataFrame(columns=out_cols)
                        agg = df.groupby("Team")[["Shots", "Goals", "Total xG"]].sum().reset_index()
                        agg = agg.rename(columns={"Shots": f"Shots {suffix}", "Goals": f"Goals {suffix}",
                                                   "Total xG": f"xG {suffix}"})
                        agg[f"xG {suffix}"] = agg[f"xG {suffix}"].round(2)
                        shots_col = agg[f"Shots {suffix}"]
                        safe_denominator = shots_col.where(shots_col != 0, 1)
                        agg[f"xG per Shot {suffix}"] = (
                            (agg[f"xG {suffix}"] / safe_denominator).where(shots_col != 0, 0.0).round(2)
                        )
                        return agg[out_cols]

                    if ts_mode == "For":
                        _ts_df = _shot_side_totals(shot_for_df, "For")
                        if not shot_against_df.empty:
                            _ts_df = _ts_df.merge(
                                _shot_side_totals(shot_against_df, "Against"), on="Team", how="outer"
                            ).fillna(0)
                    else:
                        _ts_df = _shot_side_totals(shot_against_df, "Against")
                        if not shot_for_df.empty:
                            _ts_df = _ts_df.merge(
                                _shot_side_totals(shot_for_df, "For"), on="Team", how="outer"
                            ).fillna(0)
                    for c in _ts_df.columns:
                        if c != "Team":
                            _ts_df[c] = _ts_df[c].astype(float if "xG" in c else int)
            elif totals_category == "Passing":
                if ts_mode == "For":
                    _ts_df = hdb.fetch_season_passing_totals(
                        db, competition=selected_league, season=selected_season)
                else:
                    _ts_df = hdb.fetch_season_passing_against_totals(
                        db, competition=selected_league, season=selected_season)
                if _ts_df.empty:
                    _ts_empty_msg = "No passing stats saved yet - publish at least one match with 'Save to Database' first."
            elif totals_category == "Touches":
                if ts_mode == "For":
                    _ts_df = hdb.fetch_season_touches_totals(
                        db, competition=selected_league, season=selected_season)
                else:
                    _ts_df = hdb.fetch_season_touches_against_totals(
                        db, competition=selected_league, season=selected_season)
                if _ts_df.empty:
                    _ts_empty_msg = (
                        "No touch data saved yet. This needs matches saved AFTER the touches table was "
                        "added - re-run 'Save to Database' on your matches in the combined report app to "
                        "backfill it."
                    )
            elif totals_category == "Defensive Actions":
                _ts_df = hdb.fetch_season_defensive_totals(
                    db, competition=selected_league, season=selected_season)
                if _ts_df.empty:
                    _ts_empty_msg = (
                        "No defensive stats saved yet - publish at least one match with 'Save to Database' "
                        "first."
                    )
            elif totals_category == "Defensive Action Location":
                _ts_df = hdb.fetch_season_defensive_location_totals(
                    db, competition=selected_league, season=selected_season)
                if _ts_df.empty:
                    _ts_empty_msg = (
                        "No defensive action location data saved yet. This namespace was added partway "
                        "through this project - re-run 'Save to Database' on your matches in the combined "
                        "report app to backfill it."
                    )
            elif totals_category == "Team Style":
                if ts_mode == "For":
                    _ts_df = hdb.fetch_season_team_style_totals(
                        db, competition=selected_league, season=selected_season)
                else:
                    _ts_df = hdb.fetch_season_team_style_against_totals(
                        db, competition=selected_league, season=selected_season)
                if _ts_df.empty:
                    _ts_empty_msg = (
                        "No Team Style stats saved yet - publish at least one match with 'Save to Database' "
                        "first."
                    )

            if _ts_empty_msg:
                st.info(_ts_empty_msg)
            elif not _ts_df.empty:
                # Sort controls — populated from the actual columns
                sortable_cols = [c for c in _ts_df.columns if c != "Team"]
                with _sort_col:
                    sort_by = st.selectbox("Sort by", sortable_cols, index=0,
                                           key="team_stats_sort_col")
                with _dir_col:
                    sort_dir = st.radio("Direction", ["High to Low", "Low to High"],
                                        horizontal=True, key="team_stats_sort_dir")
                _ts_df["Team"] = _ts_df["Team"].map(_display_team_name)
                _sorted_df = _render_sticky_col_table(
                    _ts_df, sort_col=sort_by,
                    sort_asc=(sort_dir == "Low to High"))
                if _sorted_df is not None and not _sorted_df.empty:
                    _csv = _sorted_df.to_csv(index=False).encode("utf-8")
                    st.download_button("⬇ Download CSV", _csv,
                                       file_name=f"team_stats_{totals_category.lower().replace(' ', '_')}.csv",
                                       mime="text/csv", key="team_stats_csv_dl")
                if totals_category == "Touches":
                    st.caption(
                        "Progressive Carries, Carries into Final Third/Box, and Passes Received show 0 for "
                        "matches saved before this stat was added to the database - re-save an older match "
                        "in the combined report app to backfill it. Total Touches/thirds/Attacking Box are "
                        "unaffected and cover every match with saved touch data."
                    )
                if totals_category == "Team Style":
                    st.caption(
                        "Field Tilt/PPDA/Passes per Sequence/Def Line Height are plain averages across "
                        "saved matches (not summed). 10+ Pass Sequences shows both a season total and "
                        "a per-game average. Deep Completions, Total Number of Sprints and Line Breaking "
                        "Passes are season totals (summed). Toggle 'Against' to see the same stats from "
                        "the opponent's perspective."
                    )

        # ── Form Table: the league table for any date range in this season ──
        with _lo_form:
            _lo_matches = hdb.fetch_matches(db)
            if selected_league is not None and not _lo_matches.empty:
                _lo_matches = _lo_matches[_lo_matches["competition"] == selected_league]
            if selected_season is not None and not _lo_matches.empty:
                _lo_matches = _lo_matches[_lo_matches["match_date"].apply(hdb._season_label) == selected_season]
            if _lo_matches.empty:
                st.info("No matches saved yet for this league/season.")
            else:
                _days = pd.to_datetime(_lo_matches["match_date"].astype(str).str[:10], errors="coerce").dropna()
                _first, _last = _days.min().date(), _days.max().date()
                # Default window: the last 6 weeks of saved matches (a typical
                # form period), clamped to the season.
                _default_start = max(_first, _last - datetime.timedelta(weeks=6))
                _fd1, _fd2, _fd_spacer = st.columns([1, 1, 2])
                with _fd1:
                    form_start = st.date_input("Start date", value=_default_start,
                                               min_value=_first, max_value=_last,
                                               key=f"form_start_{selected_league}_{selected_season}")
                with _fd2:
                    form_end = st.date_input("End date", value=_last,
                                             min_value=_first, max_value=_last,
                                             key=f"form_end_{selected_league}_{selected_season}")
                if form_start > form_end:
                    st.error("Start date is after the end date.")
                else:
                    form_table = hdb.fetch_league_table(db, competition=selected_league,
                                                        season=selected_season,
                                                        start_date=form_start, end_date=form_end)
                    if form_table.empty:
                        st.info("No completed matches in that date range.")
                    else:
                        st.subheader(f"Form Table: {form_start:%d %b %Y} to {form_end:%d %b %Y}")
                        _render_data_table_html(form_table, link_columns=("Team",), sort_key="form_table")

    elif _active_tab == "fixtures":
        fixtures = hdb.fetch_fixtures(db)
        if fixtures.empty:
            st.info("No matches published yet - run the combined report app and use 'Save to Database'.")
        else:
            # Three independent filters - League/Matchweek default to "All"
            # (League exists mainly for whenever more than one competition
            # gets saved here - matches.competition is the free-text field
            # on the "Save to Database" form, so it already supports that;
            # today it's basically always "Premier League"), but Season
            # defaults to the CURRENT season (the most recent one with a
            # saved match - see hdb._season_label()) rather than "All
            # seasons", per request: with several seasons now saved, "all
            # seasons at once" was a confusing/cluttered default view, and
            # a Fixtures tab is normally checked for "what's the current
            # season looking like" first. "All seasons" is still the first
            # option in the dropdown, so switching back to it is one click
            # away. Matchweek is None for matches saved before that field
            # existed (a genuinely new scraped field - see fotmob_report.
            # extract_matchweek() - so needs a re-save to backfill); Season
            # is derived from match_date, which every match already has, so
            # it never needs backfilling.
            # Narrow columns for each dropdown (rather than 3 equal thirds),
            # sized roughly to their longest option's actual text width - a
            # full-width selectbox left a lot of empty space next to short
            # values like a two-digit matchweek number. The trailing big
            # spacer column just soaks up the rest of the row rather than
            # stretching any dropdown to fill it.
            filter_cols = st.columns([2, 2, 1, 5])

            def _matchweek_sort_key(w):
                try:
                    return (0, int(w))
                except (ValueError, TypeError):
                    return (1, str(w))

            with filter_cols[0]:
                seasons = sorted(fixtures["Season"].dropna().unique(), reverse=True)
                season_options = ["All seasons"] + seasons
                # Defaults to the most recent season (seasons is already
                # sorted most-recent-first, same convention as hdb.fetch_
                # available_seasons()) rather than "All seasons" - only
                # applies the first time this widget is created, exactly
                # like the League dropdown's own default_league_index just
                # below; once the user picks something else, Streamlit's
                # own key="fixtures_season" session state takes over.
                default_season_index = 1 if seasons else 0
                season_choice = st.selectbox(
                    "Season", season_options, index=default_season_index, key="fixtures_season"
                )
            with filter_cols[1]:
                leagues = sorted(fixtures["Competition"].dropna().unique())
                league_options = ["All leagues"] + leagues
                # Defaults to Premier League (rather than "All leagues") on
                # first load - falls back to "All leagues" (index 0) if no
                # Premier League match has been saved yet. Only applies the
                # default via index= the first time the widget is created;
                # once the user picks something else, Streamlit's own
                # key="fixtures_league" session state takes over as normal.
                default_league_index = (
                    league_options.index("Premier League") if "Premier League" in league_options else 0
                )
                league_choice = st.selectbox(
                    "League", league_options, index=default_league_index, key="fixtures_league"
                )
            with filter_cols[2]:
                weeks = sorted(fixtures["Matchweek"].dropna().unique(), key=_matchweek_sort_key)
                week_choice = st.selectbox("Matchweek", ["All matchweeks"] + weeks, key="fixtures_matchweek")

            scoped = fixtures
            if week_choice != "All matchweeks":
                scoped = scoped[scoped["Matchweek"] == week_choice]
            if league_choice != "All leagues":
                scoped = scoped[scoped["Competition"] == league_choice]
            if season_choice != "All seasons":
                scoped = scoped[scoped["Season"] == season_choice]

            if scoped.empty:
                st.info("No matches match this filter.")
            else:
                _render_fixtures_like_table(scoped)
                # Every row in `scoped` is actually rendered above - there's
                # no pagination/row cap on this table (unlike the Player
                # Stats tab's own tables) - so this is purely a filter
                # summary, not a "X of Y shown, rest hidden" indicator:
                # len(fixtures) is every match saved (across every season/
                # league/matchweek), and len(scoped) is how many of those
                # match the three dropdowns above. Worded explicitly as
                # "matching these filters" to avoid reading like a
                # truncated view.
                st.caption(
                    f"{len(scoped)} match(es) matching these filters (out of {len(fixtures)} saved in total)."
                )

    elif _active_tab == "player_stats":
        _render_player_stats_tab(db)

    elif _active_tab == "team":
        matches = hdb.fetch_matches(db)
        teams = sorted(set(matches["home_team"].dropna()) | set(matches["away_team"].dropna()))
        if not teams:
            st.info("No matches published yet.")
        else:
            team = st.selectbox("Team", teams, format_func=_display_team_name)
            trends = hdb.fetch_team_trends(db, team)
            if trends.empty:
                st.info(f"No stats saved yet for {_display_team_name(team)}.")
            else:
                if "team" in trends.columns:
                    trends = trends.assign(team=trends["team"].map(_display_team_name))
                st.dataframe(trends, use_container_width=True, hide_index=True)
                numeric_cols = [c for c in trends.columns
                                 if c not in ("match_date", "match_id", "team", "is_home")
                                 and pd.api.types.is_numeric_dtype(trends[c])]
                if numeric_cols:
                    chosen = st.multiselect("Chart these stats over time", numeric_cols,
                                             default=numeric_cols[:3])
                    if chosen:
                        chart_df = trends.set_index("match_date")[chosen]
                        st.line_chart(chart_df)

    elif _active_tab == "player":
        matches = hdb.fetch_matches(db)
        if matches.empty:
            st.info("No matches published yet.")
        else:
            # A dropdown of the players actually saved in the database, rather
            # than a free-text "type the exact name" box - fetch_player_trends()
            # does an exact, case-sensitive match with no fuzzy fallback, so a
            # typed name that's off by a space or capitalization used to just
            # silently return nothing. Picking from a list removes that failure
            # mode entirely.
            players = hdb.fetch_distinct_players(db)
            if not players:
                st.info("No player stats saved yet.")
            else:
                player = st.selectbox("Player", players)
                trends = hdb.fetch_player_trends(db, player)
                if trends.empty:
                    st.info(f"No stats saved yet for '{player}'.")
                else:
                    st.dataframe(trends, use_container_width=True, hide_index=True)
                    numeric_cols = [c for c in trends.columns
                                     if c not in ("match_date", "match_id", "team", "player")
                                     and pd.api.types.is_numeric_dtype(trends[c])]
                    if numeric_cols:
                        chosen = st.multiselect("Chart these stats over time", numeric_cols,
                                                 default=numeric_cols[:3], key="player_chart_cols")
                        if chosen:
                            chart_df = trends.set_index("match_date")[chosen]
                            st.line_chart(chart_df)

    elif _active_tab == "shots":
        # League + Season dropdowns, added per request - this tab used to
        # show every saved shot pooled together with no scoping at all.
        # League defaults to Premier League (falling back to whatever's
        # first alphabetically if that's ever not an option - e.g. a
        # database with only Champions League matches saved); Season
        # defaults to _CURRENT_SEASON and, same as the season Pass Map/
        # Passes Received/Touch Map tabs, is restricted to Man Utd's own
        # row only when an earlier season is picked (see _CURRENT_SEASON's
        # own comment on why - only Man Utd has complete data for those
        # right now). All three dropdowns are the same narrow width (not
        # the whole page) and share one row, with a trailing spacer column
        # soaking up the rest of the row rather than stretching any of
        # them wider.
        available_leagues = hdb.fetch_available_competitions(db)
        if not available_leagues:
            st.info("No shots saved yet - publish at least one match with 'Save to Database' first.")
        else:
            default_league_index = (
                available_leagues.index("Premier League") if "Premier League" in available_leagues else 0
            )
            league_col, season_col, situation_col, _spacer = st.columns([1, 1, 1, 4])
            with league_col:
                league = st.selectbox(
                    "League", available_leagues, index=default_league_index, key="shots_tab_league"
                )

            matches = hdb.fetch_matches(db)
            available_seasons = _available_seasons_for_league(matches, league)
            if not available_seasons:
                st.info(f"No shots saved yet for {league}.")
            else:
                with season_col:
                    season = st.selectbox(
                        "Season", available_seasons, index=_default_season_index(available_seasons),
                        key="shots_tab_season",
                    )
                restrict_to_man_utd = season != _CURRENT_SEASON

                for_df, against_df = hdb.fetch_season_shot_totals(db, competition=league, season=season)
                if restrict_to_man_utd:
                    for_df = for_df[for_df["Team"].apply(hdb._is_man_utd)]
                    against_df = against_df[against_df["Team"].apply(hdb._is_man_utd)]

                if for_df.empty and against_df.empty:
                    st.info(
                        f"No shots saved yet for {season} {league}"
                        + (" (Man Utd only, for now)." if restrict_to_man_utd else ".")
                    )
                else:
                    if restrict_to_man_utd:
                        st.caption(
                            "Only Man Utd has complete data saved for earlier seasons right now, "
                            "so other clubs are hidden here until that catches up."
                        )
                    situations_present = sorted(
                        (set(for_df["Situation"]) | set(against_df["Situation"])) - _HIDDEN_SITUATIONS
                    )
                    situation_options = ["All situations"] + situations_present
                    with situation_col:
                        chosen = st.selectbox(
                            "Situation",
                            situation_options,
                            format_func=lambda s: s if s == "All situations" else _situation_display_name(s),
                            key="shots_tab_situation",
                        )

                    def _team_totals_for(df):
                        scoped = df if chosen == "All situations" else df[df["Situation"] == chosen]
                        if scoped.empty:
                            return pd.DataFrame(columns=["Team", "Shots", "Goals", "Total xG"])
                        out = (scoped.groupby("Team")[["Shots", "Goals", "Total xG"]]
                               .sum()
                               .reset_index()
                               .sort_values("Total xG", ascending=False)
                               .reset_index(drop=True))
                        out["Total xG"] = out["Total xG"].round(2)
                        return out

                    # When the Corner situation is selected, merge in total
                    # corners taken and a "Corner Goal %" column so the user
                    # can see conversion rate at a glance.
                    is_corner = chosen == "FromCorner"
                    if is_corner:
                        corners_for_df, corners_against_df = hdb.fetch_season_corners(
                            db, competition=league, season=season,
                        )

                    def _add_corner_cols(totals_df, corners_df):
                        """Merge corner-taken totals and compute Corner Goal %."""
                        if corners_df.empty:
                            totals_df["Corners Taken"] = 0
                            totals_df["Corner Goal %"] = "0.0%"
                            return totals_df
                        merged = totals_df.merge(corners_df, on="Team", how="left")
                        merged["Corners Taken"] = merged["Corners"].fillna(0).astype(int)
                        merged["Corner Goal %"] = merged.apply(
                            lambda r: f"{r['Goals'] / r['Corners Taken'] * 100:.1f}%"
                            if r["Corners Taken"] > 0 else "0.0%",
                            axis=1,
                        )
                        merged.drop(columns=["Corners"], inplace=True, errors="ignore")
                        return merged

                    col1, col2 = st.columns(2)
                    with col1:
                        st.subheader("For")
                        # Plain st.dataframe - native instant column-header
                        # sort, no page reload (same tradeoff as the 5 Team
                        # Stats tables above: Team is plain text here, not a
                        # link).
                        for_totals = _team_totals_for(for_df)
                        if is_corner:
                            for_totals = _add_corner_cols(for_totals, corners_for_df)
                        st.dataframe(for_totals, use_container_width=False, hide_index=True,
                                     height=_no_scroll_height(for_totals))
                    with col2:
                        st.subheader("Against")
                        against_totals = _team_totals_for(against_df)
                        if is_corner:
                            against_totals = _add_corner_cols(against_totals, corners_against_df)
                        st.dataframe(against_totals, use_container_width=False, hide_index=True,
                                     height=_no_scroll_height(against_totals))

    elif _active_tab == "season_touchmap":
        _render_season_touchmap(db)

