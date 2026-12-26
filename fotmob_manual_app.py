"""
fotmob_manual_app.py
====================
Save matches using FotMob data copied by hand from Chrome, for when FotMob
blocks the automated scraper (Cloudflare Turnstile). The batch runner is
unchanged - this is a separate, manual route.

    streamlit run fotmob_manual_app.py

Each match's FotMob data is kept permanently in fotmob_saved/ (see
fotmob_store.py) - in your database, compressed, so it's there on any machine
- so a match only has to be copied once: the "Saved copies"
tab re-runs any saved match later without going back to FotMob. The
WhoScored side is still scraped automatically each time.
"""
import datetime
import os
import random
import tempfile
import time
import traceback

import pandas as pd
import streamlit as st

import batch_lib
import fotmob_store as store
import whoscored_report as wr
from combined_report import canonical_team_name

st.set_page_config(page_title="Manual FotMob Import", layout="wide")
st.title("Manual FotMob Import")
st.caption(
    "For when FotMob blocks the scraper. Copy each match's FotMob data from Chrome once - "
    "it's kept, so re-running a match later doesn't need FotMob again. WhoScored is still "
    "scraped automatically."
)

c1, c2 = st.columns([3, 1])
db_url = c1.text_input("Database URL",
                       value=os.environ.get("DATABASE_URL", "sqlite:///history.db"),
                       type="password")
competition = c2.selectbox("Competition", ["Premier League", "UEFA Champions League"])

ss = st.session_state
ss.setdefault("paste_n", 0)

if not ss.get("migrated_local_copies"):
    try:
        n_moved = store.migrate_local_folder(db_url)
        if n_moved:
            st.success(f"Moved {n_moved} saved FotMob cop{'y' if n_moved == 1 else 'ies'} from this "
                       "computer's fotmob_saved folder into the database - available on any machine now.")
        ss.migrated_local_copies = True
    except Exception as e:
        st.warning(f"Couldn't move this computer's saved FotMob copies into the database yet: {e}")
ss.setdefault("fixtures", [])

# Same month selector as the batch runner.
_SEASON_MONTHS = [
    "August", "September", "October", "November", "December",
    "January", "February", "March", "April", "May", "June", "July",
]
_MONTH_NUM = {m: datetime.datetime.strptime(m, "%B").month for m in _SEASON_MONTHS}


def _month_range_set(from_name, to_name):
    """Month numbers (1-12) covered by a season-ordered From..To range."""
    i, j = _SEASON_MONTHS.index(from_name), _SEASON_MONTHS.index(to_name)
    names = _SEASON_MONTHS[i:j + 1] if j >= i else _SEASON_MONTHS[i:] + _SEASON_MONTHS[:j + 1]
    return {_MONTH_NUM[m] for m in names}

with st.expander("WhoScored fixtures page (optional - finds each match's WhoScored link for you)",
                 expanded=not ss.fixtures):
    st.caption("Paste the same league fixtures page the batch runner uses and click Load. After that, "
               "new matches get their WhoScored link filled in automatically from the teams in the "
               "FotMob data. Matches already in the database don't need this.")
    fx_url = st.text_input("WhoScored fixtures/results page URL", key="fx_url",
                           placeholder="https://www.whoscored.com/Regions/252/Tournaments/2/Seasons/.../Fixtures")
    _cur = _SEASON_MONTHS.index(datetime.date.today().strftime("%B"))
    mcol1, mcol2 = st.columns(2)
    from_month = mcol1.selectbox("From month", _SEASON_MONTHS, index=_cur, key="fx_from_month")
    to_month = mcol2.selectbox("To month", _SEASON_MONTHS, index=_cur, key="fx_to_month")
    if st.button("Load matches from fixtures page", disabled=not fx_url.strip()):
        found = []
        try:
            with st.status("Loading fixtures (a Chrome window will open)...") as status:
                found = wr.get_all_fixture_urls(
                    fx_url.strip(), only_finished=True,
                    month_range=_month_range_set(from_month, to_month), status_cb=status.write)
                status.update(label="Fixtures loaded", state="complete")
        except Exception as e:
            st.error(f"Couldn't load the fixtures page: {e}")
        seen = set()
        ss.fixtures = [f for f in found if not (f["match_url"] in seen or seen.add(f["match_url"]))]
    if ss.fixtures:
        st.success(f"{len(ss.fixtures)} finished matches loaded.")


