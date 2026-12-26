"""
fotmob_store.py
===============
Keeps a permanent copy of every FotMob match JSON that was pasted in by hand
(see fotmob_manual_app.py / import_fotmob_json.py), so a match only ever has
to be copied out of Chrome once. Re-running a match later loads the saved
copy instead of going back to FotMob.

Copies are stored (compressed) in the fotmob_saved_copies table of your
database, so they're available on any machine. Older copies saved to the
local fotmob_saved/ folder are moved in by migrate_local_folder().
"""
import contextlib
import datetime
import gzip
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


# ---------------------------------------------------------------------------
# Storage: one row per match in the fotmob_saved_copies table of the same
# database the dashboard uses, so every machine sees the same saved copies.
# The JSON is gzip-compressed (lossless - it comes back byte-for-byte the
# same), ~35 KB per match instead of ~370 KB. No foreign key to matches: a
# copy is kept even if the match's own save then fails.
# ---------------------------------------------------------------------------
_TABLE_SQL = {
    "postgres": """CREATE TABLE IF NOT EXISTS fotmob_saved_copies (
        match_id TEXT PRIMARY KEY, data BYTEA NOT NULL, ws_url TEXT, fm_url TEXT,
        home TEXT, away TEXT, kickoff TEXT, matchweek TEXT, saved_at TEXT)""",
    "sqlite": """CREATE TABLE IF NOT EXISTS fotmob_saved_copies (
        match_id TEXT PRIMARY KEY, data BLOB NOT NULL, ws_url TEXT, fm_url TEXT,
        home TEXT, away TEXT, kickoff TEXT, matchweek TEXT, saved_at TEXT)""",
}


@contextlib.contextmanager
def _db(db_url):
    import history_db as hdb
    db = hdb.get_db(db_url)
    try:
        db.execute(_TABLE_SQL[db.backend])
        db.commit()
        yield db
    finally:
        db.close()


def _pack(content):
    return gzip.compress(json.dumps(content, separators=(",", ":")).encode("utf-8"))


def _unpack(blob):
    return json.loads(gzip.decompress(bytes(blob)).decode("utf-8"))


def _upsert(db, match_id, content, ws_url, fm_url, saved_at=None, overwrite=True):
    s = summarize(content)
    conflict = ("DO UPDATE SET data = excluded.data, "
                "ws_url = COALESCE(excluded.ws_url, fotmob_saved_copies.ws_url), "
                "fm_url = COALESCE(excluded.fm_url, fotmob_saved_copies.fm_url), "
                "home = excluded.home, away = excluded.away, kickoff = excluded.kickoff, "
                "matchweek = excluded.matchweek, saved_at = excluded.saved_at"
                if overwrite else "DO NOTHING")
    db.execute(
        "INSERT INTO fotmob_saved_copies (match_id, data, ws_url, fm_url, home, away, "
        "kickoff, matchweek, saved_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(match_id) " + conflict,
        (str(match_id), _pack(content), ws_url or None, fm_url or None,
         s["home"], s["away"], s["kickoff"], str(s["matchweek"] or ""),
         saved_at or datetime.datetime.now().strftime("%Y-%m-%d %H:%M")))


def save_copy(db_url, match_id, content, ws_url=None, fm_url=None):
    with _db(db_url) as db:
        _upsert(db, match_id, content, ws_url, fm_url)
        db.commit()


def has_copy(db_url, match_id):
    with _db(db_url) as db:
        return db.execute("SELECT 1 FROM fotmob_saved_copies WHERE match_id = ?",
                          (str(match_id),)).fetchone() is not None


def load_copy(db_url, match_id):
    with _db(db_url) as db:
        row = db.execute("SELECT data FROM fotmob_saved_copies WHERE match_id = ?",
                         (str(match_id),)).fetchone()
    return parse_fotmob_data(_unpack(row[0]), match_id) if row else None


def load_meta(db_url, match_id):
    """(ws_url, fm_url) kept with the saved copy."""
    with _db(db_url) as db:
        row = db.execute("SELECT ws_url, fm_url FROM fotmob_saved_copies WHERE match_id = ?",
                         (str(match_id),)).fetchone()
    return (row[0], row[1]) if row else (None, None)


def list_copies(db_url):
    """[{match_id, home, away, kickoff, matchweek, saved_at}], newest kickoff first."""
    with _db(db_url) as db:
        rows = db.execute("SELECT match_id, home, away, kickoff, matchweek, saved_at "
                          "FROM fotmob_saved_copies").fetchall()
    out = [dict(zip(("match_id", "home", "away", "kickoff", "matchweek", "saved_at"), r))
           for r in rows]
    out.sort(key=lambda r: r.get("kickoff") or "", reverse=True)
    return out


def migrate_local_folder(db_url):
    """Move copies saved in the old local fotmob_saved/ folder into the
    database. Never overwrites a copy already in the database. Successfully
    moved files are renamed *.json.moved (kept, not deleted). Returns count."""
    if not os.path.isdir(SAVE_DIR):
        return 0
    moved = 0
    with _db(db_url) as db:
        for name in sorted(os.listdir(SAVE_DIR)):
            m = re.fullmatch(r"fotmob_(\d+)\.json", name)
            if not m:
                continue
            path = os.path.join(SAVE_DIR, name)
            ws_url = fm_url = None
            try:
                with open(os.path.join(SAVE_DIR, f"fotmob_{m.group(1)}.meta.json")) as f:
                    meta = json.load(f)
                ws_url, fm_url = meta.get("ws_url"), meta.get("fm_url")
            except (OSError, ValueError):
                pass
            try:
                with open(path) as f:
                    content = parse_fotmob_data(json.load(f), m.group(1))
                saved_at = datetime.datetime.fromtimestamp(
                    os.path.getmtime(path)).strftime("%Y-%m-%d %H:%M")
                _upsert(db, m.group(1), content, ws_url, fm_url, saved_at, overwrite=False)
                db.commit()
            except Exception:
                db.rollback()
                continue
            os.rename(path, path + ".moved")
            moved += 1
    return moved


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


def fotmob_url_for(match_id, fm_url=None):
    """A FotMob URL that carries #<matchId> (what the report pipeline reads the id from)."""
    if fm_url and fm_url.endswith(f"#{match_id}"):
        return fm_url
    if fm_url:
        return fm_url.split("#")[0] + f"#{match_id}"
    return f"https://www.fotmob.com/matches/{match_id}#{match_id}"
