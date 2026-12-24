"""
Combined WhoScored + FotMob Match Report
==========================================

Merges the two independently-scraped reports (whoscored_report.py and
fotmob_report.py) for the SAME match into one workbook: every tab from
each source is kept exactly as that source's own build_workbook() already
produces it, EXCEPT each source's own "Notes" tab - those are dropped
entirely (along with this module's own former "Notes" tab), by request;
none of "WS - Notes" / "FM - Notes" / "Notes" appear in this workbook.
Totals is the only remaining name that collides between the sources, so
it's the only tab still prefixed ("WS - " / "FM - "); every other tab
keeps its own plain name - see build_combined_workbook() below.

The one genuinely new thing here is the "Shot Creating Actions" tab -
WhoScored's own shot-creating-actions table (Player, Distance, Body Part,
SCA1/SCA2) with FotMob's own Minute/Added Time plus its shot-quality fields
(xG, PSxG, Outcome, Situation) attached to each row - see
compute_combined_shots() for the matching logic and its limitations. Split
into two tables (one per team), each followed by a small "Top 3 Shots by
xG" mini table for that team - see build_combined_workbook() below.

This module has no scraping of its own - combined_streamlit_app.py drives
whoscored_report.py and fotmob_report.py's own scrape/compute/build_workbook
functions directly, then hands the two resulting Workbook objects (plus the
combined shots table) to build_combined_workbook() here.
"""

import re
import unicodedata
from copy import copy

import pandas as pd
from openpyxl import Workbook

import whoscored_report as wr

# FotMob's "Hit Post" outcome is relabeled "Woodwork" in the combined Shot
# Creating Actions tab specifically (per request) - this does NOT change
# fotmob_report.py's own Shots/Shot Breakdown/Totals tabs, which keep
# FotMob's original "Hit Post" wording untouched.
OUTCOME_RELABEL = {'Hit Post': 'Woodwork'}

COMBINED_SHOTS_COLUMNS = [
    'Minute', 'Added Time', 'Player', 'Team', 'xG', 'PSxG', 'Outcome', 'Distance (yd)',
    'Body Part', 'Situation', 'SCA1_Player', 'SCA1_Action', 'SCA2_Player', 'SCA2_Action',
    'On Target', 'X', 'Y',
]

