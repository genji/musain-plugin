"""The local store: one SQLite file on the person's machine, shared by the core and every pack.

The core keeps the event log, skill versions, prompts (only when an installed pack asks for them)
and the randomly drawn skill versions. Each pack adds its own tables with ensure(). Nothing here is
uploaded by this module; the export command decides what leaves, and it only ever sends counts.
"""

import json
import os
import secrets
import sqlite3
import time
from pathlib import Path

APP = "musain"

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY, ts REAL, session TEXT, kind TEXT, data TEXT, uploaded INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS prompts (
    id INTEGER PRIMARY KEY, ts REAL, session TEXT, cwd TEXT, tool TEXT, text TEXT, backfill INTEGER DEFAULT 0,
    UNIQUE (session, ts, text));
CREATE TABLE IF NOT EXISTS studies (pack TEXT, kind TEXT, name TEXT, arm TEXT, prob REAL, ts REAL,
    PRIMARY KEY (pack, kind, name));
CREATE TABLE IF NOT EXISTS aliases (pack TEXT, kind TEXT, alias TEXT, study TEXT, PRIMARY KEY (pack, kind, alias, study));
CREATE TABLE IF NOT EXISTS draws (id INTEGER PRIMARY KEY, ts REAL, pack TEXT, kind TEXT, study TEXT, arm TEXT,
    cwd TEXT, session TEXT, prompt_id INTEGER, answered_ts REAL, data TEXT);
CREATE TABLE IF NOT EXISTS pending_marks (session TEXT, draw_id INTEGER, PRIMARY KEY (session, draw_id));
CREATE TABLE IF NOT EXISTS blocks (pack TEXT, kind TEXT, remaining TEXT, PRIMARY KEY (pack, kind));
CREATE TABLE IF NOT EXISTS skill_versions (
    version TEXT PRIMARY KEY, skill TEXT, bare TEXT, origin TEXT, first_ts REAL, lines TEXT,
    parent TEXT, similarity REAL);
"""


def _move_old_folder(path):
    """The project was called commonplace: move ~/.local/share/commonplace here once, and leave a link at the old
    place so a plugin still installed under the old name keeps writing to the same store."""
    old = path.with_name("commonplace")
    try:
        if not path.exists() and old.is_dir() and not old.is_symlink():
            old.rename(path)
            old.symlink_to(path, target_is_directory=True)
    except OSError:
        pass


def data_dir():
    # A fixed per-user location, so the hooks (run by Claude Code) and the
    # command line (run by the person) read and write the same store.
    root = os.environ.get("MUSAIN_DATA") or os.path.join(
        os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"), APP
    )
    path = Path(root)
    if not os.environ.get("MUSAIN_DATA"):
        _move_old_folder(path)
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)  # home folders on shared clusters can be readable by others
    except OSError:
        pass
    return path


def connect():
    store = data_dir() / "store.sqlite3"
    store.touch(mode=0o600, exist_ok=True)
    con = sqlite3.connect(store, timeout=5, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    return con


def ensure(con, schema):
    """Create a pack's own tables if they are missing."""
    con.executescript(schema)


def now():
    return round(time.time(), 3)


def log(con, kind, session=None, **data):
    con.execute("INSERT INTO events (ts, session, kind, data) VALUES (?, ?, ?, ?)",
                (now(), session, kind, json.dumps(data, sort_keys=True)))


def events(con, kind=None):
    rows = con.execute("SELECT * FROM events" + (" WHERE kind = ?" if kind else "") + " ORDER BY ts, id",
                       (kind,) if kind else ())
    return [{"ts": r["ts"], "session": r["session"], "kind": r["kind"], **json.loads(r["data"])} for r in rows]


def pseudonym(con):
    """A random identifier for this researcher, the same across sessions. It is not derived from their name."""
    row = con.execute("SELECT value FROM meta WHERE key = 'pseudonym'").fetchone()
    if row:
        return row["value"]
    value = secrets.token_hex(8)
    con.execute("INSERT INTO meta (key, value) VALUES ('pseudonym', ?)", (value,))
    return value


SETTINGS = {
    # key: (default, meaning)
    "auto_approve_details": (False, "send details to the website without asking each time"),
    "auto_approve_sentences": (False, "share the generic sentences written from my corrections without asking "
                                      "each time (they are still checked for names, numbers and paths)"),
    "auto_send_reports": (False, "send commons reports at the end of each session without asking"),
    "share_provenance_summary": (False, "with reports, send a weekly count of sessions and of which kinds of model "
                                        "built on which (numbers only)"),
    "send_traces": (False, "send full traces (requests and answers) to my organisation's own server"),
    "sort_corrections": (False, "sort my corrections into the category's list with my assistant (uses tokens)"),
}


def setting(con, key):
    row = con.execute("SELECT value FROM meta WHERE key = ?", (f"setting:{key}",)).fetchone()
    return SETTINGS[key][0] if row is None else row["value"] == "on"


def set_setting(con, key, on):
    if key not in SETTINGS:
        raise KeyError(key)
    con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (f"setting:{key}", "on" if on else "off"))


def needs_approval(con):
    """True unless the researcher turned on auto-approval. The uploader (website step) must ask when this is True."""
    return not setting(con, "auto_approve_details")
