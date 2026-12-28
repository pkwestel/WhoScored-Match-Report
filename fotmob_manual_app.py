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
import re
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


def match_id_from_link(link):
    """FotMob match number from a pasted FotMob link (or a bare number).

    Accepts .../matches/<slug>/<code>#5795543, .../matches/5795543 and 5795543.
    Returns None when the link has no match number in it."""
    link = (link or "").strip()
    for pattern in (r"#(\d{5,})", r"/match(?:es)?/(\d{5,})(?:[/?#]|$)", r"^(\d{5,})$"):
        m = re.search(pattern, link)
        if m:
            return m.group(1)
    return None


def _lookup(mid):
    """Database facts for a match, cached for the session (saves Neon round-trips on every rerun)."""
    cache = ss.setdefault("lookup_cache", {})
    if mid not in cache:
        db_ws, db_fm = store.lookup_urls(db_url, mid)
        meta_ws, meta_fm = store.load_meta(db_url, mid)
        cache[mid] = {"ws": db_ws or meta_ws, "ws_source": "database" if db_ws else "saved copy",
                      "has_copy": store.has_copy(db_url, mid)}
    return cache[mid]


def _parse(mid, pasted):
    """(content, summary, error) for pasted text, cached by content."""
    cache = ss.setdefault("parse_cache", {})
    key = (mid, hash(pasted))
    if key not in cache:
        try:
            content = store.parse_fotmob_text(pasted, mid)
            cache[key] = (content, store.summarize(content), None)
        except store.FotMobPasteError as e:
            cache[key] = (None, None, str(e))
    return cache[key]


def _bordered():
    try:
        return st.container(border=True)
    except TypeError:  # older Streamlit without border=
        return st.container()


tab_add, tab_saved = st.tabs(["Add matches", "Saved copies"])