# WhoScored and FotMob don't always use the same name for the same club
# (e.g. one may say "Man Utd", the other "Manchester United"; "Spurs" vs
# "Tottenham Hotspur") - plain accent/case normalization alone can't catch
# that, so this maps known alternate/short forms to one canonical name.
# Every value in this dict is a list of alternates for that canonical name -
# add more entries here if a new club turns up with a mismatch between the
# two sites; it's a plain dict, no other code needs to change.
TEAM_NAME_ALIASES = {
    'Manchester United': ['Man Utd', 'Man United', 'Man Utd.', 'Man U'],
    'Manchester City': ['Man City', 'Man City.'],
    'Tottenham Hotspur': ['Spurs', 'Tottenham'],
    'Newcastle United': ['Newcastle'],
    'Wolverhampton Wanderers': ['Wolves', 'Wolverhampton'],
    'Brighton & Hove Albion': ['Brighton', 'Brighton and Hove Albion', 'Brighton Hove Albion'],
    'West Ham United': ['West Ham'],
    'Nottingham Forest': ["Nott'm Forest", 'Notts Forest', 'Forest'],
    'Leicester City': ['Leicester'],
    'AFC Bournemouth': ['Bournemouth'],
    'Sheffield United': ['Sheffield Utd', 'Sheff Utd', 'Sheff United'],
    'West Bromwich Albion': ['West Brom', 'WBA'],
    'Leeds United': ['Leeds'],
    'Cardiff City': ['Cardiff'],
    'Norwich City': ['Norwich'],
    'Stoke City': ['Stoke'],
    'Swansea City': ['Swansea'],
    'Huddersfield Town': ['Huddersfield'],
    'Queens Park Rangers': ['QPR'],
    'Blackburn Rovers': ['Blackburn'],
    'Preston North End': ['Preston'],
    'Ipswich Town': ['Ipswich'],
    'Crystal Palace': ['Palace'],
    'Aston Villa': ['Villa'],
    'Southampton': ['Saints'],
    'Luton Town': ['Luton'],
    'Hull City': ['Hull'],
    'Coventry City': ['Coventry'],
    # European competition clubs - added once a real mismatch actually
    # turned up (Champions League matches split into two team_match_stats
    # rows - see the Sep 2026 Atletico/Sporting League Table bug), same as
    # every entry above. Add more here as new clashes surface.
    'Atletico Madrid': ['Atletico', 'Atlético Madrid', 'Atleti', 'Atléti'],
    'Sporting CP': ['Sporting', 'Sporting Lisbon', 'Sporting Clube de Portugal'],
    'FC Porto': ['Porto'],
    # PSG vs Slovan Bratislava / Stuttgart vs Viking (Sep 2026 Champions
    # League matches) - WhoScored's short names ('PSG', 'Stuttgart', both
    # the canonical spelling stored on matches.home_team/away_team) vs
    # FotMob's fuller ones, confirmed via a live team_match_stats query
    # showing 3 rows instead of 2 for each match (fm_totals split off
    # under its own row) - this is what blanked Score/xG on the Fixtures
    # tab for both matches (fetch_fixtures() only ever looks up the
    # WhoScored spelling). Viking itself already matched correctly (its
    # own row wasn't split) - only Stuttgart's mismatch needed fixing for
    # that match's Score to reappear.
    'PSG': ['Paris Saint-Germain'],
    'Stuttgart': ['VfB Stuttgart'],
    # Bayern vs Bodo/Glimt (Sep 2026 Champions League match) - same fix,
    # two separate mismatches in the same match. WhoScored's short 'Bayern'
    # vs FotMob's fuller 'Bayern München' (same pattern as PSG/Stuttgart
    # above); WhoScored's ASCII-transliterated 'Bodoe/Glimt' vs FotMob's
    # real Norwegian spelling 'Bodø/Glimt' (same pattern as the Rahman
    # Dasdamirov player-name mismatch - see PLAYER_NAME_ALIASES below, 'ø'
    # doesn't decompose via Unicode NFKD the way e.g. 'é' does, so
    # _normalize_name() alone can't fix it). Confirmed via a live
    # team_match_stats query showing 4 rows instead of 2 for this match.
    'Bayern': ['Bayern München'],
    'Bodoe/Glimt': ['Bodø/Glimt'],
    # PSV vs Shakhtar (Sep 2026 Champions League match) - same fix again.
    # WhoScored's short 'Shakhtar' vs FotMob's fuller 'Shakhtar Donetsk'
    # (same pattern as Stuttgart/Bayern above) - confirmed via a live
    # team_match_stats query showing 3 rows instead of 2 for this match:
    # PSV's own row already matched fine (both sources say 'PSV Eindhoven'),
    # but Shakhtar's fm_totals (including the real Total xG, 0.62) landed
    # under its own separate 'Shakhtar Donetsk' row instead of merging into
    # the 'Shakhtar' row fetch_fixtures() actually reads - which is what
    # blanked Shakhtar's xG on the Fixtures tab.
    'Shakhtar': ['Shakhtar Donetsk'],
    # Como vs RBL (Sep 2026 European match) - same fix again. WhoScored's
    # abbreviated 'RBL' vs FotMob's fuller 'RB Leipzig' (same pattern as
    # every entry above) - confirmed via a live team_match_stats query
    # showing 3 rows instead of 2 for this match: Como's own row already
    # matched fine, but RBL's fm_totals (including the real Total xG, 1.36)
    # landed under its own separate 'RB Leipzig' row instead of merging
    # into the 'RBL' row fetch_fixtures() actually reads.
    'RBL': ['RB Leipzig'],
}


