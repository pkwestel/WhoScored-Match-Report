"""
batch_lib.py
=============
Shared, non-UI orchestration logic for running a full combined WhoScored +
FotMob report for one match, and for publishing it to the history database
- factored out so both combined_streamlit_app.py (one match at a time) and
batch_run_app.py (a whole weekend's matches in one sitting) call the exact
same underlying report-building and database-saving code, rather than two
copies that could quietly drift apart.

This module has NO Streamlit dependency at all (same reasoning as
pitch_viz.py not having top-level UI calls - see that file's own docstring)
- progress updates go through an optional status_cb callback instead of
calling st.write()/st.spinner() directly, so this same code is usable from
a plain script, a future scheduled job, or any UI, not just Streamlit.
"""

import io

import whoscored_report as wr
import fotmob_report as fr
import combined_report as cr
import history_db as hdb


def find_existing_match(db_url, home_name, away_name, match_date_iso):
    """
    Anti-duplicate check for the batch runner: does a match already exist in
    the history database for this exact (home team, away team, date)
    combination? Used to default an already-saved match's "Run" checkbox to
    UNCHECKED, so re-running the batch runner over a weekend you already
    processed doesn't silently re-scrape (and re-hit WhoScored/FotMob for)
    matches that are already saved - the whole point of a random delay
    between matches is to avoid unnecessary bursty traffic, and re-scraping
    something already in the database is the most avoidable traffic there
    is.

    Matches on (home, away, date) rather than home/away alone, since the
    same two teams can legitimately meet twice in a season (the reverse
    league fixture, or a cup tie) - date is what disambiguates those rather
    than treating every past meeting between two teams as the same match.
    Team names are compared via combined_report.canonical_team_name(), so a
    spelling difference between what the fixtures page calls a team and
    what's already stored ("Man Utd" vs "Manchester United") doesn't cause
    a false "not found" and a needless re-scrape.

    This intentionally does NOT block a deliberate re-run - it only affects
    the checkbox's default state, never whether a row even appears. Rerun
    something on purpose (e.g. to pick up a stat-calculation fix, like
    Defensive Action Height's formula update earlier in this project) by
    just checking the box yourself.

    Returns a dict with {'found': True, 'fm_url': ..., 'ws_url': ...} when
    found, or False (never found) on any database error - a connection
    hiccup here should never block you from running matches, just leave
    the duplicate check inconclusive rather than crashing the batch runner
    over it.
    """
    try:
        db = hdb.get_db(db_url)
        hdb.init_schema(db)
        existing = hdb.fetch_matches(db)
        db.close()
    except Exception:
        return False

    if existing.empty:
        return False

    target_home = cr.canonical_team_name(home_name)
    target_away = cr.canonical_team_name(away_name)
    target_date = str(match_date_iso)[:10]  # just the YYYY-MM-DD part
    for _, row in existing.iterrows():
        # match_date in the DB can be either a plain date "2026-10-25" or
        # a kickoff datetime "2026-10-25 15:00" — compare only the first
        # 10 characters (the date portion) so both formats match.
        db_date = str(row.get("match_date", ""))[:10]
        if (cr.canonical_team_name(row.get("home_team", "")) == target_home
                and cr.canonical_team_name(row.get("away_team", "")) == target_away
                and db_date == target_date):
            return {
                'found': True,
                'fm_url': row.get('fm_url') or '',
                'ws_url': row.get('ws_url') or '',
            }
    return False


