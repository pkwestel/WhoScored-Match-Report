"""
fotmob_store.py
===============
Keeps a permanent copy of every FotMob match JSON that was pasted in by hand
(see fotmob_manual_app.py / import_fotmob_json.py), so a match only ever has
to be copied out of Chrome once. Re-running a match later loads the saved
copy instead of going back to FotMob.

Copies live in fotmob_saved/fotmob_<matchId>.json next to this file. That
folder is git-ignored: it's your data, not code.
"""
import datetime
import json
import os
import re

import fotmob_report as fr

SAVE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fotmob_saved")


class FotMobPasteError(ValueError):
    """The pasted/loaded data isn't usable match data for the requested match."""


def parse_fotmob_text(text, match_id):
    """Parse pasted text (a matchDetails response, or __NEXT_DATA__ page data)
    and return the match content dict. Raises FotMobPasteError if it isn't
    data for match_id."""
    text = (text or "").strip()
    if not text:
        raise FotMobPasteError("Nothing was pasted.")
    if not text.startswith("{"):
        raise FotMobPasteError(
            f"That doesn't look like FotMob data (it starts with {text[:40]!r}). "
            "In Chrome, right-click the matchDetails row -> Copy -> Copy response.")
    try:
        data = json.loads(text)
    except ValueError:
        raise FotMobPasteError(
            "The pasted data is cut off or incomplete. Copy the response again - "
            "make sure the page has fully loaded first.")
    return parse_fotmob_data(data, match_id)


def parse_fotmob_data(data, match_id):
    if isinstance(data, dict) and str(data.get("code", "")).upper().startswith("TURNSTILE"):
        raise FotMobPasteError("This is a Cloudflare block message, not match data. Reload the "
                               "FotMob page in Chrome and copy the response again.")
    # Page data (__NEXT_DATA__) wraps the match content; a matchDetails
    # response doesn't.
    if isinstance(data, dict) and ("props" in data or "buildId" in data):
        content = fr._extract_content_json(data)
        if content is None:
            raise FotMobPasteError("This page data doesn't contain match stats "
                                   "(the page may not have finished loading).")
    else:
        content = data
    if not re.search(r'"matchId"\s*:\s*"?%s"?' % re.escape(str(match_id)), json.dumps(data)):
        raise FotMobPasteError(
            f"This data isn't for match {match_id} - you probably copied the "
            "matchDetails row for a different match.")
    return content


def summarize(content):
    """Short facts for a confirmation display."""
    home, away = fr.extract_team_names(content)
    try:
        n_shots = len(fr.compute_shots(content))
    except Exception:
        n_shots = None
    return {
        "home": home, "away": away,
        "kickoff": fr.extract_kickoff_local_str(content) or "",
        "matchweek": fr.extract_matchweek(content) or "",
        "shots": n_shots,
    }


def copy_path(match_id):
    return os.path.join(SAVE_DIR, f"fotmob_{match_id}.json")


def save_copy(match_id, content):
    os.makedirs(SAVE_DIR, exist_ok=True)
    path = copy_path(match_id)
    with open(path, "w") as f:
        json.dump(content, f)
    return path


def load_copy(match_id):
    path = copy_path(match_id)
    if not os.path.exists(path):
        return None
    with open(path) as f:
        return parse_fotmob_data(json.load(f), match_id)


def list_copies():
    """[{match_id, home, away, kickoff, matchweek, saved_at}], newest kickoff first."""
    out = []
    if not os.path.isdir(SAVE_DIR):
        return out
    for name in os.listdir(SAVE_DIR):
        m = re.fullmatch(r"fotmob_(\d+)\.json", name)
        if not m:
            continue
        path = os.path.join(SAVE_DIR, name)
        row = {"match_id": m.group(1),
               "saved_at": datetime.datetime.fromtimestamp(os.path.getmtime(path))
                           .strftime("%Y-%m-%d %H:%M")}
        try:
            with open(path) as f:
                row.update(summarize(json.load(f)))
        except Exception as e:
            row.update({"home": "?", "away": "?", "kickoff": "", "matchweek": "",
                        "shots": None, "error": str(e)})
        out.append(row)
    out.sort(key=lambda r: r.get("kickoff") or "", reverse=True)
    return out


def lookup_urls(db_url, match_id):
    """The WhoScored/FotMob links saved with this match when it was first saved."""
    import history_db as hdb
    try:
        db = hdb.get_db(db_url)
    except Exception:
        return None, None
    try:
        row = db.execute("SELECT ws_url, fm_url FROM matches WHERE match_id = ?",
                         (str(match_id),)).fetchone()
    except Exception:
        row = None
    finally:
        db.close()
    return (row[0], row[1]) if row else (None, None)


def _meta_path(match_id):
    return os.path.join(SAVE_DIR, f"fotmob_{match_id}.meta.json")


def save_meta(match_id, ws_url, fm_url):
    """Remember the WhoScored/FotMob links next to the saved copy, so it can be
    re-run even if the match never made it into the database."""
    os.makedirs(SAVE_DIR, exist_ok=True)
    with open(_meta_path(match_id), "w") as f:
        json.dump({"ws_url": ws_url, "fm_url": fm_url}, f)


def load_meta(match_id):
    try:
        with open(_meta_path(match_id)) as f:
            m = json.load(f)
        return m.get("ws_url"), m.get("fm_url")
    except (OSError, ValueError):
        return None, None


def fotmob_url_for(match_id, fm_url=None):
    """A FotMob URL that carries #<matchId> (what the report pipeline reads the id from)."""
    if fm_url and fm_url.endswith(f"#{match_id}"):
        return fm_url
    if fm_url:
        return fm_url.split("#")[0] + f"#{match_id}"
    return f"https://www.fotmob.com/matches/{match_id}#{match_id}"
