"""
batch_run_app.py
==================
Run a whole weekend's worth of Premier League matches in one sitting,
instead of pasting each match's WhoScored + FotMob URLs into
combined_streamlit_app.py one at a time.

Local use:
    pip install streamlit pandas matplotlib openpyxl
    streamlit run batch_run_app.py

HOW IT WORKS (five steps, top to bottom on the page)
-----------------------------------------------------
1. Build a match list - either auto-detected from a WhoScored fixtures page
   (wr.get_fixture_urls()) or pasted in by hand (or both, combined).
2. Review each match, let it try to auto-find the matching FotMob URL
   (fr.find_fotmob_match_url()), and fix up anything wrong by hand -
   nothing here is locked to the auto-detected guess. This step also checks
   the database for matches you've already saved (batch_lib.
   find_existing_match()) and unchecks their "Run" box by default, so
   re-running this app over a weekend you already processed doesn't
   silently re-scrape (and re-hit WhoScored/FotMob for) matches you already
   have - check the box yourself if you deliberately want to re-scrape one
   (e.g. after a stat-calculation fix).
3. Set a random min/max delay range and click "Run batch" - it scrapes each
   match one after another (same real, non-headless Chrome requirement as
   the single-match app), sleeping a random number of seconds between
   matches so requests aren't sent in one tight burst.
4. Review every match's results (scores, warnings, a per-match workbook
   download) before anything touches the database.
5. Click "Save all successful matches to the database" once you're happy
   with what came back.

WHY THIS IS DIFFERENT FROM "FULL AUTOMATION" (see project chat history for
the earlier feasibility discussion)
-----------------------------------------------------------------------------
This still requires you to be at your computer, click "Run batch" yourself,
and watch real (non-headless) Chrome windows open and close - nothing runs
on a schedule while you're away. That keeps the traffic pattern close to
what manual, one-match-at-a-time scraping already looks like, just faster
to kick off - the random delay between matches is meant to avoid a single
tight burst, not to disguise this as organic browsing across days the way
spreading matches out over a whole weekend naturally would. Running all
9-10 matches back-to-back in one sitting is still a real behavior change
from that - there's no confirmed evidence this crosses any actual rate
threshold, same uncertainty as the earlier discussion, just worth knowing.

HONESTY NOTE ON THE TWO NEW SCRAPERS THIS APP RELIES ON
---------------------------------------------------------
whoscored_report.get_fixture_urls() and fotmob_report.find_fotmob_match_url()
were both written without the ability to open a real browser and inspect
the live pages they target (unlike every other scraper in this project,
which was built and debugged against real captured data). They follow the
same resilient patterns already proven elsewhere (search embedded JSON by
key name, not by one hard-coded path), but treat their first few real runs
as a debugging session, not a guarantee - see each function's own docstring
for exactly what's guessed vs confirmed. Every step in this app has a
manual fallback specifically because of this.
"""

import os
import random
import tempfile
import time
import traceback
import datetime

from dateutil import parser as _dateparser
import streamlit as st

import whoscored_report as wr
import fotmob_report as fr
import batch_lib

st.set_page_config(page_title="Batch Match Runner", layout="wide")
st.title("Batch Match Runner")
st.caption(
    "Run several matches in one sitting instead of pasting URLs into the combined report app "
    "one at a time. Read the module docstring in batch_run_app.py for the full explanation - "
    "in short: the fixture auto-detection below is unverified against WhoScored/FotMob's real "
    "pages, so every step has a manual override if auto-detect gets something wrong."
)

_ROW_KEY_PREFIXES = ("batch_include_", "batch_ws_url_", "batch_fm_url_", "batch_date_")


def _clear_row_widget_state():
    """Drop any leftover per-row widget state from a previous match list, so
    rebuilding the list doesn't leave stale keys from a longer old list."""
    for key in list(st.session_state.keys()):
        if key.startswith(_ROW_KEY_PREFIXES):
            del st.session_state[key]


# ---------------------------------------------------------------------------
# Step 1: build the match list
# ---------------------------------------------------------------------------
st.header("Step 1: Build this weekend's match list")

