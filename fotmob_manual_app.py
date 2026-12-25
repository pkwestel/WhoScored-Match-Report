"""
fotmob_manual_app.py
====================
Save matches using FotMob data copied by hand from Chrome, for when FotMob
blocks the automated scraper (Cloudflare Turnstile). The batch runner is
unchanged - this is a separate, manual route.

    streamlit run fotmob_manual_app.py

Each match's FotMob data is kept permanently in fotmob_saved/ (see
fotmob_store.py), so a match only has to be copied once: the "Saved copies"
tab re-runs any saved match later without going back to FotMob. The
WhoScored side is still scraped automatically each time.
"""
import os
import random
import tempfile
import time
import traceback

import pandas as pd
import streamlit as st

import batch_lib
import fotmob_store as store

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


def run_and_save(match_id, ws_url, fm_url, content, status_cb):
    """WhoScored scrape + saved FotMob data -> report -> database."""
    report = batch_lib.run_combined_report(
        ws_url, store.fotmob_url_for(match_id, fm_url),
        tempfile.mkdtemp(prefix="fotmob_manual_"), status_cb=status_cb, fm_json=content)
    fallback_date = str(report.get("ws_match_date") or "")[:10] or None
    batch_lib.save_report_to_db(db_url, report, competition, fallback_date)
    return report


tab_add, tab_saved = st.tabs(["Add a match", "Saved copies"])

# ---------------------------------------------------------------------------
# Add a match
# ---------------------------------------------------------------------------
with tab_add:
    if ss.get("last_result"):
        kind, msg = ss.pop("last_result")
        (st.success if kind == "ok" else st.error)(msg)

    mid = st.text_input("FotMob match number", placeholder="e.g. 5795543",
                        key=f"mid_{ss.paste_n}").strip().lstrip("#")

    if mid and not mid.isdigit():
        st.error("Type just the number, e.g. 5795543 (it's the number after # in the FotMob link).")
    elif mid:
        db_ws, db_fm = store.lookup_urls(db_url, mid)
        meta_ws, meta_fm = store.load_meta(mid)
        fm_url = store.fotmob_url_for(mid, db_fm or meta_fm)

        ws_url = st.text_input(
            "WhoScored link",
            value=db_ws or meta_ws or "",
            key=f"ws_{ss.paste_n}_{mid}",
            help="Filled in automatically if this match is already in the database.",
        ).strip()
        if not ws_url:
            st.warning("This match isn't in the database yet - paste its WhoScored match link above.")

        if os.path.exists(store.copy_path(mid)):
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

        if st.button("Save to database", type="primary", disabled=not (content and ws_url)):
            # Keep the copy first, so it's never lost even if the WhoScored step fails.
            store.save_copy(mid, content)
            store.save_meta(mid, ws_url, fm_url)
            try:
                with st.status("Saving... (scraping WhoScored takes a minute or two)") as status:
                    report = run_and_save(mid, ws_url, fm_url, content, status.write)
                    status.update(label="Done", state="complete")
                ss.last_result = ("ok", f"SAVED: {report['ws_home_name']} vs {report['ws_away_name']} "
                                        f"(match {mid}). Its FotMob copy is kept in Saved copies.")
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
    copies = store.list_copies()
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
            progress = st.progress(0.0)
            for i, mid in enumerate(chosen):
                ws_url, fm_url = store.load_meta(mid)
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
                        run_and_save(mid, ws_url, fm_url, store.load_copy(mid), status.write)
                        status.update(label=f"SAVED - {label}", state="complete")
                except Exception as e:
                    st.error(f"NOT SAVED - {label}: {e}")
                progress.progress((i + 1) / len(chosen))
                if i < len(chosen) - 1:
                    time.sleep(random.uniform(min(dmin, dmax), max(dmin, dmax)))
            st.success("Re-run finished - check above for any NOT SAVED lines.")