def _normalize_name(name):
    """
    Strip accents/diacritics/punctuation and normalize case/whitespace -
    the first step of matching a name ACROSS WhoScored and FotMob (see
    canonical_team_name() below, which layers TEAM_NAME_ALIASES on top of this
    for the cases plain normalization can't fix, like "Spurs" vs
    "Tottenham Hotspur"). Never used for anything displayed.
    """
    if not isinstance(name, str):
        return ''
    nfkd = unicodedata.normalize('NFKD', name)
    ascii_name = ''.join(c for c in nfkd if not unicodedata.combining(c))
    ascii_name = re.sub(r'[^a-zA-Z0-9]+', ' ', ascii_name)
    return ' '.join(ascii_name.lower().split())


# Built once at import time: every canonical name AND every one of its
# aliases (all run through _normalize_name) point to the same normalized
# canonical name, so canonical_team_name() below is a single dict lookup.
_TEAM_CANONICAL_LOOKUP = {}
for _canonical, _aliases in TEAM_NAME_ALIASES.items():
    _canon_norm = _normalize_name(_canonical)
    _TEAM_CANONICAL_LOOKUP[_canon_norm] = _canon_norm
    for _alias in _aliases:
        _TEAM_CANONICAL_LOOKUP[_normalize_name(_alias)] = _canon_norm


def canonical_team_name(name):
    """
    Canonicalize a team name for cross-source matching in
    compute_combined_shots() - looks the normalized name up in
    TEAM_NAME_ALIASES; if it's not a known alias, falls back to the plain
    normalized name as-is (so two sources that already agree on a team's
    name still match normally, with no alias table entry needed).
    """
    norm = _normalize_name(name)
    return _TEAM_CANONICAL_LOOKUP.get(norm, norm)


# Same idea as TEAM_NAME_ALIASES, but for PLAYER names - WhoScored and
# FotMob sometimes transliterate a name from a non-Latin script (Cyrillic,
# Arabic, etc.) slightly differently. Confirmed real case: Everton's
# Vitalii Mykolenko - WhoScored spells it 'Vitalii Mykolenko', FotMob spells
# it 'Vitaliy Mykolenko'. _normalize_name() alone can't fix this (both
# spellings are already plain ASCII, just a different letter), so this
# needs an explicit alias exactly like TEAM_NAME_ALIASES - add more entries
# here (keyed by WhoScored's own spelling, the project's canonical player
# name - see batch_lib.build_db_stats()'s own docstring on why) as new
# mismatches turn up. Every FotMob-sourced player_match_stats row
# (fm_scoring/fm_plus_minus/fm_lineup/fm_cards/fm_line_breaking_passes) is
# reconciled through this before being saved - without it, the same real
# player ends up split across two different-spelled DB rows: one holding
# their WhoScored-sourced stats (Possession/Passing/Defensive), the other
# holding their FotMob-sourced stats (Minutes Played/Goals/NPxG/etc) - which
# is exactly what caused Mykolenko to show 0 Minutes Played everywhere:
# his real 90-minute figure was saved under the OTHER spelling entirely.
PLAYER_NAME_ALIASES = {
    'Vitalii Mykolenko': ['Vitaliy Mykolenko'],
    # Sabah FK's Rahman Dasdamirov (Man Utd vs Sabah, Sep 2026 Champions
    # League match) - WhoScored spells it plain-ASCII 'Rahman Dasdamirov',
    # FotMob keeps the real Azerbaijani diacritics 'Rəhman Daşdəmirov'.
    # _normalize_name()'s accent-stripping (built on Unicode NFKD
    # decomposition) can't fix this one the way it fixes e.g. 'é' -> 'e' -
    # Azerbaijani 'ə' is its own letter, not a decomposable accented 'a'/
    # 'e', so it survives normalization unchanged and never matches the
    # plain 'a'/'e' WhoScored used. Confirmed via a live player_match_stats
    # query showing both spellings saved as two separate rows for this
    # match, one holding fm_scoring/fm_position, the other not - the exact
    # same split-row failure mode as the Mykolenko case above.
    'Rahman Dasdamirov': ['Rəhman Daşdəmirov'],
    # Same match, another split player - WhoScored's own name is the fuller
    # 'Júnior Almeida' (its player_match_stats row had no fm_scoring/
    # fm_position at all, confirming it's the WhoScored-sourced row),
    # FotMob shortens it to just 'Almeida' (confirmed by user as the same
    # real person).
    'Júnior Almeida': ['Almeida'],
}