fixtures_url = st.text_input(
    "WhoScored fixtures/results page URL",
    placeholder="https://www.whoscored.com/Regions/252/Tournaments/2/Seasons/.../Fixtures",
    help="The Premier League's own Fixtures/Results page on WhoScored. Auto-detection here is "
         "unverified (see this app's module docstring) - if it fails, just use the manual paste "
         "box below instead.",
)
only_finished = st.checkbox("Only keep matches that look finished", value=True)

# Month range selector
_SEASON_MONTHS = [
    "August", "September", "October", "November", "December",
    "January", "February", "March", "April", "May", "June", "July",
]
_MONTH_NUM = {
    "August": 8, "September": 9, "October": 10, "November": 11, "December": 12,
    "January": 1, "February": 2, "March": 3, "April": 4, "May": 5, "June": 6, "July": 7,
}

mcol1, mcol2 = st.columns(2)
from_month = mcol1.selectbox("From month", _SEASON_MONTHS, index=0, key="batch_from_month")
to_month = mcol2.selectbox("To month", _SEASON_MONTHS, index=9, key="batch_to_month")


def _month_range_set(from_name, to_name):
    """Build the set of month numbers (1-12) covered by a season-ordered range."""
    start_idx = _SEASON_MONTHS.index(from_name)
    end_idx = _SEASON_MONTHS.index(to_name)
    if end_idx >= start_idx:
        return {_MONTH_NUM[_SEASON_MONTHS[i]] for i in range(start_idx, end_idx + 1)}
    return ({_MONTH_NUM[_SEASON_MONTHS[i]] for i in range(start_idx, len(_SEASON_MONTHS))} |
            {_MONTH_NUM[_SEASON_MONTHS[i]] for i in range(0, end_idx + 1)})
manual_urls_text = st.text_area(
    "Paste additional (or alternate) WhoScored match URLs, one per line",
    height=100,
    help="Works with or without the fixtures URL above - use this alone if auto-detect doesn't "
         "work for you.",
)

if st.button("Build match list", type="primary"):
    matches = []
    if fixtures_url.strip():
        try:
            fixtures_status = st.empty()
            allowed_months = _month_range_set(from_month, to_month)
            matches = wr.get_all_fixture_urls(
                fixtures_url.strip(), only_finished=only_finished,
                month_range=allowed_months, status_cb=fixtures_status.write,
            )
            st.success(f"Found {len(matches)} match(es) in {from_month}–{to_month} range.")
        except Exception as e:
            st.warning(f"Auto-detect didn't work ({e}) - continuing with manually pasted URLs only.")
            with st.expander("Full error (share this if you want it fixed)"):
                st.code(traceback.format_exc())

    seen = {m["match_url"] for m in matches}
    for line in manual_urls_text.splitlines():
        url = line.strip()
        if url and url not in seen:
            matches.append({"match_url": url, "home_name": None, "away_name": None, "status": "(manual)"})
            seen.add(url)

    _clear_row_widget_state()
    st.session_state["batch_matches"] = matches
    st.session_state.pop("batch_run_results", None)

    if not matches:
        st.error("No matches to work with - check the fixtures URL, or paste at least one match URL.")