# ---------------------------------------------------------------------------
# Add matches - any number of slots, saved together
# ---------------------------------------------------------------------------
with tab_add:
    ss.setdefault("slot_ids", [0])
    ss.setdefault("next_slot", 1)

    if ss.get("add_results"):
        for kind, msg in ss.add_results:
            (st.success if kind == "ok" else st.error)(msg)
        show_downloads(ss.get("add_downloads", []), "add_dl")

    with st.expander("How to copy a match's FotMob data", expanded=len(ss.slot_ids) == 1):
        st.markdown(
            "**1.** Open the match in Chrome and copy its link from the address bar - it ends in "
            "`#` and the match number, e.g. `.../3hddo2#5795543`. Paste it into **FotMob link**.  \n"
            "**2.** Press **⌘ + Option + I**, click **Network**, tick **Disable cache**, then reload "
            "with **⌘ + Shift + R**.  \n"
            "**3.** Type `matchDetails` in the Filter box. Right-click the `matchDetails?matchId=...` "
            "row → **Copy → Copy response**.  \n"
            "**4.** Click in **Paste the FotMob data** and paste (**⌘ + V**)."
        )

    ready = []  # (slot_id, mid, fm_link, ws_url, content, label)
    for n, sid in enumerate(list(ss.slot_ids), start=1):
        with _bordered():
            head, rm = st.columns([6, 1])
            head.markdown(f"**Match {n}**")
            if len(ss.slot_ids) > 1 and rm.button("Remove", key=f"rm_{sid}"):
                ss.slot_ids.remove(sid)
                st.rerun()

            link = st.text_input("FotMob link", key=f"link_{sid}",
                                 placeholder="https://www.fotmob.com/matches/.../3hddo2#5795543").strip()
            if not link:
                continue
            mid = match_id_from_link(link)
            if not mid:
                st.error("That link has no match number in it. Copy the link from Chrome's address bar "
                         "after the match page has loaded - it should end in # and a number, "
                         "e.g. #5795543.")
                continue
            info = _lookup(mid)
            st.caption(f"Match number **{mid}**"
                       + (" · already has a saved FotMob copy - pasting a new one replaces it"
                          if info["has_copy"] else ""))

            pasted = st.text_area("Paste the FotMob data", height=90, key=f"paste_{sid}",
                                  placeholder='Right-click the matchDetails row → Copy → Copy response, '
                                              'then paste here')
            content = summary = None
            if pasted.strip():
                content, summary, err = _parse(mid, pasted)
                if err:
                    st.error(err)
                else:
                    st.success(f"✓ **{summary['home']} vs {summary['away']}** · kickoff "
                               f"{summary['kickoff'] or 'unknown'} · matchweek "
                               f"{summary['matchweek'] or 'unknown'} · {summary['shots']} shots")

            # WhoScored link: database -> kept copy -> fixtures page -> paste by hand.
            default_ws, source = info["ws"], f"WhoScored link found in the {info['ws_source']}."
            if not default_ws and content is not None:
                default_ws = ws_link_from_fixtures(summary["home"], summary["away"])
                source = "WhoScored link found on the loaded fixtures page." if default_ws else ""
            if default_ws:
                ws_url = default_ws
                st.caption(source)
            elif content is not None:
                ws_url = st.text_input(
                    "WhoScored link", key=f"ws_{sid}",
                    help="Not found in the database"
                         + (" or on the loaded fixtures page" if ss.fixtures else
                            " - or load the fixtures page at the top") + ".").strip()
                if not ws_url:
                    st.warning("Couldn't find this match's WhoScored link - paste it above"
                               + ("" if ss.fixtures else ", or load the fixtures page at the top")
                               + ".")
            else:
                ws_url = ""

            if content is not None and ws_url:
                ready.append((sid, mid, link, ws_url, content,
                              f"{summary['home']} vs {summary['away']}"))

    if st.button("+ Add another match"):
        ss.slot_ids.append(ss.next_slot)
        ss.next_slot += 1
        st.rerun()

    st.divider()
    filled = sum(1 for sid in ss.slot_ids if ss.get(f"link_{sid}", "").strip())
    if filled > len(ready):
        st.caption(f"{filled - len(ready)} match(es) above still need fixing before they can be saved.")
    dcol1, dcol2 = st.columns(2)
    add_dmin = dcol1.number_input("Min seconds between matches", 0, 600, 20, key="add_dmin")
    add_dmax = dcol2.number_input("Max seconds between matches", 0, 600, 45, key="add_dmax")

    if st.button(f"Save {len(ready)} match{'es' if len(ready) != 1 else ''} to database",
                 type="primary", disabled=not ready):
        results, downloads, done = [], [], []
        progress = st.progress(0.0)
        for i, (sid, mid, link, ws_url, content, label) in enumerate(ready):
            # Keep the copy first, so it's never lost even if the WhoScored step fails.
            fm_url = store.fotmob_url_for(mid, link)
            store.save_copy(db_url, mid, content, ws_url, fm_url)
            ss.lookup_cache.pop(mid, None)
            try:
                with st.status(f"{i + 1}/{len(ready)}: {label} (scraping WhoScored takes a minute "
                               "or two)") as status:
                    report = run_and_save(mid, ws_url, fm_url, content, status.write)
                    status.update(label=f"SAVED - {label}", state="complete")
                results.append(("ok", f"SAVED: {report['ws_home_name']} vs {report['ws_away_name']} "
                                      f"(match {mid})"))
                downloads.append((report["filename"], report["wb_bytes"]))
                done.append(sid)
            except Exception as e:
                results.append(("err", f"NOT SAVED - {label} (match {mid}): {e}  \nIts FotMob copy "
                                       "was kept, so you can retry from **Saved copies** without "
                                       "copying it again."))
            progress.progress((i + 1) / len(ready))
            if i < len(ready) - 1:
                time.sleep(random.uniform(min(add_dmin, add_dmax), max(add_dmin, add_dmax)))
        # Clear the slots that saved; leave failed ones in place.
        ss.slot_ids = [sid for sid in ss.slot_ids if sid not in done] or [ss.next_slot]
        if ss.slot_ids == [ss.next_slot]:
            ss.next_slot += 1
        for sid in done:
            for k in (f"link_{sid}", f"paste_{sid}", f"ws_{sid}"):
                ss.pop(k, None)
        ss.add_results, ss.add_downloads = results, downloads
        st.rerun()

# ---------------------------------------------------------------------------
# Saved copies
# ---------------------------------------------------------------------------
with tab_saved:
    copies = store.list_copies(db_url)
    if not copies:
        st.info("No saved FotMob copies yet. Matches you add in the **Add matches** tab appear here.")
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
        dmin = cmin.number_input("Min seconds between matches", 0, 600, 20, key="rerun_dmin")
        dmax = cmax.number_input("Max seconds between matches", 0, 600, 45, key="rerun_dmax")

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
                             "**Add matches** tab.")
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