_PLAYER_CANONICAL_LOOKUP = {}
for _canonical, _aliases in PLAYER_NAME_ALIASES.items():
    _canon_norm = _normalize_name(_canonical)
    _PLAYER_CANONICAL_LOOKUP[_canon_norm] = _canon_norm
    for _alias in _aliases:
        _PLAYER_CANONICAL_LOOKUP[_normalize_name(_alias)] = _canon_norm


def canonical_player_name(name):
    """
    Canonicalize a player name for cross-source matching - same convention
    as canonical_team_name() above, just backed by PLAYER_NAME_ALIASES
    instead of TEAM_NAME_ALIASES. Used by batch_lib.build_db_stats() to
    reconcile FotMob's per-player namespaces onto whichever WhoScored
    player name they belong to before saving, so one real player's stats
    from both sources land under a single DB row instead of two.
    """
    norm = _normalize_name(name)
    return _PLAYER_CANONICAL_LOOKUP.get(norm, norm)


def compute_combined_shots(sca_out, fm_shots_df):
    """
    Shot Creating Actions tab (combined report): one row per shot, using
    WhoScored's own shot list (sca_out, from whoscored_report.compute_sca -
    already excludes own goals) as the spine for Player/Team/Distance/Body
    Part/SCA1/SCA2, with FotMob's own Minute/Added Time and shot-quality
    fields (xG, PSxG/xGOT, Outcome, Situation) attached to each row.

    WhoScored and FotMob share no common shot ID, so shots are matched by
    TEAM, then paired up in strict CHRONOLOGICAL ORDER within that team -
    a team's 1st shot of the match on WhoScored is matched to that same
    team's 1st shot on FotMob, 2nd to 2nd, and so on (WhoScored's own
    'minute' and FotMob's Minute+Added Time are each used only to sort
    that source's own shots into order, not to match across sources
    directly - the two sites don't always log stoppage-time minutes
    identically, so matching on relative order within the team is more
    reliable than matching on the minute value itself). This assumes both
    sources recorded the same NUMBER of shots for that team - if one side
    has more (a scrape gap, most likely), the extra shot(s) at the end of
    that team's list are left with blank FotMob fields, since there's no
    way to tell which specific shot is the unmatched one from timing alone.

    An own goal is explicitly dropped from fm_shots_df before this rank-
    matching (see below) - sca_out (the WhoScored side) already excludes
    own goals entirely (whoscored_report.compute_sca()'s own own_goal_mask/
    is_own_goal() check), but FotMob's shotmap attributes an own goal to
    the TEAM OF THE PLAYER WHO DEFLECTED IT, not the team that benefited
    (confirmed on a real match, Fulham 1-1 Man Utd 2026-09-20: Lisandro
    Martinez's 63' own goal appears under Man Utd's own shots, Outcome=
    'Own Goal' - see fotmob_report.compute_shots()). Left in, that's one
    MORE shot on FotMob's side than WhoScored's for that team, which
    shifts every later shot's rank by one and silently attaches the WRONG
    Situation/xG/Outcome to every shot after it for the rest of the match
    - confirmed as the exact cause of that match's Bryan Mbeumo (78')/
    Lisandro Martinez (81') shots showing each other's Situation.

    Minute/Added Time in the output are FotMob's own fields (not
    WhoScored's minute) - once matched, FotMob's own stoppage-time
    bookkeeping is used for both columns.

    Outcome: FotMob's 'Hit Post' is relabeled 'Woodwork' in this column.
    """
    if sca_out is None or sca_out.empty:
        return pd.DataFrame(columns=COMBINED_SHOTS_COLUMNS)

    ws = sca_out.copy().reset_index(drop=True)
    ws['_norm_team'] = ws['team'].apply(canonical_team_name)
    ws['_orig_order'] = range(len(ws))

    # Drop WhoScored's own Situation column (added for the standalone SCA
    # tab) before merging - the combined output uses FotMob's Situation
    # field instead, and keeping both would cause pandas to suffix them
    # (Situation_x / Situation_y) breaking the downstream column lookup.
    if 'Situation' in ws.columns:
        ws = ws.drop(columns=['Situation'])
    ws_sorted = ws.sort_values(['_norm_team', 'minute']).copy()
    ws_sorted['_rank_in_team'] = ws_sorted.groupby('_norm_team').cumcount()

    fm_cols = ['_norm_team', '_rank_in_team', 'Minute', 'Added Time', 'xG', 'xGOT', 'Outcome', 'Situation']
    if fm_shots_df is not None and not fm_shots_df.empty:
        fm = fm_shots_df.copy()
        # Drop own goals before ranking - see this function's own docstring
        # for why (sca_out already has none, so leaving FotMob's own-goal
        # row in would shift every later rank-matched shot by one).
        fm = fm[fm['Outcome'] != 'Own Goal']
        fm['_norm_team'] = fm['Team'].apply(canonical_team_name)
        fm['_effective_minute'] = fm['Minute'].fillna(0) + fm['Added Time'].fillna(0)
        fm = fm.sort_values(['_norm_team', '_effective_minute']).copy()
        fm['_rank_in_team'] = fm.groupby('_norm_team').cumcount()
        # Carry FotMob's shot coordinates and on-target flag through the
        # merge (if present) — these are FotMob-only columns that the
        # WhoScored side doesn't have, so they ride along on the left merge
        # without naming collisions.
        _fm_merge_cols = fm_cols[:]
        for _opt_col in ('On Target', 'X', 'Y'):
            if _opt_col in fm.columns:
                _fm_merge_cols.append(_opt_col)
        fm_for_merge = fm[_fm_merge_cols]
    else:
        fm_for_merge = pd.DataFrame(columns=fm_cols)

    merged = ws_sorted.merge(fm_for_merge, on=['_norm_team', '_rank_in_team'], how='left')
    merged = merged.sort_values('_orig_order').reset_index(drop=True)
    merged['Outcome'] = merged['Outcome'].apply(lambda o: OUTCOME_RELABEL.get(o, o))

    out = pd.DataFrame({
        'Minute': merged['Minute'],
        'Added Time': merged['Added Time'],
        'Player': merged['player'],
        'Team': merged['team'],
        'xG': merged['xG'],
        'PSxG': merged['xGOT'],
        'Outcome': merged['Outcome'],
        'Distance (yd)': merged['shot_distance_yd'],
        'Body Part': merged['bodyPart'],
        'Situation': merged['Situation'],
        'SCA1_Player': merged['sca1_player'],
        'SCA1_Action': merged['sca1_action'],
        'SCA2_Player': merged['sca2_player'],
        'SCA2_Action': merged['sca2_action'],
        'On Target': merged['On Target'] if 'On Target' in merged.columns else None,
        'X': merged['X'] if 'X' in merged.columns else None,
        'Y': merged['Y'] if 'Y' in merged.columns else None,
    })
    return out[COMBINED_SHOTS_COLUMNS]


