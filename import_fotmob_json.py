"""
Save a match to the database using a FotMob JSON file you saved by hand from
your browser, instead of scraping FotMob (for matches FotMob blocks).

Usage:
  python import_fotmob_json.py

For each match it asks for the WhoScored URL, the FotMob URL, and the saved
JSON file, shows you what's in the file, and only saves after you confirm.
"""
import json
import os
import re
import subprocess
import sys
import tempfile

import batch_lib
import fotmob_report as fr


def load_fotmob_file(path, match_id):
    with open(path) as f:
        data = json.load(f)

    if isinstance(data, dict) and str(data.get("code", "")).upper().startswith("TURNSTILE"):
        raise ValueError("This file is a Cloudflare block message, not match data.")

    # Page data (__NEXT_DATA__, from the console snippet) wraps the match
    # content; a raw matchDetails response doesn't.
    if isinstance(data, dict) and ("props" in data or "buildId" in data):
        content = fr._extract_content_json(data)
        if content is None:
            raise ValueError("The page data in this file doesn't contain match stats "
                             "(the page may not have finished loading).")
    else:
        content = data

    if not re.search(r'"matchId"\s*:\s*"?%s"?' % re.escape(str(match_id)), json.dumps(data)):
        raise ValueError(f"This file doesn't mention matchId {match_id} - it's probably "
                         "a different match.")
    return content


def lookup_urls(db_url, match_id):
    """The WhoScored/FotMob links saved with this match the first time it was scraped."""
    import history_db as hdb
    db = hdb.get_db(db_url)
    try:
        row = db.execute("SELECT ws_url, fm_url FROM matches WHERE match_id = ?",
                         (str(match_id),)).fetchone()
    except Exception:
        row = None
    finally:
        db.close()
    return (row[0], row[1]) if row else (None, None)


def main():
    db_url = os.environ.get("DATABASE_URL") or input(
        "Paste your PRODUCTION database connection string: ").strip()
    competition = input("Competition [Premier League]: ").strip() or "Premier League"

    while True:
        print("\n" + "=" * 60)
        mid = input("FotMob match number, e.g. 5795543 (blank to quit): ").strip().lstrip("#")
        if not mid:
            break
        ws_url, fm_url = lookup_urls(db_url, mid)
        if ws_url:
            print(f"WhoScored link found in the database: {ws_url}")
        else:
            ws_url = input("No WhoScored link saved for this match - paste it here: ").strip()
        fm_url = fm_url or f"https://www.fotmob.com/matches/{mid}#{mid}"
        print("\nNow go to Chrome: right-click the matchDetails row -> Copy -> Copy response.")
        path = input("Then come back here and press Enter (or drag in a saved .json file): ")
        path = path.strip().strip("'\"").replace("\\ ", " ")
        if not path:
            # Read what was just copied in Chrome straight off the clipboard.
            clip = subprocess.run(["pbpaste"], capture_output=True, text=True).stdout
            if not clip.strip().startswith("{"):
                print("NOT SAVED: the clipboard doesn't hold match data - copy the "
                      "response in Chrome again, right before pressing Enter.")
                continue
            path = os.path.join(tempfile.mkdtemp(prefix="fotmob_clip_"), "fotmob.json")
            with open(path, "w") as f:
                f.write(clip)

        try:
            match_id = fr.extract_match_id(fm_url)
            content = load_fotmob_file(path, match_id)
            home, away = fr.extract_team_names(content)
            shots = fr.compute_shots(content)
            print(f"\nFile contents: {home} vs {away}, kickoff "
                  f"{fr.extract_kickoff_local_str(content) or 'unknown'}, "
                  f"matchweek {fr.extract_matchweek(content) or 'unknown'}, {len(shots)} shots")
            if input("Is that the right match? (y/n): ").strip().lower() != "y":
                print("Skipped.")
                continue

            report = batch_lib.run_combined_report(
                ws_url, fm_url, tempfile.mkdtemp(prefix="fotmob_import_"),
                status_cb=print, fm_json=content)
            fallback_date = str(report.get("ws_match_date") or "")[:10] or None
            batch_lib.save_report_to_db(db_url, report, competition, fallback_date)
            print(f"SAVED: {report['ws_home_name']} vs {report['ws_away_name']} "
                  f"(match {match_id})")
        except Exception as e:
            print(f"NOT SAVED: {e}")


if __name__ == "__main__":
    sys.exit(main())