# ---------------------------------------------------------------------------
# Step 2: review + FotMob matching
# ---------------------------------------------------------------------------
matches = st.session_state.get("batch_matches", [])
if matches:
    st.header("Step 2: Review matches and match each to FotMob")
    default_date = st.date_input(
        "Default match date (fallback for manually pasted URLs with no date)",
        value=datetime.date.today(),
        help="Fallback date for manually pasted match URLs that have no date from WhoScored. "
             "Auto-detected matches use the date from WhoScored's fixtures page instead. "
             "Override per row below for matches played on a different day "
             "(e.g. Saturday vs Sunday fixtures in the same batch).",
    )

    if st.button("Auto-match each to FotMob"):
        for i, m in enumerate(matches):
            if m.get("home_name") and m.get("away_name"):
                try:
                    found = fr.find_fotmob_match_url(default_date.isoformat(), m["home_name"], m["away_name"])
                    matches[i]["fm_url"] = found or ""
                    if not found:
                        st.warning(f"No FotMob match found for {m['home_name']} vs {m['away_name']} on "
                                   f"{default_date.isoformat()} - paste its FotMob URL manually below.")
                except Exception as e:
                    matches[i]["fm_url"] = ""
                    st.warning(f"FotMob auto-match failed for {m['home_name']} vs {m['away_name']}: {e}")
            else:
                st.info(f"Skipping auto-match for {m['match_url']} (manually pasted, no team names known "
                        "yet) - paste its FotMob URL directly below instead.")
        st.session_state["batch_matches"] = matches

    # -----------------------------------------------------------------------
    # Anti-duplicate check: is a match already saved in the database for
    # this (home, away, date)? Re-scraping something already saved wastes
    # exactly the kind of unnecessary WhoScored/FotMob traffic the random
    # delay between matches is meant to minimize - see
    # batch_lib.find_existing_match()'s own docstring for the full
    # reasoning, including why this only affects the checkbox DEFAULT
    # rather than blocking a deliberate re-run.
    # -----------------------------------------------------------------------
    db_url_for_check = st.text_input(
        "Database URL (used both to check for already-saved matches below, and to save at the end)",
        value=st.session_state.get("batch_db_url", os.environ.get("DATABASE_URL", "sqlite:///history.db")),
        key="batch_db_url",
    )

    if st.button("Check for already-saved matches"):
        n_found = 0
        for i, m in enumerate(matches):
            row_date_key = f"batch_date_{i}"
            row_date = st.session_state.get(row_date_key, default_date)
            row_date_iso = row_date.isoformat() if hasattr(row_date, "isoformat") else str(row_date)
            if m.get("home_name") and m.get("away_name"):
                already = batch_lib.find_existing_match(
                    db_url_for_check, m["home_name"], m["away_name"], row_date_iso
                )
                matches[i]["already_saved"] = already
                matches[i]["already_saved_date"] = row_date_iso
                if already:
                    n_found += 1
                    # Pre-fill FotMob URL from database if auto-match didn't
                    # find one — saves having to hunt for it when re-running.
                    # Must also set the widget key in session_state so the
                    # text_input actually displays the pre-filled value.
                    if isinstance(already, dict):
                        saved_fm = already.get("fm_url", "")
                        if saved_fm and not m.get("fm_url"):
                            matches[i]["fm_url"] = saved_fm
                            st.session_state[f"batch_fm_url_{i}"] = saved_fm
                    # Un-check its "Run" box now that we know it's a duplicate -
                    # this only takes effect if the widget hasn't been created
                    # yet this session; if it already has a value, setting the
                    # dict here still updates the checkbox default the NEXT
                    # time this list is rebuilt, and the caption below makes
                    # the already-saved status visible either way so you can
                    # uncheck it yourself right now if needed.
                    st.session_state.setdefault(f"batch_include_{i}", False)
            else:
                st.info(f"Can't check {m['match_url']} yet (manually pasted, no team names known until "
                        "it's scraped) - it'll run normally; duplicates among manually pasted matches "
                        "aren't caught until AFTER they're saved (the database save itself is still "
                        "safe to re-run - see history_db.py's own upsert behavior).")
        st.session_state["batch_matches"] = matches
        st.success(f"{n_found} of {len(matches)} match(es) already found in the database - their 'Run' "
                   "boxes are unchecked by default below. Check a box yourself to re-scrape it anyway.")

    st.write(f"{len(matches)} match(es) in this batch - uncheck any you don't want to run, and fix up "
             "URLs/dates as needed:")

    def _batch_select_all():
        val = st.session_state.get("batch_select_all", False)
        for _j in range(len(matches)):
            st.session_state[f"batch_include_{_j}"] = val

    st.checkbox("Select all", value=False, key="batch_select_all", on_change=_batch_select_all)

    for i, m in enumerate(matches):
        with st.container(border=True):
            label = f"{m.get('home_name') or '?'} vs {m.get('away_name') or '?'}"
            if m.get("status"):
                label += f"  ({m['status']})"
            st.write(f"**{label}**")
            if m.get("already_saved"):
                st.caption(
                    f"⚠️ Already saved to the database for {m.get('already_saved_date')} - unchecked by "
                    "default. Check the box below only if you want to re-scrape and overwrite it (e.g. "
                    "after a stat-calculation fix)."
                )
            # Parse the WhoScored date if available, otherwise fall back to default_date
            row_default_date = default_date
            if m.get("date"):
                try:
                    row_default_date = _dateparser.parse(m["date"]).date()
                except Exception:
                    pass  # unparseable date string - fall back to default_date
            cols = st.columns([0.6, 2.2, 2.2, 1.4])
            cols[0].checkbox("Run", value=False, key=f"batch_include_{i}")
            cols[1].text_input("WhoScored URL", value=m["match_url"], key=f"batch_ws_url_{i}")
            cols[2].text_input("FotMob URL", value=m.get("fm_url") or "", key=f"batch_fm_url_{i}")
            cols[3].date_input("Match date", value=row_default_date, key=f"batch_date_{i}")

    # ---------------------------------------------------------------------------
    # Step 3: run the batch
    # ---------------------------------------------------------------------------
    st.header("Step 3: Run the batch")
    st.caption(
        "Each match runs the same real, non-headless Chrome flow as the combined report app - "
        "expect a browser window to pop up for every match's FotMob half."
    )
    dcol1, dcol2 = st.columns(2)
    min_delay = dcol1.number_input("Minimum delay between matches (seconds)", min_value=0, value=7)
    max_delay = dcol2.number_input("Maximum delay between matches (seconds)", min_value=0, value=25)
    if max_delay < min_delay:
        st.warning("Maximum delay is less than minimum delay - using minimum delay for both.")
        max_delay = min_delay

    _as_col1, _as_col2 = st.columns([1, 1])
    auto_save = _as_col1.checkbox(
        "Automatically save to database",
        help="After all matches are scraped, every successful match is saved to the "
             "database automatically — one click does everything.",
        key="batch_auto_save",
    )
    auto_save_comp = _as_col2.selectbox(
        "Competition (for auto-save)",
        ["Premier League", "UEFA Champions League"],
        index=0, key="batch_auto_save_comp",
    )

    if st.button("Run batch", type="primary"):
        to_run = []
        for i in range(len(matches)):
            if not st.session_state.get(f"batch_include_{i}", True):
                continue
            fm_url = st.session_state.get(f"batch_fm_url_{i}", "").strip()
            ws_url = st.session_state.get(f"batch_ws_url_{i}", matches[i]["match_url"]).strip()
            match_date = st.session_state.get(f"batch_date_{i}", default_date)
            to_run.append({"ws_url": ws_url, "fm_url": fm_url, "match_date": match_date})

        if not to_run:
            st.error("Nothing checked to run.")
        else:
            results = []
            progress = st.progress(0.0)
            status_area = st.empty()
            for idx, entry in enumerate(to_run):
                n = len(to_run)
                if not entry["fm_url"]:
                    status_area.write(f"Match {idx + 1}/{n}: skipped - no FotMob URL set.")
                    results.append({"ws_url": entry["ws_url"], "success": False,
                                     "error": "No FotMob URL set - skipped."})
                else:
                    try:
                        def _cb(msg, idx=idx, n=n):
                            status_area.write(f"Match {idx + 1}/{n}: {msg}")

                        fm_out_dir = tempfile.mkdtemp(prefix="fotmob_batch_")
                        report = batch_lib.run_combined_report(
                            entry["ws_url"], entry["fm_url"], fm_out_dir, status_cb=_cb
                        )
                        report["match_date"] = entry["match_date"]
                        results.append({"ws_url": entry["ws_url"], "success": True, "report": report})
                    except Exception as e:
                        status_area.write(f"Match {idx + 1}/{n}: FAILED ({e})")
                        results.append({"ws_url": entry["ws_url"], "success": False,
                                         "error": str(e), "traceback": traceback.format_exc()})

                progress.progress((idx + 1) / n)
                if idx < n - 1:
                    delay = random.uniform(min_delay, max_delay)
                    status_area.write(f"Waiting {delay:.0f}s before the next match...")
                    time.sleep(delay)

            st.session_state["batch_run_results"] = results

            # --- Auto-save: save ALL successful matches after scraping completes ---
            if auto_save:
                _auto_db_url = st.session_state.get(
                    "batch_db_url",
                    os.environ.get("DATABASE_URL", "sqlite:///history.db"))
                _auto_comp = st.session_state.get("batch_auto_save_comp", "Premier League")
                successful = [r for r in results if r["success"]]
                if successful:
                    save_progress = st.progress(0.0)
                    save_status = st.empty()
                    n_saved = 0
                    for si, r in enumerate(successful):
                        report = r["report"]
                        match_date = report["match_date"]
                        match_date_iso = (match_date.isoformat()
                                          if hasattr(match_date, "isoformat")
                                          else str(match_date))
                        try:
                            match_id = batch_lib.save_report_to_db(
                                _auto_db_url, report, _auto_comp, match_date_iso)
                            n_saved += 1
                            save_status.write(
                                f"Saving {si + 1}/{len(successful)}: "
                                f"{report['ws_home_name']} vs {report['ws_away_name']} ✓")
                        except Exception as save_err:
                            # st.error (not the save_status placeholder) so it
                            # isn't overwritten by the next match's status line.
                            st.error(
                                f"NOT SAVED - {report['ws_home_name']} vs "
                                f"{report['ws_away_name']}: {save_err}")
                        save_progress.progress((si + 1) / len(successful))
                    if n_saved == len(successful):
                        st.success(f"Auto-save complete: {n_saved}/{len(successful)} matches saved.")
                    else:
                        st.warning(f"Auto-save finished with problems: only {n_saved}/"
                                   f"{len(successful)} matches saved - see the errors above.")