def compute_xg_buildup(ws_df, sca_out, fm_shots_df):
    """
    xGBuildup per player for a single match, combining WhoScored's
    possession chains with each shot's FotMob xG value. This is the one
    place both sources mix for this feature:

    - The possession chains and the on-ball touches come from WhoScored
      (whoscored_report._assign_possession_ids(), the same windowed chain
      algorithm behind the Possession Sequences tab).
    - Each shot's xG comes from FotMob, via this module's OWN
      compute_combined_shots() above - reused rather than re-matched, so
      the own-goal exclusion and team-rank shot pairing (see that
      function's docstring) only has to be gotten right in one place.

    See whoscored_report.compute_xg_buildup() for the actual crediting
    definition (every touch in a possession that produces a shot gets that
    shot's full xG, minus the shot itself and the single action
    immediately before it).

    sca_out must be compute_sca()'s FULL-MATCH output (minute_min/
    minute_max left as None) - a windowed sca_out would misalign both
    against fm_shots_df's rank-matching and against ws_df's own possession
    assignment.
    """
    combined = compute_combined_shots(sca_out, fm_shots_df)
    # compute_combined_shots() preserves sca_out's row order/count exactly
    # (own goals already excluded from both sides before matching, and its
    # own final sort restores '_orig_order') - so combined['xG'] lines up
    # 1:1, position for position, with sca_out's own rows.
    shot_xg = combined['xG'].tolist()
    return wr.compute_xg_buildup(ws_df, sca_out, shot_xg)