def ws_link_from_fixtures(home, away):
    """The WhoScored match link for home vs away, from the loaded fixtures page."""
    h, a = canonical_team_name(home), canonical_team_name(away)
    for f in ss.fixtures:
        if canonical_team_name(f["home_name"]) == h and canonical_team_name(f["away_name"]) == a:
            return f["match_url"]
    return None


def run_and_save(match_id, ws_url, fm_url, content, status_cb):
    """WhoScored scrape + saved FotMob data -> report -> database."""
    report = batch_lib.run_combined_report(
        ws_url, store.fotmob_url_for(match_id, fm_url),
        tempfile.mkdtemp(prefix="fotmob_manual_"), status_cb=status_cb, fm_json=content)
    fallback_date = str(report.get("ws_match_date") or "")[:10] or None
    batch_lib.save_report_to_db(db_url, report, competition, fallback_date)
    return report


XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def show_downloads(items, key_prefix):
    """Download buttons for the combined match-report workbooks (same file the batch runner gives)."""
    for i, (filename, data) in enumerate(items):
        st.download_button(f"Download {filename}", data=data, file_name=filename,
                           mime=XLSX_MIME, key=f"{key_prefix}_{i}_{filename}")


tab_add, tab_saved = st.tabs(["Add a match", "Saved copies"])

# ---------------------------------------------------------------------------
# Add a match
# ---------------------------------------------------------------------------
with tab_add:
    if ss.get("last_result"):
        kind, msg = ss.last_result
        (st.success if kind == "ok" else st.error)(msg)
        show_downloads(ss.get("last_download", []), "add_dl")

    mid = st.text_input("FotMob match number", placeholder="e.g. 5795543",
                        key=f"mid_{ss.paste_n}").strip().lstrip("#")

    if mid:
        ss.pop("last_result", None)
        ss.pop("last_download", None)

    if mid and not mid.isdigit():
        st.error("Type just the number, e.g. 5795543 (it's the number after # in the FotMob link).")
    elif mid:
        db_ws, db_fm = store.lookup_urls(db_url, mid)
        meta_ws, meta_fm = store.load_meta(db_url, mid)
        fm_url = store.fotmob_url_for(mid, db_fm or meta_fm)

        if store.has_copy(db_url, mid):
            st.info("You already have a saved FotMob copy of this match. You can re-run it from the "
                    "**Saved copies** tab without copying again, or paste a new copy below to replace it.")

        st.markdown(
            f"**1.** Open the match in Chrome: [{fm_url}]({fm_url})  \n"
            "**2.** Press **⌘ + Option + I**, click **Network**, tick **Disable cache**, then reload "
            "with **⌘ + Shift + R**.  \n"
            f"**3.** Type `matchDetails` in the Filter box. Right-click the "
            f"`matchDetails?matchId={mid}` row → **Copy → Copy response**.  \n"
            "**4.** Click in the box below and paste (**⌘ + V**)."
        )
        pasted = st.text_area("Paste the FotMob data here", height=120,
                              key=f"paste_{ss.paste_n}_{mid}",
                              placeholder='It starts with {"general": ... or {"content": ...')

        content = None
        if pasted.strip():
            try:
                content = store.parse_fotmob_text(pasted, mid)
                s = store.summarize(content)
                st.success(f"✓ **{s['home']} vs {s['away']}** · kickoff {s['kickoff'] or 'unknown'} · "
                           f"matchweek {s['matchweek'] or 'unknown'} · {s['shots']} shots")
            except store.FotMobPasteError as e:
                st.error(str(e))

        # WhoScored link: database -> kept copy -> fixtures page -> paste by hand.
        default_ws, source = db_ws or meta_ws, "Found in the database."
        if not default_ws and content is not None:
            default_ws = ws_link_from_fixtures(s["home"], s["away"])
            source = "Found on the loaded fixtures page." if default_ws else ""
        ws_url = st.text_input(
            "WhoScored link",
            value=default_ws or "",
            key=f"ws_{ss.paste_n}_{mid}_{default_ws or ''}",
            help="Filled in automatically when the match is in the database or on the loaded "
                 "fixtures page.",
        ).strip()
        if ws_url and ws_url == default_ws:
            st.caption(source)
        elif not ws_url and content is not None:
            st.warning("Couldn't find this match's WhoScored link"
                       + (" on the loaded fixtures page" if ss.fixtures else "")
                       + ". Paste it above"
                       + ("" if ss.fixtures else ", or load the fixtures page at the top") + ".")

        if st.button("Save to database", type="primary", disabled=not (content and ws_url)):
            # Keep the copy first, so it's never lost even if the WhoScored step fails.
            store.save_copy(db_url, mid, content, ws_url, fm_url)
            try:
                with st.status("Saving... (scraping WhoScored takes a minute or two)") as status:
                    report = run_and_save(mid, ws_url, fm_url, content, status.write)
                    status.update(label="Done", state="complete")
                ss.last_result = ("ok", f"SAVED: {report['ws_home_name']} vs {report['ws_away_name']} "
                                        f"(match {mid}). Its FotMob copy is kept in Saved copies.")
                ss.last_download = [(report["filename"], report["wb_bytes"])]
                ss.paste_n += 1  # clears the form for the next match
                st.rerun()
            except Exception as e:
                st.error(f"NOT SAVED: {e}  \nThe FotMob copy was kept, so you can retry from the "
                         "**Saved copies** tab without copying it again.")
                with st.expander("Technical details"):
                    st.code(traceback.format_exc())