def run_combined_report(ws_url, fm_url, fm_out_dir, status_cb=None, fm_json=None):
    """
    Runs the exact same scrape-and-compute sequence combined_streamlit_app.py's
    single-match flow already uses, for one (WhoScored URL, FotMob URL) pair,
    returning a dict in the same shape as that app's own
    st.session_state["combined_report"] (including the built workbook's raw
    bytes, so a batch run can still offer a per-match download).

    status_cb: optional callable(str) invoked with short progress messages
    ("Scraping WhoScored...", "Opening the FotMob match page...", etc.) -
    lets a caller show live progress without this function needing to know
    anything about Streamlit widgets (st.spinner, st.write, ...) itself.
    Pass None to run silently (e.g. from a plain script).

    Raises on any failure - the caller (batch_run_app.py) is responsible for
    catching this per-match so one bad match in a batch doesn't stop the
    rest from running.
    """
    def _status(msg):
        if status_cb:
            status_cb(msg)

    _status(f"Scraping WhoScored: {ws_url.strip()}")
    df, match_info = wr.scrape_match(ws_url.strip())
    ws_home_name = match_info.get("home_name")
    ws_away_name = match_info.get("away_name")
    ws_match_json = match_info.get("match_json")
    ws_match_date = match_info.get("match_date")

    _status(f"WhoScored returned: {ws_home_name} vs {ws_away_name} ({ws_match_date or 'no date'})")
    _status("Computing WhoScored tables...")
    _, player_totals, team_totals, progressive_received = wr.compute_progressive_passes(df)
    passes_received = wr.compute_passes_received(df)
    passing_pairs = wr.compute_passing_pairs(df)
    team_carries, player_carries, carries_df = wr.compute_carries(df)
    sca_out = wr.compute_sca(df)
    shot_pairs = wr.compute_shot_pairs(sca_out)
    xt_received = wr.compute_xt_received(df)
    team_summary, player_third = wr.compute_touches(df, team_carries, player_carries,
                                                      passes_received, progressive_received,
                                                      xt_received=xt_received)
    passing_out = wr.compute_passing(df, player_totals, sca_out)
    chains_df, team_sequences = wr.compute_sequences(df)
    field_tilt = wr.compute_field_tilt(team_summary)
    ppda = wr.compute_ppda(df)
    defensive_stats = wr.compute_defensive_stats(df, match_json=ws_match_json)
    defensive_actions = wr.compute_defensive_actions(df)
    defensive_action_location = wr.compute_defensive_action_location(df)
    corners = wr.compute_corners(df)
    totals_out = wr.compute_totals(team_summary, team_totals, passing_out, sca_out,
                                    chains_df, team_sequences, field_tilt, ppda,
                                    defensive_stats, corners, ws_home_name, ws_away_name, df=df)
    against_totals = wr.compute_against_totals(totals_out)
    all_passes = wr.compute_all_passes(df)
    all_touches = wr.compute_all_touches(df)
    all_carries = wr.compute_all_carries(df)
    player_windows = wr.extract_player_windows(df)
    on_off = wr.compute_on_off(df, player_windows, carries_df)

    # wb_ws (and its Passing sheet) is built further down, AFTER the FotMob
    # section below - the Passing table's own xG Buildup column needs
    # FotMob's shot xG (via combined_shots), so passing_out isn't in its
    # final, Excel/DB-ready shape until that merge happens. totals_out just
    # above intentionally still uses THIS (pre-merge) passing_out - it
    # doesn't need that column and was never asked to show it.

    if fm_json is not None:
        # FotMob data supplied directly (a JSON file saved by hand from the
        # browser - see import_fotmob_json.py) instead of scraped.
        _status("Using supplied FotMob JSON (no FotMob scrape)...")
        fm_match_json, fm_match_id = fm_json, fr.extract_match_id(fm_url.strip())
    else:
        _status("Opening the FotMob match page (a real Chrome window will pop up)...")
        fm_match_json, fm_match_id = fr.scrape_match(fm_url.strip(), out_dir=fm_out_dir)
    fm_home_name, fm_away_name = fr.extract_team_names(fm_match_json)
    referee = fr.extract_referee(fm_match_json)
    # Real kickoff date+time (UK local), not just a date - see save_report_to_db()
    # for why this matters (same-day matches sorting correctly on the Fixtures tab).
    kickoff = fr.extract_kickoff_local_str(fm_match_json)
    # Matchweek/round number - powers the Fixtures tab's matchweek filter.
    matchweek = fr.extract_matchweek(fm_match_json)

    _status("Computing FotMob tables...")
    shots_df = fr.compute_shots(fm_match_json)
    fm_totals_df = fr.compute_totals(fm_match_json, shots_df, fm_home_name, fm_away_name)
    player_xa = fr.extract_player_xa(fm_match_json)
    player_minutes = fr.extract_player_minutes(fm_match_json)
    player_sprints = fr.extract_player_sprints(fm_match_json)
    player_line_breaking_passes = fr.extract_player_line_breaking_passes(fm_match_json)
    player_lineup = fr.extract_player_age_and_start(fm_match_json)
    player_cards = fr.extract_player_cards(fm_match_json)
    player_positions = fr.extract_player_positions(fm_match_json)
    # FotMob's own per-player Non-Penalty xG figure - computed once here and
    # fed into BOTH compute_shot_breakdowns() (its 'By Player' Total xG
    # column) and compute_player_scoring_stats() (its NPxG column), per
    # request, so the Shot Breakdown tab and the Scoring Stats table always
    # show the identical number for the same player/match - see extract_
    # player_npxg()'s own docstring.
    player_npxg = fr.extract_player_npxg(fm_match_json)
    shot_breakdowns = fr.compute_shot_breakdowns(
        shots_df, player_xa, player_minutes, player_sprints, player_line_breaking_passes, player_npxg)
    player_scoring = fr.compute_player_scoring_stats(
        fm_match_json, shots_df, player_xa, player_minutes, player_sprints, player_npxg)
    xg_breakdown = fr.compute_xg_breakdown(shots_df, fm_home_name, fm_away_name)
    player_windows = fr.extract_player_windows(fm_match_json, player_minutes, shots_df)
    plus_minus = fr.compute_plus_minus(shots_df, player_windows, fm_home_name, fm_away_name)
    plus_minus_warning = (
        "Plus Minus is empty - FotMob didn't return any lineup/substitution data for this "
        "match yet."
    ) if player_windows.empty else None

    wb_fm = fr.build_workbook(shots_df, fm_totals_df, fm_home_name, fm_away_name, fm_match_id,
                               shot_breakdowns, xg_breakdown, plus_minus)

    _status("Merging Shot Creating Actions + Shots...")
    combined_shots = cr.compute_combined_shots(sca_out, shots_df)

    # xG Buildup (see whoscored_report.compute_xg_buildup() and
    # combined_report.merge_xg_buildup() docstrings): needs WhoScored's own
    # possession chains (df/sca_out) AND FotMob's shot xG
    # (combined_shots['xG'], already rank-matched/own-goal-excluded above) -
    # appended as the Passing table's own final column, right before
    # wb_ws (the Excel Passing tab) is built, so both it and the DB's
    # ws_passing namespace (which persists passing_out verbatim - see
    # build_db_stats() below) pick this up automatically.
    xg_buildup = wr.compute_xg_buildup(df, sca_out, combined_shots['xG'])
    passing_out = cr.merge_xg_buildup(passing_out, xg_buildup)

    wb_ws = wr.build_workbook(sca_out, team_summary, player_third, passing_out, totals_out,
                               defensive_actions, defensive_action_location, passing_pairs,
                               ws_home_name, ws_away_name, against_totals, shot_pairs, on_off)

    wb = cr.build_combined_workbook(wb_ws, wb_fm, combined_shots, ws_home_name, ws_away_name)
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)

    filename = f"{wr.sanitize_filename(ws_home_name)}_vs_{wr.sanitize_filename(ws_away_name)}_combined.xlsx"

    team_name_mismatch = (
        cr.canonical_team_name(ws_home_name) != cr.canonical_team_name(fm_home_name)
        or cr.canonical_team_name(ws_away_name) != cr.canonical_team_name(fm_away_name)
    )

    return {
        "ws_url": ws_url,
        "fm_url": fm_url,
        "ws_home_name": ws_home_name,
        "ws_away_name": ws_away_name,
        "ws_match_date": ws_match_date,
        "fm_home_name": fm_home_name,
        "fm_away_name": fm_away_name,
        "referee": referee,
        "kickoff": kickoff,
        "matchweek": matchweek,
        "team_name_mismatch": team_name_mismatch,
        "totals_out": totals_out,
        "against_totals": against_totals,
        "team_summary": team_summary,
        "player_third": player_third,
        "passing_out": passing_out,
        "defensive_actions": defensive_actions,
        "defensive_action_location": defensive_action_location,
        "passing_pairs": passing_pairs,
        "shot_pairs": shot_pairs,
        "combined_shots": combined_shots,
        "fm_match_id": fm_match_id,
        "fm_totals_df": fm_totals_df,
        "player_scoring": player_scoring,
        "player_lineup": player_lineup,
        "player_cards": player_cards,
        "player_positions": player_positions,
        "xg_breakdown": xg_breakdown,
        "shot_breakdowns": shot_breakdowns,
        "plus_minus": plus_minus,
        "plus_minus_warning": plus_minus_warning,
        "all_passes": all_passes,
        "all_touches": all_touches,
        "all_carries": all_carries,
        "wb_bytes": buf.getvalue(),
        "filename": filename,
        "n_ws_events": len(df),
        "n_fm_shots": len(shots_df),
    }