# ---------------------------------------------------------------------------
# Step 4 + 5: review results, then save to database
# ---------------------------------------------------------------------------
results = st.session_state.get("batch_run_results")
if results:
    st.header("Step 4: Review results")
    n_success = sum(r["success"] for r in results)
    st.write(f"{n_success}/{len(results)} match(es) scraped successfully.")

    for i, r in enumerate(results):
        if r["success"]:
            report = r["report"]
            ws_date_str = report.get("ws_match_date") or "(no date)"
            with st.expander(f"✅ {report['ws_home_name']} vs {report['ws_away_name']}  —  {ws_date_str}"):
                st.write(f"**Requested URL:** `{r['ws_url']}`")
                st.write(f"**WhoScored returned:** {report['ws_home_name']} vs {report['ws_away_name']} "
                         f"({ws_date_str})")
                st.write(f"WhoScored: {report['n_ws_events']} events  |  FotMob: {report['n_fm_shots']} shots")
                # Date mismatch warning: compare the scraped match date against
                # the user-entered batch date (the one in the date_input widget)
                batch_date = report.get("match_date")
                if batch_date and report.get("ws_match_date"):
                    try:
                        import datetime as _dt
                        from dateutil import parser as _dateparser
                        scraped_dt = _dateparser.parse(report["ws_match_date"]).date()
                        batch_dt = (batch_date if isinstance(batch_date, _dt.date)
                                    else _dateparser.parse(str(batch_date)).date())
                        if scraped_dt != batch_dt:
                            st.error(
                                f"⚠️ **DATE MISMATCH**: You entered {batch_dt.isoformat()} as the match date, "
                                f"but WhoScored's data is for **{report['ws_match_date']}**. "
                                f"This strongly suggests WhoScored served data for a DIFFERENT match "
                                f"than the one you requested. Do NOT save this row."
                            )
                    except Exception:
                        pass  # couldn't parse - skip warning rather than crash
                if report["team_name_mismatch"]:
                    st.warning(
                        "The team names from WhoScored and FotMob don't look like the same match - "
                        "double check this row's URLs before trusting/saving it."
                    )
                if report.get("plus_minus_warning"):
                    st.info(report["plus_minus_warning"])
                st.dataframe(report["totals_out"], use_container_width=True)
                st.download_button(
                    label=f"Download {report['filename']}",
                    data=report["wb_bytes"],
                    file_name=report["filename"],
                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    key=f"batch_dl_{i}",
                )
        else:
            with st.expander(f"❌ {r['ws_url']}", expanded=True):
                st.error(r["error"])
                if r.get("traceback"):
                    st.code(r["traceback"])

    st.header("Step 5: Save to database")
    db_url = st.text_input(
        "Database URL",
        value=st.session_state.get("batch_db_url", os.environ.get("DATABASE_URL", "sqlite:///history.db")),
        help="Reuses whatever you entered in Step 2's duplicate-check field - change it here if needed.",
        key="batch_db_url_save",
    )
    # Dropdown rather than a free-text field - see combined_streamlit_app.py's
    # identical "Save to Database" Competition field for why this needs to
    # match exactly, character-for-character, across every save. One
    # competition applies to this WHOLE batch (every match saved here uses
    # whatever's picked) - run separate batches if a batch mixes leagues.
    competition = st.selectbox("Competition", ["Premier League", "UEFA Champions League"], index=0)

    # Identify which matches have empty FotMob data BEFORE the save button,
    # so the user can check "Save anyway" for individual matches that had
    # a FotMob scrape hiccup but still have good WhoScored data (passes,
    # carries, touches, etc.) worth keeping.
    fm_empty_indices = []
    for i, r in enumerate(results):
        if not r["success"]:
            continue
        report = r["report"]
        fm_totals_df = report.get("fm_totals_df")
        if fm_totals_df is None or fm_totals_df.empty or "Goals" not in fm_totals_df.columns:
            fm_empty_indices.append(i)

    if fm_empty_indices:
        st.warning(
            f"**{len(fm_empty_indices)} match(es) have empty FotMob data** (no Goals/Shots/xG). "
            "This usually means FotMob's page didn't load fully during the scrape (ad redirect, "
            "timeout, etc.). These matches will be skipped unless you check 'Save anyway' below — "
            "saving without FotMob data preserves all WhoScored stats (passes, carries, touches, "
            "progressive passes, etc.) but Score/xG will show as blank on the Fixtures tab. "
            "You can re-scrape just the missing match later to fill in the xG."
        )
        for idx in fm_empty_indices:
            report = results[idx]["report"]
            st.checkbox(
                f"Save anyway: {report['ws_home_name']} vs {report['ws_away_name']} (no xG data)",
                value=False,
                key=f"batch_save_anyway_{idx}",
            )

    if st.button("Save all successful matches to the database", type="primary"):
        any_saved = False
        for i, r in enumerate(results):
            if not r["success"]:
                continue
            report = r["report"]
            fm_totals_df = report.get("fm_totals_df")
            fm_is_empty = fm_totals_df is None or fm_totals_df.empty or "Goals" not in fm_totals_df.columns
            if fm_is_empty and not st.session_state.get(f"batch_save_anyway_{i}", False):
                st.warning(
                    f"Skipped {report['ws_home_name']} vs {report['ws_away_name']}: FotMob data is "
                    "empty. Check 'Save anyway' above and click save again to force it, or re-scrape "
                    "the match to get proper xG data."
                )
                continue
            if fm_is_empty:
                st.info(
                    f"Saving {report['ws_home_name']} vs {report['ws_away_name']} WITHOUT FotMob "
                    "xG data (WhoScored stats only). Re-scrape via the combined report app later "
                    "to fill in xG."
                )
            match_date = report["match_date"]
            match_date_iso = match_date.isoformat() if hasattr(match_date, "isoformat") else str(match_date)
            try:
                match_id = batch_lib.save_report_to_db(db_url, report, competition, match_date_iso)
                st.success(
                    f"Saved {report['ws_home_name']} vs {report['ws_away_name']} "
                    f"(match_id={match_id}, {len(report['all_passes'])} passes)."
                )
                any_saved = True
            except Exception as e:
                st.error(f"Couldn't save {report['ws_home_name']} vs {report['ws_away_name']}: {e}")
                st.code(traceback.format_exc())
        if not any_saved:
            st.info("Nothing was saved - no successful matches in this run, or all saves failed.")