# ---------------------------------------------------------------------------
# Saved copies
# ---------------------------------------------------------------------------
with tab_saved:
    copies = store.list_copies(db_url)
    if not copies:
        st.info("No saved FotMob copies yet. Matches you add in the **Add a match** tab appear here.")
    else:
        st.write(f"{len(copies)} saved match(es). Tick the ones to re-run - this re-scrapes WhoScored "
                 "and uses the saved FotMob data, so FotMob isn't contacted.")
        df = pd.DataFrame([{
            "Re-run": False,
            "Match": f"{c['home']} vs {c['away']}",
            "Kickoff": c.get("kickoff", ""),
            "MW": c.get("matchweek", ""),
            "Match number": c["match_id"],
            "Copied": c["saved_at"],
        } for c in copies])
        edited = st.data_editor(df, hide_index=True,
                                disabled=[col for col in df.columns if col != "Re-run"],
                                key="saved_editor")
        chosen = edited.loc[edited["Re-run"], "Match number"].tolist()

        cmin, cmax = st.columns(2)
        dmin = cmin.number_input("Min seconds between matches", 0, 600, 20)
        dmax = cmax.number_input("Max seconds between matches", 0, 600, 45)

        if st.button(f"Re-run {len(chosen)} selected", type="primary", disabled=not chosen):
            ss.rerun_downloads = []
            progress = st.progress(0.0)
            for i, mid in enumerate(chosen):
                ws_url, fm_url = store.load_meta(db_url, mid)
                db_ws, db_fm = store.lookup_urls(db_url, mid)
                ws_url, fm_url = ws_url or db_ws, fm_url or db_fm
                label = next(c for c in copies if c["match_id"] == mid)
                label = f"{label['home']} vs {label['away']}"
                if not ws_url:
                    st.error(f"NOT SAVED - {label}: no WhoScored link known. Add it once in the "
                             "**Add a match** tab.")
                    continue
                try:
                    with st.status(f"{i + 1}/{len(chosen)}: {label}") as status:
                        report = run_and_save(mid, ws_url, fm_url, store.load_copy(db_url, mid), status.write)
                        ss.rerun_downloads.append((report["filename"], report["wb_bytes"]))
                        status.update(label=f"SAVED - {label}", state="complete")
                except Exception as e:
                    st.error(f"NOT SAVED - {label}: {e}")
                progress.progress((i + 1) / len(chosen))
                if i < len(chosen) - 1:
                    time.sleep(random.uniform(min(dmin, dmax), max(dmin, dmax)))
            st.success("Re-run finished - check above for any NOT SAVED lines.")

        if ss.get("rerun_downloads"):
            st.subheader("Match reports from the last re-run")
            show_downloads(ss.rerun_downloads, "rerun_dl")