def build_db_stats(report):
    """
    Extracts the team_stats/player_stats dicts publish_report() expects out
    of a report dict built by run_combined_report() (or the equivalent
    single-match flow in combined_streamlit_app.py, which now calls this
    same function rather than duplicating it - see that file's "Save to
    Database" handler). Factored out so both the single-match "Save to
    Database" button and the batch runner's "Save all" button build these
    the exact same way.

    TEAM NAME RECONCILIATION (important): FotMob and WhoScored often use a
    different display name for the same club - Ipswich vs Ipswich Town, Man
    Utd vs Manchester United, Spurs vs Tottenham Hotspur, Hull vs Hull City,
    Leeds vs Leeds United, Coventry vs Coventry City, and more (see
    combined_report.TEAM_NAME_ALIASES for the full list). totals_out/
    passing_out/defensive_actions all use WhoScored's own team name (they're
    built from ws_home_name/ws_away_name), but fm_totals_df/plus_minus use
    FotMob's own team name - if that FotMob name is saved as-is, a team's
    FotMob-sourced stats (fm_totals, fm_plus_minus) land under a DIFFERENT
    team_match_stats/player_match_stats row than that same team's
    WhoScored-sourced stats, keyed by whichever name that source happened to
    use. That's not just cosmetic: matches.home_team/away_team (see
    upsert_match()) are always WhoScored's own name, and fetch_fixtures()
    looks up each team's Score/xG in team_match_stats by that exact name -
    so a mismatched name means fm_totals is saved under a row
    fetch_fixtures() never looks at, and the Fixtures tab shows blank Score/
    xG for that match. _to_ws_name() below fixes this at the source: every
    FotMob team name is remapped to whichever of this match's two
    WhoScored team names it canonically matches (via combined_report.
    canonical_team_name() - the exact same alias table already used for the
    Shot Creating Actions merge), so every stat for a team ends up keyed by
    ONE consistent (WhoScored's) name regardless of which source it came
    from. A FotMob name that doesn't canonically match either WhoScored
    name (a genuine, not-yet-aliased mismatch) is kept as its own row rather
    than dropped - better to have it show up on its own than silently lose
    it, and it's an easy fix (add the alias to TEAM_NAME_ALIASES) once
    spotted.

    PLAYER NAME RECONCILIATION (same problem, one level down): WhoScored and
    FotMob can also disagree on how to spell one PLAYER's name - confirmed
    real case, Everton's Vitalii Mykolenko (WhoScored's spelling) vs FotMob's
    'Vitaliy Mykolenko' - see combined_report.PLAYER_NAME_ALIASES. passing_
    out/defensive_actions/player_third all use WhoScored's own player name,
    but plus_minus/player_scoring/player_lineup/player_cards/the Shot
    Breakdown 'By Player' table's Line Breaking Passes column all use
    FotMob's own player name - exactly the same "two different DB rows for
    one real thing" failure mode as the team-name case above, just for
    players: this specific mismatch caused Mykolenko to show 0 Minutes
    Played (and no Goals/Assists/NPxG/etc) everywhere in the app, because
    his real FotMob-sourced numbers were saved under a spelling nothing else
    ever looked up. _to_ws_player_name() below fixes it the same way -
    every FotMob player name is remapped to whichever player name WhoScored
    used for THIS match (collected from passing_out/defensive_actions/
    player_third) it canonically matches (via combined_report.
    canonical_player_name()); one that doesn't match anyone WhoScored's
    matched already (an unknown player, or a genuine not-yet-aliased
    mismatch) is kept as its own row rather than dropped, same fallback as
    the team-name case.
    """
    ws_names = [report.get("ws_home_name"), report.get("ws_away_name")]

    def _to_ws_name(fm_name):
        if not fm_name:
            return fm_name
        for w in ws_names:
            if w and cr.canonical_team_name(w) == cr.canonical_team_name(fm_name):
                return w
        return fm_name

    ws_player_names = set()
    for _df in (report.get("passing_out"), report.get("defensive_actions"), report.get("player_third")):
        if _df is not None and not _df.empty and "player" in _df.columns:
            ws_player_names.update(_df["player"].dropna().unique())

    def _to_ws_player_name(fm_name):
        if not fm_name:
            return fm_name
        target = cr.canonical_player_name(fm_name)
        for w in ws_player_names:
            if cr.canonical_player_name(w) == target:
                return w
        return fm_name

    team_stats = {}
    for _, row in report["totals_out"].iterrows():
        t = row["team"]
        team_stats.setdefault(t, {})["ws_totals"] = row.drop("team").to_dict()
    for _, row in report["fm_totals_df"].iterrows():
        t = _to_ws_name(row["team"])
        team_stats.setdefault(t, {})["fm_totals"] = row.drop("team").to_dict()

    # Fold WhoScored-derived goals into ws_totals so pre-2020-21 matches
    # (WhoScored-only, no fm_totals) still have Goals/Penalties visible to
    # dashboard read functions that need a score.  For combined reports that
    # DO have fm_totals the dashboard already reads Goals from there; these
    # ws_totals fields act purely as a fallback.
    goals_out = report.get("goals_out")
    if goals_out is not None and not goals_out.empty:
        for _, grow in goals_out.iterrows():
            t = grow["team"]
            ws = team_stats.setdefault(t, {}).setdefault("ws_totals", {})
            ws["Goals"] = int(grow.get("Goals", 0)) + int(grow.get("Penalties Scored", 0))
            ws["Penalties Attempted"] = int(grow.get("Penalties Attempted", 0))
            ws["Penalties Scored"] = int(grow.get("Penalties Scored", 0))

    # team_summary (compute_touches()'s team-level table: Total touches,
    # thirds, Attacking Box, Progressive Carries, Carries into Final Third/
    # Box, and their %s) - saved under 'ws_touches' so dashboard_app.py's
    # season Touches tab can read Progressive Carries/Carries into Final
    # Third/Box directly instead of only approximating thirds/box from raw
    # touch (x,y) coordinates (see history_db.fetch_season_touches_totals()'s
    # own docstring for the full story on why this was missing before).
    # .get() with an empty default rather than report["team_summary"], since
    # any OLDER report dict built before this field existed (unlikely at this
    # point, but cheap to guard) shouldn't hard-crash a save over it.
    team_summary = report.get("team_summary")
    if team_summary is not None and not team_summary.empty:
        for _, row in team_summary.iterrows():
            t = row["team"]
            team_stats.setdefault(t, {})["ws_touches"] = row.drop("team").to_dict()

    player_stats = {}
    for _, row in report["passing_out"].iterrows():
        key = (row["team"], row["player"])
        player_stats.setdefault(key, {})["ws_passing"] = row.drop(["team", "player"]).to_dict()
    for _, row in report["defensive_actions"].iterrows():
        key = (row["team"], row["player"])
        player_stats.setdefault(key, {})["ws_defensive"] = row.drop(["team", "player"]).to_dict()
    # defensive_action_location (compute_defensive_action_location()'s per-
    # player, per-pitch-third breakdown) - previously computed and put in
    # the workbook but never actually saved to the database at all, so the
    # match detail view's Defensive Action Locations category (see
    # history_db.fetch_player_defensive_locations()) had nothing to read
    # until this was added.
    defensive_action_location = report.get("defensive_action_location")
    if defensive_action_location is not None and not defensive_action_location.empty:
        for _, row in defensive_action_location.iterrows():
            key = (row["team"], row["player"])
            player_stats.setdefault(key, {})["ws_defensive_locations"] = (
                row.drop(["team", "player"]).to_dict()
            )
    # player_third (compute_touches()'s per-player table) - same 'ws_touches'
    # key as team_summary above (different table, same namespace name - one
    # is per-team, the other per-player, so there's no key collision). This
    # is the ONLY place Passes Received/Progressive Passes Received are
    # tracked at all (team_summary doesn't carry them) - see
    # fetch_season_touches_totals()'s docstring for how these get summed
    # into a team-level season total from here.
    player_third = report.get("player_third")
    if player_third is not None and not player_third.empty:
        for _, row in player_third.iterrows():
            key = (row["team"], row["player"])
            player_stats.setdefault(key, {})["ws_touches"] = row.drop(["team", "player"]).to_dict()
    # WhoScored-derived per-player scoring stats (compute_player_stats()):
    # Minutes Played, Shots, Goals, Assists, Penalties Attempted/Scored,
    # Yellow Cards, Red Cards.  Saved under 'ws_scoring' so the dashboard's
    # General Stats table can fall back to these for pre-2020-21 matches
    # that have no FotMob data (no 'fm_scoring' namespace).
    player_stats_out = report.get("player_stats_out")
    if player_stats_out is not None and not player_stats_out.empty:
        for _, row in player_stats_out.iterrows():
            key = (row["team"], row["player"])
            player_stats.setdefault(key, {})["ws_scoring"] = row.drop(["team", "player"]).to_dict()

    if not report["plus_minus"].empty:
        for _, row in report["plus_minus"].iterrows():
            team = _to_ws_name(row["Team"])
            key = (team, _to_ws_player_name(row["Player"]))
            player_stats.setdefault(key, {})["fm_plus_minus"] = row.drop(["Team", "Player"]).to_dict()

    # compute_player_scoring_stats()'s full per-player table (Minutes
    # Played, Goals, Assists, Shots, NPxG, PS-xG, xA, PK, PK Attempted,
    # Sprints) - saved whole under one 'fm_scoring' namespace so the match
    # detail view's Scoring Stats category (see
    # history_db.fetch_player_scoring_stats()) can read it directly rather
    # than reassembling it from several small namespaces. Team names here
    # are FotMob's own, same as fm_totals_df/plus_minus above, so the same
    # _to_ws_name() reconciliation applies.
    player_scoring = report.get("player_scoring")
    if player_scoring is not None and not player_scoring.empty:
        for _, row in player_scoring.iterrows():
            team = _to_ws_name(row["Team"])
            key = (team, _to_ws_player_name(row["Player"]))
            player_stats.setdefault(key, {})["fm_scoring"] = row.drop(["Team", "Player"]).to_dict()

    # FotMob's per-player Line Breaking Passes total (from the Shot
    # Breakdown tab's 'By Player' table) - its own namespace (rather than
    # folded into fm_scoring above) since it belongs on the Passing
    # category table, not Scoring Stats.
    by_player = (report.get("shot_breakdowns") or {}).get("By Player")
    if by_player is not None and not by_player.empty and "Line Breaking Passes" in by_player.columns:
        for _, row in by_player.dropna(subset=["Line Breaking Passes"]).iterrows():
            team = _to_ws_name(row["Team"])
            key = (team, _to_ws_player_name(row["Player"]))
            player_stats.setdefault(key, {})["fm_line_breaking_passes"] = {
                "Line Breaking Passes": int(row["Line Breaking Passes"])
            }

    # extract_player_age_and_start()'s per-player Age/Started (starting XI
    # vs substitute) for THIS match - its own namespace, 'fm_lineup', read
    # from a different part of FotMob's payload than every other fm_*
    # namespace here (content.lineup rather than content.playerStats - see
    # that function's own docstring). Backs the Team Page's season Scoring
    # Stats table (history_db.fetch_team_season_scoring_stats()) - Age
    # specifically is "age as of this match", not a birthdate, which is why
    # that function picks one match's reading rather than summing/averaging
    # across matches the way every other column there does. Team names here
    # are FotMob's own, same _to_ws_name() reconciliation as fm_scoring.
    player_lineup = report.get("player_lineup")
    if player_lineup is not None and not player_lineup.empty:
        for _, row in player_lineup.iterrows():
            team = _to_ws_name(row["Team"])
            key = (team, _to_ws_player_name(row["Player"]))
            player_stats.setdefault(key, {})["fm_lineup"] = {
                "Age": int(row["Age"]), "Started": bool(row["Started"])
            }

    # extract_player_cards()'s per-player Yellow/Red card counts for THIS
    # match - its own 'fm_cards' namespace, read from yet another different
    # part of FotMob's payload (content.matchFacts.events rather than
    # playerStats or lineup - see that function's own docstring). Backs the
    # Team Page's season General Stats table (history_db.fetch_team_season_
    # scoring_stats()'s Totals block). Only players carded at least once
    # appear in player_cards at all - everyone else simply never gets a
    # 'fm_cards' entry here, which that fetch function's summing loop
    # already treats as 0 (see its own docstring). Team names here are
    # FotMob's own, same _to_ws_name() reconciliation as fm_scoring/
    # fm_lineup above.
    player_cards = report.get("player_cards")
    if player_cards is not None and not player_cards.empty:
        for _, row in player_cards.iterrows():
            team = _to_ws_name(row["Team"])
            key = (team, _to_ws_player_name(row["Player"]))
            player_stats.setdefault(key, {})["fm_cards"] = {
                "Yellow Cards": int(row["Yellow Cards"]), "Red Cards": int(row["Red Cards"])
            }

    # extract_player_positions()'s broad GK/DEF/MID/FWD group for THIS
    # match - its own 'fm_position' namespace, same content.playerStats
    # source as fm_scoring/NPxG above. Only players who actually featured
    # appear here at all (see that function's own docstring on skipping
    # non-playing squad members) - deliberately NOT setdefault-ing a brand
    # new player_stats entry for anyone not already keyed by another
    # namespace, same reasoning. Team names here are FotMob's own, same
    # _to_ws_name() reconciliation as fm_scoring/fm_lineup/fm_cards above.
    player_positions = report.get("player_positions")
    if player_positions is not None and not player_positions.empty:
        for _, row in player_positions.iterrows():
            team = _to_ws_name(row["Team"])
            key = (team, _to_ws_player_name(row["Player"]))
            player_stats.setdefault(key, {})["fm_position"] = {"Position": row["Position"]}

    # ------------------------------------------------------------------
    # POST-PROCESSING: merge split player entries
    # ------------------------------------------------------------------
    # If _to_ws_player_name() failed for a player (returned the raw FotMob
    # name because canonical_player_name() couldn't match it to any
    # WhoScored name), that player's FotMob-sourced namespaces (fm_scoring,
    # fm_lineup, fm_cards, fm_position, etc.) ended up under a DIFFERENT
    # (team, player) key than their WhoScored-sourced namespaces (ws_passing,
    # ws_defensive, ws_touches).  This means one real player has TWO entries
    # in player_stats - one with WhoScored data, one with FotMob data - and
    # they'll be saved as two separate DB rows, causing the season
    # aggregation to either show them twice or (more commonly) show the
    # WhoScored-named entry with no Position/Minutes/Goals and the FotMob-
    # named entry separately.
    #
    # Fix: for every entry that has ONLY FotMob namespaces (no ws_*), look
    # for another entry on the same team that has ONLY WhoScored namespaces
    # (no fm_*) and whose name matches via canonical_player_name().  If
    # found, merge the FotMob data into the WhoScored entry.  This is a
    # second-chance match that catches cases _normalize_name alone can't
    # resolve - e.g. differing transliterations, first-name-only FotMob
    # names, etc.  Exact-match cases (where _to_ws_player_name succeeded)
    # are already merged and won't be touched here.
    _WS_NS_PREFIXES = ("ws_",)
    _FM_NS_PREFIXES = ("fm_",)

    def _has_prefix(namespaces, prefixes):
        return any(ns.startswith(p) for ns in namespaces for p in prefixes)

    def _last_name(name):
        """Extract the last whitespace-delimited token, normalized."""
        parts = cr._normalize_name(name).split()
        return parts[-1] if parts else ""

    # Collect candidates: entries with ONLY FotMob data (no ws_* namespace)
    fm_only_keys = []
    for key, nss in player_stats.items():
        if _has_prefix(nss, _FM_NS_PREFIXES) and not _has_prefix(nss, _WS_NS_PREFIXES):
            fm_only_keys.append(key)

    # Build a lookup of WhoScored-having entries per team for fuzzy matching
    ws_entries_by_team = {}
    for key, nss in player_stats.items():
        if _has_prefix(nss, _WS_NS_PREFIXES):
            ws_entries_by_team.setdefault(key[0], []).append(key)

    merged_keys = []
    for fm_key in fm_only_keys:
        fm_team, fm_player = fm_key
        fm_canonical = cr.canonical_player_name(fm_player)
        match_key = None

        # Pass 1: exact canonical match
        for ws_key in ws_entries_by_team.get(fm_team, []):
            if ws_key == fm_key:
                continue
            if cr.canonical_player_name(ws_key[1]) == fm_canonical:
                match_key = ws_key
                break

        # Pass 2: last-name match (only if exactly ONE WhoScored entry
        # on the same team shares the same last name - avoids ambiguity
        # with common surnames). Catches cases like FotMob using a short
        # name ("Mount") vs WhoScored's full name ("Mason Mount"), or
        # different first-name transliterations with the same surname.
        if match_key is None:
            fm_last = _last_name(fm_player)
            if fm_last:
                candidates = [
                    ws_key for ws_key in ws_entries_by_team.get(fm_team, [])
                    if ws_key != fm_key
                    and _last_name(ws_key[1]) == fm_last
                    # Don't merge into an entry that already has fm_ data
                    # (that one was already matched by _to_ws_player_name)
                    and not _has_prefix(player_stats[ws_key], _FM_NS_PREFIXES)
                ]
                if len(candidates) == 1:
                    match_key = candidates[0]

        if match_key is not None:
            # Merge FotMob namespaces into the WhoScored entry
            for ns, data in player_stats[fm_key].items():
                player_stats[match_key].setdefault(ns, data)
            merged_keys.append(fm_key)
            import logging
            logging.getLogger(__name__).info(
                "Merged split player entry: FotMob '%s' → WhoScored '%s' (team: %s)",
                fm_player, match_key[1], fm_team,
            )

    for key in merged_keys:
        del player_stats[key]

    # ------------------------------------------------------------------
    # SECOND PASS: for entries that are STILL FotMob-only after the merge
    # above (no canonical match found), log a warning so the mismatch is
    # visible and can be fixed by adding to PLAYER_NAME_ALIASES.
    # ------------------------------------------------------------------
    for key, nss in player_stats.items():
        if _has_prefix(nss, _FM_NS_PREFIXES) and not _has_prefix(nss, _WS_NS_PREFIXES):
            import logging
            logging.getLogger(__name__).warning(
                "Unmerged FotMob-only player entry: '%s' (team: %s) - "
                "no matching WhoScored name found. Consider adding to "
                "PLAYER_NAME_ALIASES in combined_report.py.",
                key[1], key[0],
            )

    return team_stats, player_stats