def merge_xg_buildup(passing_out, xg_buildup):
    """
    Attaches 'xG Buildup' (from compute_xg_buildup() above) onto
    whoscored_report.compute_passing()'s own output, as its final column -
    used by both batch_lib.run_combined_report() and combined_streamlit_
    app.py's equivalent single-match flow, so the Passing tab/table always
    gets this column the same way regardless of which flow built the
    report, and so the Excel Passing tab + the DB's ws_passing namespace
    (which simply persists every column of passing_out verbatim - see
    batch_lib.build_db_stats()) both pick it up with no further changes of
    their own.

    Both frames key on WhoScored's own 'team'/'player' columns (passing_out
    from _classify_passes(df)'s own playerName/team; xg_buildup from the
    same underlying df) - this is a same-source merge, not a cross-source
    (WhoScored<->FotMob) one, so none of this project's existing team/
    player name-alias handling is needed here.

    A player with passes but no qualifying possession involvement in any
    matched shot (e.g. they were subbed off before their team ever had a
    shot, every shot their team had went unmatched against FotMob, or
    their only touches were the shot/assist events themselves) gets 0, not
    a blank cell - same "0 means confirmed zero" convention as every other
    column on this table.
    """
    out = passing_out.merge(
        xg_buildup[['team', 'player', 'xG Buildup']],
        on=['team', 'player'], how='left',
    )
    out['xG Buildup'] = out['xG Buildup'].fillna(0.0)
    return out


def _copy_sheet(src_ws, dst_wb, new_title):
    """
    Copy a worksheet's values, styles, column widths, and freeze panes into
    a new sheet - possibly in a different Workbook. openpyxl's own
    Workbook.copy_worksheet() only works WITHIN the same workbook, so this
    fills that gap, letting build_combined_workbook() below reuse each
    source report's own already-built Workbook wholesale rather than
    re-implementing every tab's writing logic a second time.
    """
    dst_ws = dst_wb.create_sheet(new_title)
    for row in src_ws.iter_rows():
        for cell in row:
            new_cell = dst_ws.cell(row=cell.row, column=cell.column, value=cell.value)
            if cell.has_style:
                new_cell.font = copy(cell.font)
                new_cell.fill = copy(cell.fill)
                new_cell.alignment = copy(cell.alignment)
                new_cell.border = copy(cell.border)
                new_cell.number_format = cell.number_format
    for col_letter, dim in src_ws.column_dimensions.items():
        if dim.width:
            dst_ws.column_dimensions[col_letter].width = dim.width
    if src_ws.freeze_panes:
        dst_ws.freeze_panes = src_ws.freeze_panes
    for merged_range in src_ws.merged_cells.ranges:
        dst_ws.merge_cells(str(merged_range))
    return dst_ws