def save_report_to_db(db_url, report, competition, match_date_iso):
    """
    One-call save for a single already-scraped report dict - opens the DB,
    builds team/player stats via build_db_stats(), and publishes everything
    (team stats, player stats, shots, passes) in one transaction via
    history_db.publish_report(). Returns the match_id used (FotMob's own
    numeric id, same convention as combined_streamlit_app.py's existing
    single-match save). Raises on failure - caller decides how to surface
    that (a single st.error for one match, or a row in a batch results
    table for many).

    match_date_iso: caller-supplied fallback date (a date picker's value,
    or the batch runner's target day) - a plain date with no time. This is
    used ONLY if report['kickoff'] (see run_combined_report(), which reads
    it straight off FotMob's own kickoff timestamp) couldn't be extracted.
    When kickoff IS available, it's used instead - it's a full 'YYYY-MM-DD
    HH:MM' string (UK local time), not just a date. That distinction
    matters for the Fixtures tab: several matches saved with the same
    caller-supplied date and no time at all are indistinguishable when
    sorting by Date - kickoff time is what lets same-day matches (a full
    Saturday 3pm slate, say) actually come out in kickoff order.
    """
    match_id = report["fm_match_id"]
    team_stats, player_stats = build_db_stats(report)
    match_date = report.get("kickoff") or match_date_iso

    db = hdb.get_db(db_url)
    try:
        hdb.init_schema(db)
        hdb.publish_report(
            db, match_id=match_id,
            home_team=report["ws_home_name"], away_team=report["ws_away_name"],
            team_stats=team_stats, player_stats=player_stats,
            shots_df=report["combined_shots"],
            passes_df=report["all_passes"],
            touches_df=report["all_touches"],
            carries_df=report.get("all_carries"),
            competition=competition, match_date=match_date,
            ws_events=report["n_ws_events"], fm_shots=report["n_fm_shots"],
            referee=report.get("referee"),
            matchweek=report.get("matchweek"),
            ws_url=report.get("ws_url"),
            fm_url=report.get("fm_url"),
        )
    finally:
        db.close()
    return match_id


# =====================================================================
# SOFASCORE VARIANT - same pipeline, SofaScore instead of FotMob
# =====================================================================

def run_combined_report_sofascore(ws_url, ss_url, status_cb=None):
    """
    Same as run_combined_report() but uses SofaScore instead of FotMob.
    Intended for pre-2020-21 historical matches where FotMob data isn't
    available.

    Returns the same dict shape so build_db_stats() and save_report_to_db()
    work identically (those functions don't care which source the fm_*
    fields came from - the dict keys and DataFrame column names are the
    same either way).

    Missing data (sprints, line-breaking passes) is handled gracefully:
    empty DataFrames are returned, which flow through the rest of the
    pipeline as zero-filled columns.
    """
    import sofascore_report as sr

    def _status(msg):
        if status_cb:
            status_cb(msg)

    # ---- WhoScored ----
    _status(f"Scraping WhoScored: {ws_url.strip()}")
    df, match_info = wr.scrape_match(ws_url.strip())
    ws_home_name = match_info.get("home_name")
    ws_away_name = match_info.get("away_name")
    ws_match_json = match_info.get("match_json")
    ws_match_date = match_info.get("match_date")

    _status(f"WhoScored returned: {ws_home_name} vs {ws_away_name} ({ws_match_date or 'no date'})")
    _status("Computing WhoScored tables...")
    _, player_totals, team_totals, progressive_received = wr.compute_progressive_passes(df)
    passes_received = wr.compute_passes_received(df)
    passing_pairs = wr.compute_passing_pairs(df)
    team_carries, player_carries, carries_df = wr.compute_carries(df)
    sca_out = wr.compute_sca(df)
    shot_pairs = wr.compute_shot_pairs(sca_out)
    xt_received = wr.compute_xt_received(df)
    team_summary, player_third = wr.compute_touches(df, team_carries, player_carries,
                                                      passes_received, progressive_received,
                                                      xt_received=xt_received)
    passing_out = wr.compute_passing(df, player_totals, sca_out)
    chains_df, team_sequences = wr.compute_sequences(df)
    field_tilt = wr.compute_field_tilt(team_summary)
    ppda = wr.compute_ppda(df)
    defensive_stats = wr.compute_defensive_stats(df, match_json=ws_match_json)
    defensive_actions = wr.compute_defensive_actions(df)
    defensive_action_location = wr.compute_defensive_action_location(df)
    corners = wr.compute_corners(df)
    totals_out = wr.compute_totals(team_summary, team_totals, passing_out, sca_out,
                                    chains_df, team_sequences, field_tilt, ppda,
                                    defensive_stats, corners, ws_home_name, ws_away_name, df=df)
    against_totals = wr.compute_against_totals(totals_out)
    all_passes = wr.compute_all_passes(df)
    all_touches = wr.compute_all_touches(df)
    all_carries = wr.compute_all_carries(df)
    player_windows_ws = wr.extract_player_windows(df)
    on_off = wr.compute_on_off(df, player_windows_ws, carries_df)

    # ---- SofaScore ----
    _status("Opening the SofaScore match page (a real Chrome window will pop up)...")
    ss_match_data, ss_match_id = sr.scrape_match(ss_url.strip())
    ss_home_name, ss_away_name = sr.extract_team_names(ss_match_data)
    referee = sr.extract_referee(ss_match_data)
    kickoff = sr.extract_kickoff_local_str(ss_match_data)
    matchweek = sr.extract_matchweek(ss_match_data)

    _status("Computing SofaScore tables...")
    shots_df = sr.compute_shots(ss_match_data)
    fm_totals_df = sr.compute_totals(ss_match_data, shots_df, ss_home_name, ss_away_name)
    player_xa = sr.extract_player_xa(ss_match_data)
    player_minutes = sr.extract_player_minutes(ss_match_data)
    player_sprints = sr.extract_player_sprints(ss_match_data)          # always empty
    player_line_breaking_passes = sr.extract_player_line_breaking_passes(ss_match_data)  # always empty
    player_lineup = sr.extract_player_age_and_start(ss_match_data)
    player_cards = sr.extract_player_cards(ss_match_data)
    player_positions = sr.extract_player_positions(ss_match_data)
    player_npxg = sr.extract_player_npxg(ss_match_data)
    shot_breakdowns = sr.compute_shot_breakdowns(
        shots_df, player_xa, player_minutes, player_sprints, player_line_breaking_passes, player_npxg)
    player_scoring = sr.compute_player_scoring_stats(
        ss_match_data, shots_df, player_xa, player_minutes, player_sprints, player_npxg)
    xg_breakdown = sr.compute_xg_breakdown(shots_df, ss_home_name, ss_away_name)
    player_windows = sr.extract_player_windows(ss_match_data, player_minutes, shots_df)
    plus_minus = sr.compute_plus_minus(shots_df, player_windows, ss_home_name, ss_away_name)
    plus_minus_warning = (
        "Plus Minus is empty - SofaScore didn't return any lineup/substitution data for this "
        "match."
    ) if player_windows.empty else None

    wb_fm = sr.build_workbook(shots_df, fm_totals_df, ss_home_name, ss_away_name, ss_match_id,
                               shot_breakdowns, xg_breakdown, plus_minus)

    # ---- Merge ----
    _status("Merging Shot Creating Actions + Shots...")
    combined_shots = cr.compute_combined_shots(sca_out, shots_df)

    xg_buildup = wr.compute_xg_buildup(df, sca_out, combined_shots['xG'])
    passing_out = cr.merge_xg_buildup(passing_out, xg_buildup)

    wb_ws = wr.build_workbook(sca_out, team_summary, player_third, passing_out, totals_out,
                               defensive_actions, defensive_action_location, passing_pairs,
                               ws_home_name, ws_away_name, against_totals, shot_pairs, on_off)

    wb = cr.build_combined_workbook(wb_ws, wb_fm, combined_shots, ws_home_name, ws_away_name)
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)

    filename = f"{wr.sanitize_filename(ws_home_name)}_vs_{wr.sanitize_filename(ws_away_name)}_combined.xlsx"

    team_name_mismatch = (
        cr.canonical_team_name(ws_home_name) != cr.canonical_team_name(ss_home_name)
        or cr.canonical_team_name(ws_away_name) != cr.canonical_team_name(ss_away_name)
    )

    return {
        "ws_url": ws_url,
        "fm_url": ss_url,              # stored in the same field for DB compatibility
        "ws_home_name": ws_home_name,
        "ws_away_name": ws_away_name,
        "ws_match_date": ws_match_date,
        "fm_home_name": ss_home_name,   # same key names for build_db_stats() compat
        "fm_away_name": ss_away_name,
        "referee": referee,
        "kickoff": kickoff,
        "matchweek": matchweek,
        "team_name_mismatch": team_name_mismatch,
        "totals_out": totals_out,
        "against_totals": against_totals,
        "team_summary": team_summary,
        "player_third": player_third,
        "passing_out": passing_out,
        "defensive_actions": defensive_actions,
        "defensive_action_location": defensive_action_location,
        "passing_pairs": passing_pairs,
        "shot_pairs": shot_pairs,
        "combined_shots": combined_shots,
        "fm_match_id": ss_match_id,     # same key for DB compat
        "fm_totals_df": fm_totals_df,
        "player_scoring": player_scoring,
        "player_lineup": player_lineup,
        "player_cards": player_cards,
        "player_positions": player_positions,
        "xg_breakdown": xg_breakdown,
        "shot_breakdowns": shot_breakdowns,
        "plus_minus": plus_minus,
        "plus_minus_warning": plus_minus_warning,
        "all_passes": all_passes,
        "all_touches": all_touches,
        "all_carries": all_carries,
        "wb_bytes": buf.getvalue(),
        "filename": filename,
        "n_ws_events": len(df),
        "n_fm_shots": len(shots_df),
    }