def build_combined_workbook(wb_ws, wb_fm, combined_shots, home_name=None, away_name=None):
    """
    Assembles the combined workbook from two ALREADY-BUILT standalone
    workbooks (whoscored_report.build_workbook() / fotmob_report.
    build_workbook()) plus the new merged shots table. Every sheet from
    each source is copied over wholesale, EXCEPT: WhoScored's own
    "Shot Creating Actions" sheet and FotMob's own "Shots" sheet, which are
    dropped entirely since they're replaced by the single new merged
    "Shot Creating Actions" tab built here instead; and both sources' own
    "Notes" sheets, along with the combined report's own former "Notes"
    tab, which are dropped entirely and not rebuilt here - none of the
    three ("WS - Notes", "FM - Notes", "Notes") are included in this
    workbook, by request. Totals is the only remaining name that collides
    between the sources, so it's the only tab still prefixed "WS - " /
    "FM - "; every other tab keeps its own plain name.

    home_name/away_name (WhoScored's own team names, matching the Team
    values already on combined_shots - see compute_combined_shots) control
    which team's table is written first; if not supplied, teams are ordered
    alphabetically. The merged Shot Creating Actions tab is split into two
    tables, one per team, and each team's table is followed - two blank
    rows down - by a small "Top 3 Shots by xG" table (Minute, Player, xG)
    for that team, before moving on to the next team's section. Penalties
    (Situation == 'Penalty') are excluded from that mini table specifically -
    a penalty's xG is a fixed, known value rather than a reflection of shot
    quality, so it would otherwise crowd out more meaningful entries. The
    main per-team Shot Creating Actions table above it still includes
    penalties untouched.
    """
    wb = Workbook()
    wb.remove(wb.active)

    ws_prefixed_titles = {'Totals'}

    for title in wb_ws.sheetnames:
        if title == 'Notes':
            continue  # Notes tabs are dropped entirely from the combined report
        if title == 'Shot Creating Actions':
            # Replaced by the new merged tab, inserted right here so it
            # keeps the same relative position it held in the standalone
            # WhoScored workbook, rather than landing after every other
            # WS tab.
            ws = wb.create_sheet('Shot Creating Actions')
            teams_for_sca = ([t for t in [home_name, away_name] if t is not None]
                              or sorted(combined_shots['Team'].dropna().unique()))
            row = 1
            for t in teams_for_sca:
                t_shots = combined_shots[combined_shots['Team'] == t].drop(columns=['Team', 'On Target', 'X', 'Y'], errors='ignore').reset_index(drop=True)
                row = wr.write_table(ws, t_shots, start_row=row, title=f'{t} - Shot Creating Actions') + 3

                top3 = (t_shots[t_shots['Situation'] != 'Penalty'][['Minute', 'Player', 'xG']]
                        .dropna(subset=['xG'])
                        .sort_values('xG', ascending=False)
                        .head(3)
                        .reset_index(drop=True))
                row = wr.write_table(ws, top3, start_row=row, title=f'{t} - Top 3 Shots by xG') + 3
            wr.autosize(ws)
            ws.freeze_panes = 'A2'
            continue
        new_title = (f'WS - {title}' if title in ws_prefixed_titles else title)[:31]
        _copy_sheet(wb_ws[title], wb, new_title)

    for title in wb_fm.sheetnames:
        if title in ('Shots', 'Notes'):
            continue  # Shots is replaced by the new merged tab above; Notes tabs are dropped entirely
        new_title = (f'FM - {title}' if title in ws_prefixed_titles else title)[:31]
        _copy_sheet(wb_fm[title], wb, new_title)

    return wb
